#!/usr/bin/env python3
"""One Piece card-art CDN: plan, publish and verify.

Runs on the maintainer's machine, where the mirrored images live; nothing image-bearing is ever
committed. Uploads to a Cloudflare R2 bucket in the project's own account, never another
project's. See README.md (setup, usage) and SETTINGS.md (the config.json contract).

  opcdn.py plan    --catalog C --images DIR [--config F] [--offline]
  opcdn.py publish --catalog C --images DIR [--config F] [--dry-run]
  opcdn.py publish --config F                 # config.json only
  opcdn.py verify  [--samples N]
  opcdn.py publish-geo --dir PACKED --expect-sha256 SHA [--dry-run] [--fix-metadata]
  opcdn.py verify-geo  --dir PACKED --expect-sha256 SHA
  opcdn.py publish-release --release DIR --min-version X [--max-version Y] [--legal DIR]
                   [--requires-webgpu] [--geometric FILE --geo-manifest-sha256 SHA]
                   [--spatial FILE [--spatial-bin FILE]] [--config F [--set-pointer | --set-releases]]
                   [--sessions] [--fix-metadata] [--dry-run]
  opcdn.py verify-release-live [--candidate ID | --config-url U] [--expect-id ID] [--sessions]
  opcdn.py publish-l10n --lang L --dir DIR [--dry-run] [--fix-metadata]   # card pictures in language L
  opcdn.py verify-l10n  --lang L [--samples N]                            # as the live config.json names them
  opcdn.py publish-webp --catalog C --images DIR --generation N [--quality Q] [--dry-run] [--fix-metadata]
  opcdn.py verify-webp  --generation N [--samples N]
  opcdn.py selftest

Credentials (environment or --env-file; only OPCDN_* entries are read):
  OPCDN_R2_ACCOUNT_ID, OPCDN_R2_ACCESS_KEY_ID, OPCDN_R2_SECRET_ACCESS_KEY,
  OPCDN_BUCKET, OPCDN_PUBLIC_BASE (e.g. https://cdn.example.org, no trailing slash)
  OPCDN_EXTENSION_IDS (verify-release-live: the store and unpacked extension ids, comma-separated)

--geometric is the release's geometric settings file (the stage's settings with index.path pinned to
an index already published with publish-geo); without it the pointer has no `geometric` and installs
run the release with the stage off.

publish-webp needs Pillow (requirements.txt); nothing else does.

--sessions starts both ONNX Runtime sessions of the release in Node (scripts/verify-remote-release.mjs);
use it whenever the detector or recognizer differs from the live release's. If Node cannot do it on some
machine, the fallback is the toolkit's Python check: `cardvision verify-release DIR/release.json`, then an
onnxruntime InferenceSession on each of the two .onnx files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Optional

ART_PREFIX = "art/"
INDEX_KEY = "art/index.json"
CONFIG_KEY = "config.json"
ART_CACHE = "public, max-age=86400"
CONFIG_CACHE = "public, max-age=300"
INDEX_CACHE = "no-cache"
MAX_IMAGE_BYTES = 5 * 1024 * 1024
CONTENT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
PLACEHOLDERS = ("{art}", "{file}", "{cardId}", "{printedId}", "{sourceFile}")
FORBIDDEN_WORDS = ("riftsight", "riftbound", "riftatlas")
USER_AGENT = "op-cdn-verify/1"
GEO_PREFIX = "vision/geo/"
GEO_CACHE = "public, max-age=31536000, immutable"
GEO_SHARD = re.compile(r"shard-[0-9]+\.bin")
HEX64 = re.compile(r"[0-9a-f]{64}")
L10N_PREFIX = "l10n/"
L10N_LANG = re.compile(r"[a-z]{2,3}")
# A picture in another language is named <official id>.<first 8 of its sha256>.<ext>: a new
# picture always gets a new name, so a published one is never overwritten (SETTINGS.md).
L10N_FILE = re.compile(r"([A-Za-z0-9][A-Za-z0-9_-]{0,100})\.([0-9a-f]{8})\.(webp|png|jpg)")
L10N_LIST = re.compile(r"list\.[0-9a-f]{16}\.json")
ENV_KEYS = ("OPCDN_R2_ACCOUNT_ID", "OPCDN_R2_ACCESS_KEY_ID", "OPCDN_R2_SECRET_ACCESS_KEY", "OPCDN_BUCKET", "OPCDN_PUBLIC_BASE")


class Refused(Exception):
    """A guard refused the run; nothing has been uploaded when this is raised before the first put."""


# ---------------------------------------------------------------------------- environment

def load_env_file(path: Path) -> None:
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if key.startswith("OPCDN_"):
            os.environ[key] = value.strip().strip('"').strip("'")


@dataclass
class Target:
    account: str
    key_id: str
    secret: str
    bucket: str
    public_base: str


def target_from_env(env: dict[str, str] | None = None, need_secrets: bool = True) -> Target:
    env = dict(os.environ) if env is None else env
    wanted = ENV_KEYS if need_secrets else ("OPCDN_PUBLIC_BASE",)
    missing = [k for k in wanted if not env.get(k)]
    if missing:
        raise Refused(f"missing environment: {', '.join(missing)} (README.md, 'Credentials')")
    t = Target(
        account=env.get("OPCDN_R2_ACCOUNT_ID", ""),
        key_id=env.get("OPCDN_R2_ACCESS_KEY_ID", ""),
        secret=env.get("OPCDN_R2_SECRET_ACCESS_KEY", ""),
        bucket=env.get("OPCDN_BUCKET", ""),
        public_base=env["OPCDN_PUBLIC_BASE"].rstrip("/"),
    )
    check_target(t, env)
    if need_secrets:
        problems = credential_problems(t)
        if problems:
            raise Refused("credentials in the wrong format (values not shown):\n  " + "\n  ".join(problems))
    return t


def credential_problems(t: Target) -> list[str]:
    """Format checks that never echo a value: a wrong account id builds a hostname Cloudflare has
    no certificate for, which surfaces as an opaque TLS handshake failure."""
    import re

    def shape(v: str) -> str:
        return f"{len(v)} characters" + (", contains spaces or quotes" if re.search(r"[\s'\"]", v) else "")

    out = []
    if not re.fullmatch(r"[0-9a-f]{32}", t.account):
        hint = ""
        if "cloudflarestorage" in t.account or "://" in t.account:
            hint = " It looks like the endpoint URL: keep only the 32-character part before .r2.cloudflarestorage.com."
        out.append(f"OPCDN_R2_ACCOUNT_ID should be 32 lowercase hex characters (the id in dash.cloudflare.com/<id>/…); "
                   f"it has {shape(t.account)}.{hint}")
    if not re.fullmatch(r"[0-9a-f]{32}", t.key_id):
        out.append(f"OPCDN_R2_ACCESS_KEY_ID should be the token's 32-character Access Key ID; it has {shape(t.key_id)}")
    if not re.fullmatch(r"[0-9a-f]{64}", t.secret):
        out.append(f"OPCDN_R2_SECRET_ACCESS_KEY should be the token's 64-character Secret Access Key (not the "
                   f"'Token value'); it has {shape(t.secret)}")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", t.bucket):
        out.append(f"OPCDN_BUCKET should be the bucket's name only (lowercase letters, digits, hyphens); it has {shape(t.bucket)}")
    return out


def check_target(t: Target, env: dict[str, str]) -> None:
    """The decoupling guard: this tool must never touch another project's account, bucket or domain
    (the R2_* credentials of another project, if present in the environment; FORBIDDEN_WORDS)."""
    if t.account and env.get("R2_ACCOUNT_ID") and t.account == env["R2_ACCOUNT_ID"]:
        raise Refused("OPCDN_R2_ACCOUNT_ID equals the environment's R2_ACCOUNT_ID (another project's): this tool only publishes to the project's own account")
    if t.key_id and env.get("R2_ACCESS_KEY_ID") and t.key_id == env["R2_ACCESS_KEY_ID"]:
        raise Refused("OPCDN_R2_ACCESS_KEY_ID equals the environment's R2_ACCESS_KEY_ID (another project's)")
    for label, value in (("OPCDN_BUCKET", t.bucket), ("OPCDN_PUBLIC_BASE", t.public_base)):
        if any(w in value.lower() for w in FORBIDDEN_WORDS):
            raise Refused(f"{label} names another project ({value!r}); this CDN is a separate service")
    if not t.public_base.startswith("https://"):
        raise Refused("OPCDN_PUBLIC_BASE must be an https:// URL")


# ---------------------------------------------------------------------------- catalog and files

def catalog_art_paths(catalog: object) -> tuple[dict[str, list[str]], int]:
    """Map art path -> card ids, and count art-less cards. Accepts a list of entries, or an
    object whose `cards` is a list or an id-keyed object."""
    if isinstance(catalog, dict) and "cards" in catalog:
        catalog = catalog["cards"]
    if isinstance(catalog, dict):
        entries = [(k, v) for k, v in catalog.items()]
    elif isinstance(catalog, list):
        entries = [(None, v) for v in catalog]
    else:
        raise Refused("catalog: expected a list of entries or an object with `cards`")
    paths: dict[str, list[str]] = {}
    artless = 0
    for key, entry in entries:
        if not isinstance(entry, dict):
            raise Refused(f"catalog: entry {key!r} is not an object")
        card_id = entry.get("id") or entry.get("cardId") or key
        if not isinstance(card_id, str) or not card_id:
            raise Refused(f"catalog: entry without an id: {json.dumps(entry)[:120]}")
        if "art" not in entry:
            raise Refused(f"catalog: {card_id} has no `art` field (null means no art)")
        art = entry["art"]
        if art is None:
            artless += 1
            continue
        check_art_path(art, card_id)
        paths.setdefault(art, []).append(card_id)
    return paths, artless


def check_art_path(art: object, card_id: str) -> None:
    if not isinstance(art, str) or not art:
        raise Refused(f"catalog: {card_id} art is not a non-empty string")
    p = PurePosixPath(art)
    if art.startswith("/") or "\\" in art or any(part in ("", ".", "..") for part in art.split("/")):
        raise Refused(f"catalog: {card_id} art path {art!r} is not a clean relative path")
    if p.suffix.lower() not in CONTENT_TYPES:
        raise Refused(f"catalog: {card_id} art {art!r} is not jpg/png/webp")
    if WEBP_FOLDER.fullmatch(art.split("/")[0]):
        raise Refused(f"catalog: {card_id} art {art!r} is under webp<N>/, which holds the WebP copies")


def sniff_type(data: bytes) -> Optional[str]:
    """The image's real content type from its bytes, whatever its file name says (mirrors keep
    upstream names, and a `.jpg` may hold PNG or WebP bytes). None = not an image we serve."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def head_repr(data: bytes) -> str:
    return repr(data[:16])[2:-1]


@dataclass
class LocalFile:
    path: str          # art path == key under art/
    file: Path
    sha256: str
    bytes: int
    content_type: str  # from the bytes, not the name


def scan_images(paths: dict[str, list[str]], images: Path) -> list[LocalFile]:
    root = images.resolve()
    problems: list[str] = []
    out: list[LocalFile] = []
    for art in sorted(paths):
        f = (root / art).resolve()
        if root not in f.parents:
            problems.append(f"{art}: resolves outside --images")
            continue
        if not f.is_file():
            problems.append(f"{art}: missing (cards {', '.join(paths[art][:3])})")
            continue
        data = f.read_bytes()
        if len(data) > MAX_IMAGE_BYTES:
            problems.append(f"{art}: {len(data)} bytes, over {MAX_IMAGE_BYTES}")
            continue
        ctype = sniff_type(data)
        if ctype is None:
            problems.append(f"{art}: not a JPEG/PNG/WebP image (starts {head_repr(data)})")
            continue
        out.append(LocalFile(art, f, hashlib.sha256(data).hexdigest(), len(data), ctype))
    if problems:
        shown = "\n  ".join(problems[:20])
        more = f"\n  … and {len(problems) - 20} more" if len(problems) > 20 else ""
        raise Refused(f"{len(problems)} image problem(s):\n  {shown}{more}")
    return out


# ---------------------------------------------------------------------------- config.json

def validate_config(cfg: object, public_base: Optional[str], warnings: Optional[list[str]] = None) -> list[str]:
    """Errors against SETTINGS.md (schema 1). `public_base`, when given, must host `primary`.
    Problems that do not stop a publish (the obsolete `cardLink`) go to `warnings` when given."""
    errs: list[str] = []
    warn = warnings if warnings is not None else []
    if not isinstance(cfg, dict):
        return ["config: not a JSON object"]
    if cfg.get("schemaVersion") != 1 or isinstance(cfg.get("schemaVersion"), bool):
        errs.append("config: schemaVersion must be exactly 1")
    if not isinstance(cfg.get("namesOnly"), bool):
        errs.append("config: namesOnly must be true or false")
    if not isinstance(cfg.get("updatedAt"), str):
        errs.append("config: updatedAt must be an ISO-8601 string")

    def check_template(label: str, tpl: object, into: Optional[list[str]] = None) -> None:
        out = errs if into is None else into
        # Another project's address is refused whatever its scheme or case (checked first, so an
        # http:// or HTTPS:// link to it is not merely "not https").
        if isinstance(tpl, str) and any(w in tpl.lower() for w in FORBIDDEN_WORDS):
            out.append(f"config: {label} points at another project ({tpl})")
            return
        if not isinstance(tpl, str) or not tpl.startswith("https://"):
            out.append(f"config: {label} must be an https:// template")
            return
        rest = tpl
        for ph in PLACEHOLDERS:
            rest = rest.replace(ph, "")
        if "{" in rest or "}" in rest:
            out.append(f"config: {label} has an unknown placeholder ({tpl})")

    def check_source(label: str, src: object) -> None:
        if not isinstance(src, dict) or not isinstance(src.get("id"), str) or not src.get("id"):
            errs.append(f"config: {label} must be {{id, template}}")
            return
        check_template(f"{label}.template", src.get("template"))

    if "primary" not in cfg:
        errs.append("config: primary is required (null skips our CDN)")
    elif cfg["primary"] is not None:
        check_source("primary", cfg["primary"])
        tpl = cfg["primary"].get("template") if isinstance(cfg["primary"], dict) else None
        if isinstance(tpl, str) and "{sourceFile}" in tpl:
            errs.append("config: primary.template cannot use {sourceFile} (our CDN is keyed by {art})")
        if public_base and isinstance(tpl, str) and not tpl.startswith(public_base.rstrip("/") + "/" + ART_PREFIX):
            errs.append(f"config: primary.template must start with {public_base.rstrip('/')}/{ART_PREFIX} (OPCDN_PUBLIC_BASE)")
        elif public_base and isinstance(tpl, str) and tpl.startswith(public_base.rstrip("/") + "/" + ART_PREFIX + "webp") \
                and webp_generation_of(tpl, public_base) is None:
            errs.append(f"config: a primary on the WebP copies must be exactly {webp_template(public_base, 1).replace('webp1', 'webp<N>')}")
    fallbacks = cfg.get("fallbacks")
    if not isinstance(fallbacks, list):
        errs.append("config: fallbacks must be an array (may be empty)")
    else:
        for i, src in enumerate(fallbacks):
            check_source(f"fallbacks[{i}]", src)
    if "geometric" in cfg and cfg["geometric"] is not None and not isinstance(cfg["geometric"], bool):
        errs.append("config: geometric must be true, false or null (or absent)")
    if "spatial" in cfg and cfg["spatial"] is not None and not isinstance(cfg["spatial"], bool):
        errs.append("config: spatial must be true, false or null (or absent)")
    # cardLink is obsolete (extensions 0.1.0+ ignore it; earlier development builds required a
    # template or null), so it is only warned about; pointing at another project still refuses.
    if "cardLink" not in cfg:
        warn.append("config: cardLink is absent; 0.1.0+ ignore it, earlier development builds refuse the file without it")
    elif cfg["cardLink"] is not None:
        link_errs: list[str] = []
        check_template("cardLink", cfg["cardLink"], link_errs)
        for e in link_errs:
            (errs if "another project" in e else warn).append(e)
    errs += release_pointer_problems(cfg.get("release"))
    errs += releases_pointer_problems(cfg.get("releases"))
    errs += localized_art_problems(cfg.get("localizedArt"), public_base)
    return errs


def localized_art_problems(value: object, public_base: Optional[str]) -> list[str]:
    """Errors in `localizedArt` (SETTINGS.md, "Card pictures in the viewer's language"). The extension
    drops a malformed language and keeps the rest; this tool refuses to publish one."""
    if value is None:
        return []
    if not isinstance(value, dict):
        return ["config: localizedArt must be an object of languages (or absent)"]
    out = []
    for lang, entry in value.items():
        label = f"config: localizedArt.{lang}"
        if not isinstance(lang, str) or not L10N_LANG.fullmatch(lang) or lang == "en":
            out.append(f"{label}: the key must be a lowercase language code other than en")
            continue
        if not isinstance(entry, dict) or set(entry) != {"template", "list", "listSha256"}:
            out.append(f"{label} must be exactly {{template, list, listSha256}}")
            continue
        tpl, lst, sha = entry["template"], entry["list"], entry["listSha256"]
        if not isinstance(tpl, str) or not isinstance(lst, str) or not isinstance(sha, str):
            out.append(f"{label}: template, list and listSha256 must be strings")
            continue
        if any(w in (tpl + lst).lower() for w in FORBIDDEN_WORDS):
            out.append(f"{label} points at another project")
            continue
        folder = f"{public_base.rstrip('/')}/{L10N_PREFIX}{lang}/" if public_base else None
        if tpl != (folder or tpl.split(L10N_PREFIX)[0] + f"{L10N_PREFIX}{lang}/") + "{sourceFile}" or not tpl.startswith("https://"):
            out.append(f"{label}.template must be <public base>/{L10N_PREFIX}{lang}/{{sourceFile}}")
        name = lst.rsplit("/", 1)[-1]
        if not lst.startswith("https://") or (folder and not lst.startswith(folder)) or not L10N_LIST.fullmatch(name):
            out.append(f"{label}.list must be <public base>/{L10N_PREFIX}{lang}/list.<16 hex>.json")
        if not HEX64.fullmatch(sha):
            out.append(f"{label}.listSha256 must be 64 lowercase hex digits")
        elif L10N_LIST.fullmatch(name) and name[5:21] != sha[:16]:
            out.append(f"{label}: the list's name does not carry the first 16 hex of listSha256")
    return out


def load_config(path: Path, public_base: Optional[str]) -> bytes:
    raw = path.read_bytes()
    try:
        cfg = json.loads(raw)
    except json.JSONDecodeError as e:
        raise Refused(f"config: {path} is not JSON ({e})")
    warnings: list[str] = []
    errs = validate_config(cfg, public_base, warnings)
    if errs:
        raise Refused("\n".join(errs))
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    return raw


# ---------------------------------------------------------------------------- plan

@dataclass
class Plan:
    new: list[LocalFile]
    changed: list[LocalFile]
    unchanged: int
    live_only: int          # paths on the CDN no longer in the catalog (kept: uploads are additive)
    artless: int
    cards: int
    index: dict             # the merged index to write after the uploads
    mismatched: dict = None  # "<.ext> holding <type>" -> count


def make_plan(files: list[LocalFile], live_index: dict, artless: int, cards: int) -> Plan:
    live = live_index.get("files", {}) if isinstance(live_index, dict) else {}
    new, changed, unchanged = [], [], 0
    for f in files:
        rec = live.get(f.path)
        if rec is None:
            new.append(f)
        elif rec.get("sha256") != f.sha256:
            changed.append(f)
        else:
            unchanged += 1
    local_paths = {f.path for f in files}
    merged = dict(live)
    for f in files:
        merged[f.path] = {"sha256": f.sha256, "bytes": f.bytes, "contentType": f.content_type}
    index = {"schemaVersion": 1, "updatedAt": utc_now(), "files": dict(sorted(merged.items()))}
    mismatched: dict[str, int] = {}
    for f in files:
        if CONTENT_TYPES[f.file.suffix.lower()] != f.content_type:
            k = f"{f.file.suffix.lower()} holding {f.content_type}"
            mismatched[k] = mismatched.get(k, 0) + 1
    return Plan(new, changed, unchanged, len(set(live) - local_paths), artless, cards, index, mismatched)


def print_plan(plan: Plan, config: Optional[bytes]) -> None:
    mb = sum(f.bytes for f in plan.new + plan.changed) / 1e6
    print(f"catalog: {plan.cards} cards with art, {plan.artless} without (nothing to host)")
    print(f"images: {len(plan.new)} new, {len(plan.changed)} changed, {plan.unchanged} unchanged ({mb:.1f} MB to upload)")
    if plan.changed:
        print("  changed: " + ", ".join(f.path for f in plan.changed[:15]) + (" …" if len(plan.changed) > 15 else ""))
        print("  (a changed image reaches viewers within a day, or at once after a Cloudflare purge)")
    if plan.live_only:
        print(f"note: {plan.live_only} path(s) on the CDN are no longer in the catalog; they are kept")
    if plan.mismatched:
        kinds = ", ".join(f"{n} {k}" for k, n in sorted(plan.mismatched.items()))
        print(f"note: file name and bytes disagree for {sum(plan.mismatched.values())} image(s) ({kinds});"
              " served with the type of the bytes")
    print(f"index: {INDEX_KEY} ({len(plan.index['files'])} paths)")
    print(f"config: {'config.json, uploaded last' if config is not None else 'not uploaded (no --config)'}")


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------------------- R2

def r2_client(t: Target):
    import boto3  # lazily: plan --offline, verify and selftest need no boto3

    return boto3.client(
        "s3",
        endpoint_url=f"https://{t.account}.r2.cloudflarestorage.com",
        aws_access_key_id=t.key_id,
        aws_secret_access_key=t.secret,
        region_name="auto",
    )


def read_live_index(s3, bucket: str) -> dict:
    try:
        body = s3.get_object(Bucket=bucket, Key=INDEX_KEY)["Body"].read()
    except Exception as e:  # botocore's NoSuchKey; anything else is a real error
        code = getattr(e, "response", {}).get("Error", {}).get("Code")
        if code in ("NoSuchKey", "404"):
            return {}
        raise
    idx = json.loads(body)
    if not isinstance(idx, dict) or idx.get("schemaVersion") != 1 or not isinstance(idx.get("files"), dict):
        raise Refused(f"live {INDEX_KEY} is malformed; refusing to merge into it")
    return idx


def execute(s3, bucket: str, plan: Optional[Plan], config: Optional[bytes], workers: int = 8,
            log: Callable[[str], None] = print) -> int:
    """Images, then the index (of what actually landed), then config.json. Returns failures.
    `plan` None publishes config.json alone."""
    if plan is None:
        plan = Plan([], [], 0, 0, 0, 0, {})
    todo = plan.new + plan.changed
    failed: list[str] = []

    def put(f: LocalFile) -> None:
        s3.put_object(Bucket=bucket, Key=ART_PREFIX + f.path, Body=f.file.read_bytes(),
                      ContentType=f.content_type, CacheControl=ART_CACHE)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(put, f): f for f in todo}
        for n, fut in enumerate(as_completed(futures), 1):
            f = futures[fut]
            try:
                fut.result()
            except Exception as e:
                failed.append(f.path)
                log(f"FAILED {f.path}: {e}")
            if n % 250 == 0 or n == len(todo):
                log(f"images: {n}/{len(todo)}")
    for path in failed:  # the index records only what is really on the CDN: a re-run retries the rest
        plan.index["files"].pop(path, None)
    if plan.index:
        s3.put_object(Bucket=bucket, Key=INDEX_KEY, Body=json.dumps(plan.index, indent=1).encode(),
                      ContentType="application/json", CacheControl=INDEX_CACHE)
        log(f"index: {INDEX_KEY} written ({len(plan.index['files'])} paths)")
    if failed:
        log(f"{len(failed)} upload(s) failed; config.json NOT written. Re-run to retry.")
        return len(failed)
    if config is not None:
        s3.put_object(Bucket=bucket, Key=CONFIG_KEY, Body=config,
                      ContentType="application/json", CacheControl=CONFIG_CACHE)
        log("config.json written")
    return 0


# ---------------------------------------------------------------------------- verify (public, read-only)

_SSL_CONTEXT = None


def ssl_context():
    """Trust roots that do not depend on how Python was installed: python.org's macOS builds
    ship with an empty store until "Install Certificates.command" is run. Prefer certifi, then
    the bundle botocore ships (boto3 is installed for publishing), then the system default."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        import ssl

        cafile = None
        try:
            import certifi
            cafile = certifi.where()
        except ImportError:
            try:
                from botocore.httpsession import DEFAULT_CA_BUNDLE
                cafile = DEFAULT_CA_BUNDLE if os.path.exists(DEFAULT_CA_BUNDLE) else None
            except ImportError:
                pass
        _SSL_CONTEXT = ssl.create_default_context(cafile=cafile)
    return _SSL_CONTEXT


def http_get(url: str, origin: Optional[str] = None, method: str = "GET", headers: Optional[dict] = None) -> tuple[int, dict, bytes]:
    hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
    if origin:
        hdrs["Origin"] = origin
    req = urllib.request.Request(url, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30, context=ssl_context()) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, b""
    except (urllib.error.URLError, OSError) as e:  # DNS, TLS, refused: no HTTP status at all
        reason = getattr(e, "reason", e)
        return 0, {"x-error": f"{type(reason).__name__}: {reason}"}, b""


def nel_problem(h: dict) -> Optional[str]:
    """Cloudflare's Network Error Logging makes every viewer's browser send reports to a third
    party (a.nel.cloudflare.com). The zone must not send `NEL` or `Report-To` (README, setup)."""
    found = [name for name in ("nel", "report-to") if name in h]
    return f"sends {' and '.join(n.upper() if n == 'nel' else 'Report-To' for n in found)} (turn off Network Error Logging for the zone)" if found else None


def verify(public_base: str, samples: int, get=http_get) -> int:
    bad = 0

    def fail(msg: str) -> None:
        nonlocal bad
        bad += 1
        print(f"FAIL {msg}")

    bust = f"cb={random.getrandbits(32):x}"  # never leave a cached 404 under a real URL
    status, h, body = get(f"{public_base}/{CONFIG_KEY}?{bust}", origin="https://www.youtube.com")
    if status == 0:
        host = urllib.parse.urlsplit(public_base).hostname
        err = h.get("x-error", "")
        if "gaierror" in err:
            hint = (f"Is the bucket's custom domain connected and Active (R2 → bucket → Settings → Custom Domains), "
                    f"and does `dig +short {host}` return addresses? A Mac may cache 'no such host' for up to "
                    f"30 minutes: sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder")
        elif "CERTIFICATE" in err.upper():
            hint = "This Python trusts no certificate authority: .venv/bin/pip install certifi, then re-run."
        else:
            hint = "Check the network (VPN, firewall) and re-run."
        fail(f"cannot reach {host} ({err}). {hint}")
        print("verify: 1 failure(s)")
        return bad
    if status != 200:
        fail(f"config.json: HTTP {status}")
    else:
        try:
            errs = validate_config(json.loads(body), public_base)
        except json.JSONDecodeError:
            errs = ["config: not JSON"]
        for e in errs:
            fail(e)
        if "application/json" not in h.get("content-type", ""):
            fail(f"config.json content-type {h.get('content-type')!r}")
        if h.get("cache-control") != CONFIG_CACHE:
            fail(f"config.json cache-control {h.get('cache-control')!r}, want {CONFIG_CACHE!r}")
        if h.get("access-control-allow-origin") not in ("*", "https://www.youtube.com"):
            fail("config.json: no CORS header for a youtube.com origin (bucket CORS policy, README step 4)")
        if nel_problem(h):
            fail(f"config.json: {nel_problem(h)}")
        if not errs:
            cfg = json.loads(body)
            print(f"ok   config.json: namesOnly={cfg['namesOnly']}, primary={'on' if cfg['primary'] else 'off'}, {len(cfg['fallbacks'])} fallback(s)")
            generation = webp_generation_of((cfg.get("primary") or {}).get("template"), public_base)
            if generation is not None:
                bad += verify_webp(public_base, generation, max(1, samples // 2), get=get)

    status, _, body = get(f"{public_base}/{INDEX_KEY}?{bust}")
    if status != 200:
        fail(f"{INDEX_KEY}: HTTP {status}")
        return bad
    files = json.loads(body).get("files", {})
    print(f"ok   {INDEX_KEY}: {len(files)} paths")
    for path in random.sample(sorted(files), min(samples, len(files))):
        url = f"{public_base}/{ART_PREFIX}{urllib.parse.quote(path)}?{bust}"
        status, h, data = get(url)
        want_type = files[path].get("contentType") or CONTENT_TYPES[PurePosixPath(path).suffix.lower()]
        if status != 200:
            fail(f"{path}: HTTP {status}")
        elif hashlib.sha256(data).hexdigest() != files[path]["sha256"]:
            fail(f"{path}: sha256 differs from the index")
        elif h.get("content-type") != want_type:
            fail(f"{path}: content-type {h.get('content-type')!r}, want {want_type}")
        elif h.get("cache-control") != ART_CACHE:
            fail(f"{path}: cache-control {h.get('cache-control')!r}, want {ART_CACHE!r}")
        elif nel_problem(h):
            fail(f"{path}: {nel_problem(h)}")
        else:
            print(f"ok   {path}")
    print("verify: " + ("all checks passed" if not bad else f"{bad} failure(s)"))
    return bad


# ---------------------------------------------------------------------------- remote releases (SETTINGS.md "release")

RELEASES_PREFIX = "vision/releases/"
RELEASES_INDEX_KEY = "vision/releases/index.json"
RELEASE_CACHE = "public, max-age=31536000, immutable"
# verify-remote-release.mjs downloads the release and, with --sessions, opens its models in Node.
NODE_VERIFY_TIMEOUT_S = 600
RELEASE_ID = re.compile(r"^[0-9a-f]{16}$")
FLAT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
# The extension reads a release document no further than this (the vendored remote-release.js, DOCUMENT_MAX_BYTES).
MAX_RELEASE_DOC_BYTES = 256 * 1024
# Published beside the weights: the release's license, notice and provenance (release-legal/).
LEGAL_TYPES = {"LICENSE": "text/plain; charset=utf-8", "NOTICE": "text/plain; charset=utf-8",
               "PROVENANCE.md": "text/markdown; charset=utf-8"}
REPO = Path(__file__).resolve().parent.parent
RUNTIMES_PATH = Path(__file__).with_name("RUNTIMES.json")
# Where a pointer's geometric index manifest may be (SETTINGS.md rule G2): a flat folder, written once
# (manifest.json, cardvision pack-features), or a series folder that grows (manifest-<16 hex>.json).
GEO_MANIFEST_PATH = re.compile(r"^/vision/geo/[0-9a-f]{16}/(manifest\.json|manifest-[0-9a-f]{16}\.json)$")
MAX_GEOMETRIC_BYTES = 256 * 1024
# Where a pointer's spatial index binary may live (remote/spatial.ts SPATIAL_INDEX_PATH).
SPATIAL_INDEX_PATH = re.compile(r"^/vision/(?:releases|spatial)/[0-9a-f]{16}/spatial(?:-[0-9a-f]{16})?\.bin$")
MAX_SPATIAL_BYTES = 256 * 1024
SPATIAL_MAGIC = b"CVSPAT"
SPATIAL_TOP_KEYS = ("schemaVersion", "kind", "index")
SPATIAL_KINDS = ("spatial-stage", "spatial-settings")
SPATIAL_BLOCKS = {
    "index": {"path": "str", "sha256": "str", "bytes": "int"},
    "candidates": {"embeddingTopK": "int", "maskedEmbeddingTopK": "int"},
    "match": {"topKCells": "int", "topKFraction": "num", "neighborhoodRadius": "int"},
    "fusion": {
        "minEvidence": "num", "fullEvidence": "num", "minRawScore": "num",
        "weight": "num", "penalty": "num", "baseline": "str", "reorder": "bool",
    },
    "gate": {"belowAccept": "bool", "sources": "strings"},
}


def spatial_config_problems(raw: object) -> list[str]:
    """What the runtime's spatial config parser would ignore or misread (mirrors tabletopcv's
    spatial_config_problems). Refused at publish so misplaced settings like top-level `config`
    cannot silently fall back to defaults."""
    if not isinstance(raw, dict):
        return ["the settings must be a JSON object"]
    setting_blocks = [k for k in SPATIAL_BLOCKS if k not in SPATIAL_TOP_KEYS]
    problems: list[str] = []
    unknown = sorted(str(k) for k in raw if k not in SPATIAL_BLOCKS and k not in SPATIAL_TOP_KEYS)
    if unknown:
        problems.append(f"unknown key(s) {', '.join(unknown)} (settings go in {', '.join(setting_blocks)})")
    if "schemaVersion" in raw and (isinstance(raw["schemaVersion"], bool) or raw["schemaVersion"] != 1):
        problems.append("schemaVersion must be 1")
    if "kind" in raw and raw["kind"] not in SPATIAL_KINDS:
        problems.append(f"kind must be {' or '.join(SPATIAL_KINDS)}")
    for block, types in SPATIAL_BLOCKS.items():
        if block not in raw:
            continue
        values = raw[block]
        if not isinstance(values, dict):
            problems.append(f"{block} must be an object")
            continue
        bad_keys = sorted(str(k) for k in values if k not in types)
        if bad_keys:
            problems.append(f"{block} has unknown key(s) {', '.join(bad_keys)} (expected {', '.join(types)})")
        for key, kind in types.items():
            if key not in values:
                continue
            val = values[key]
            if kind == "bool":
                if not isinstance(val, bool):
                    problems.append(f"{block}.{key} must be true or false")
            elif kind == "str":
                if not isinstance(val, str):
                    problems.append(f"{block}.{key} must be a string")
            elif kind == "strings":
                if not (val is None or (isinstance(val, list) and all(isinstance(v, str) for v in val))):
                    problems.append(f"{block}.{key} must be null or a list of strings")
            else:
                try:
                    finite = not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val)
                except OverflowError:
                    finite = False
                if not finite:
                    problems.append(f"{block}.{key} must be a number")
                elif kind == "int" and val != int(val):
                    problems.append(f"{block}.{key} must be a whole number")
    return problems


def release_content_type(path: str) -> str:
    """Content-Type of a pinned release file (ONNX models and binary banks/indexes are binary)."""
    return "application/octet-stream" if path.endswith((".onnx", ".bin")) else "application/json"


def version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def release_pointer_problems(rel: object, label: str = "release") -> list[str]:
    """One release pointer (`release` or an entry of `releases[]`, SETTINGS.md, schema 1, additive).
    The extension ignores a malformed singular one (and loads its bundled release); refused here so
    that it is never published."""
    if rel is None:
        return []
    if not isinstance(rel, dict):
        return [f"config: {label} must be an object or null"]
    errs = []
    rid = rel.get("id")
    if not isinstance(rid, str) or not RELEASE_ID.match(rid):
        errs.append(f"config: {label}.id must be 16 lowercase hex digits")
    elif rel.get("path") != f"{RELEASES_PREFIX}{rid}/release.json":
        errs.append(f"config: {label}.path must be exactly {RELEASES_PREFIX}{rid}/release.json")
    if not isinstance(rel.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", rel["sha256"]):
        errs.append(f"config: {label}.sha256 must be 64 lowercase hex digits")
    if not isinstance(rel.get("minimumExtensionVersion"), str) or not VERSION_RE.match(rel["minimumExtensionVersion"]):
        errs.append(f"config: {label}.minimumExtensionVersion is required, x.y.z")
    if "maximumExtensionVersion" in rel and (not isinstance(rel["maximumExtensionVersion"], str) or not VERSION_RE.match(rel["maximumExtensionVersion"])):
        errs.append(f"config: {label}.maximumExtensionVersion must be x.y.z (or left out)")
    if "requiresWebGpu" in rel and not isinstance(rel["requiresWebGpu"], bool):
        errs.append(f"config: {label}.requiresWebGpu must be true or false (or left out)")
    geo = rel.get("geometric")
    if geo is not None:
        if not isinstance(geo, dict):
            errs.append(f"config: {label}.geometric must be an object (or left out)")
        else:
            if isinstance(rid, str) and geo.get("path") != f"{RELEASES_PREFIX}{rid}/geometric.json":
                errs.append(f"config: {label}.geometric.path must be exactly {RELEASES_PREFIX}{rid}/geometric.json")
            for k in ("sha256", "manifestSha256"):
                if not isinstance(geo.get(k), str) or not re.fullmatch(r"[0-9a-f]{64}", geo[k]):
                    errs.append(f"config: {label}.geometric.{k} must be 64 lowercase hex digits")
    sp = rel.get("spatial")
    if sp is not None:
        if not isinstance(sp, dict):
            errs.append(f"config: {label}.spatial must be an object (or left out)")
        else:
            if isinstance(rid, str) and sp.get("path") != f"{RELEASES_PREFIX}{rid}/spatial.json":
                errs.append(f"config: {label}.spatial.path must be exactly {RELEASES_PREFIX}{rid}/spatial.json")
            for k in ("sha256", "indexSha256"):
                if not isinstance(sp.get(k), str) or not re.fullmatch(r"[0-9a-f]{64}", sp[k]):
                    errs.append(f"config: {label}.spatial.{k} must be 64 lowercase hex digits")
    return errs


def releases_pointer_problems(rels: object) -> list[str]:
    """The config's optional version-targeted `releases[]` field (parsePointers). A non-array value
    knocks all newer installs back to their bundled release without falling back to `release`, and
    malformed entries must never be published."""
    if rels is None:
        return []
    if not isinstance(rels, list):
        return ["config: releases must be an array of release pointers (or absent)"]
    errs: list[str] = []
    for i, entry in enumerate(rels):
        if not isinstance(entry, dict):
            errs.append(f"config: releases[{i}] must be an object")
        else:
            errs += release_pointer_problems(entry, label=f"releases[{i}]")
    return errs


def config_pointers(cfg: object) -> list[tuple[str, dict]]:
    """Every release pointer named by a config.json: the singular `release` and each entry of
    `releases[]`, as `(label, pointer)` pairs in order."""
    if not isinstance(cfg, dict):
        return []
    out: list[tuple[str, dict]] = []
    if isinstance(cfg.get("release"), dict):
        out.append(("release", cfg["release"]))
    if isinstance(cfg.get("releases"), list):
        for i, entry in enumerate(cfg["releases"]):
            if isinstance(entry, dict):
                out.append((f"releases[{i}]", entry))
    return out


def geo_index_key(settings: object, public_base: str) -> str:
    """Rule G2 on a geometric settings file (parsed): its index manifest is on the settings host, in a
    flat or a series folder under vision/geo/. Returns the manifest's bucket key; refuses otherwise."""
    path = settings.get("index", {}).get("path") if isinstance(settings, dict) and isinstance(settings.get("index"), dict) else None
    if not isinstance(path, str):
        raise Refused("the geometric settings file has no index.path")
    u = urllib.parse.urlsplit(path)
    base = urllib.parse.urlsplit(public_base)
    if (u.scheme, u.netloc) != (base.scheme, base.netloc) or u.query or u.fragment or not GEO_MANIFEST_PATH.match(u.path):
        raise Refused(f"index.path {path!r} is not a manifest on {public_base} under vision/geo/<16 hex>/ "
                      "(manifest.json or manifest-<16 hex>.json): installs would run the release with the stage off")
    return u.path.lstrip("/")


def spatial_index_key(settings: object, public_base: str) -> str:
    """Rule S2 on a spatial settings file (parsed): its index.path resolves on the settings host
    under /vision/releases/<16 hex>/spatial.bin or /vision/spatial/<16 hex>/spatial[-<16 hex>].bin.
    Returns the binary's bucket key; refuses otherwise."""
    path = settings.get("index", {}).get("path") if isinstance(settings, dict) and isinstance(settings.get("index"), dict) else None
    if not isinstance(path, str) or not path:
        raise Refused("the spatial settings file has no index.path")
    base = urllib.parse.urlsplit(public_base.rstrip("/") + "/")
    resolved = urllib.parse.urljoin(public_base.rstrip("/") + "/", path)
    u = urllib.parse.urlsplit(resolved)
    if (u.scheme, u.netloc) != (base.scheme, base.netloc) or u.username or u.password or u.query or u.fragment or not SPATIAL_INDEX_PATH.match(u.path):
        raise Refused(f"spatial index.path {path!r} is not a spatial binary on {public_base} under "
                      "/vision/(releases|spatial)/<16 hex>/spatial.bin: installs would run with the spatial stage off")
    return u.path.lstrip("/")


def geo_binding_problems(manifest: object, bank: object) -> list[str]:
    """The packed index serves the release's bank: the same SHA-256, and a row for every bank card."""
    if not isinstance(manifest, dict) or manifest.get("kind") != "geometric-index-packed":
        return ["the index manifest is not a packed geometric index"]
    problems = []
    if (manifest.get("bank") or {}).get("sha256") != (bank or {}).get("sha256"):
        problems.append(f"the index is bound to bank {(manifest.get('bank') or {}).get('sha256')}, the release's bank is {(bank or {}).get('sha256')}")
    return problems


def geo_cover_problem(manifest: dict, bank_bytes: bytes) -> Optional[str]:
    try:
        ids = {e["cardId"] for e in json.loads(bank_bytes)["entries"]}
    except Exception:
        return "the release's bank could not be read for its card ids"
    missing = ids - {c.get("cardId") for c in manifest.get("cards", []) if isinstance(c, dict)}
    return f"the index has no row for {len(missing)} bank card(s), e.g. {sorted(missing)[:3]}" if missing else None


@dataclass
class ReleaseFile:
    key: str
    data: bytes
    sha256: str
    content_type: str


@dataclass
class LocalRelease:
    id: str
    doc: dict
    doc_bytes: bytes
    pinned: list[ReleaseFile]
    legal: list[ReleaseFile]
    # The geometric stage's settings file, published as vision/releases/<id>/geometric.json (SETTINGS.md G2).
    geometric: Optional[ReleaseFile] = None
    # The zero-OpenCV spatial stage's settings + binary index (vision/releases/<id>/spatial.json + spatial.bin).
    spatial: Optional[ReleaseFile] = None
    spatial_bin: Optional[ReleaseFile] = None

    @property
    def doc_file(self) -> ReleaseFile:
        return ReleaseFile(f"{RELEASES_PREFIX}{self.id}/release.json", self.doc_bytes,
                           hashlib.sha256(self.doc_bytes).hexdigest(), "application/json")


def pinned_refs(doc: dict) -> list[dict]:
    return [doc.get("detector"), doc.get("recognizer"), doc.get("bank"), (doc.get("identity") or {}).get("groups"), doc.get("catalog")]


def load_local_release(folder: Path, legal_dir: Path) -> LocalRelease:
    """Step 1, the local seal: the document parses, its id is the folder's name, every pinned file is
    a flat name present with its size and SHA-256, and the legal files name this release."""
    doc_path = folder / "release.json"
    if not doc_path.is_file():
        raise Refused(f"{doc_path}: no release document")
    doc_bytes = doc_path.read_bytes()
    if len(doc_bytes) > MAX_RELEASE_DOC_BYTES:
        raise Refused(f"{doc_path}: {len(doc_bytes)} bytes; the extension reads a release document only up to {MAX_RELEASE_DOC_BYTES}")
    try:
        doc = json.loads(doc_bytes)
    except json.JSONDecodeError:
        raise Refused(f"{doc_path}: not JSON")
    rid = doc.get("id") if isinstance(doc, dict) else None
    if not isinstance(rid, str) or not RELEASE_ID.match(rid):
        raise Refused(f"{doc_path}: no 16-hex release id")
    if folder.resolve().name != rid:
        raise Refused(f"the release folder is named {folder.resolve().name!r}; name it after its id ({rid}) so that the "
                      "CDN folder and the local one are the same")
    pinned = []
    for ref in pinned_refs(doc):
        if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
            raise Refused(f"{doc_path}: a pinned file is missing")
        path = ref["path"]
        if not FLAT_NAME.match(path):
            raise Refused(f"{doc_path}: pinned path {path!r} is not a flat name (letters, digits, '.', '_', '-')")
        f = folder / path
        if not f.is_file():
            raise Refused(f"{f}: missing")
        data = f.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if len(data) != ref.get("bytes") or sha != ref.get("sha256"):
            raise Refused(f"{f}: size or sha256 differs from the release document")
        ctype = release_content_type(path)
        pinned.append(ReleaseFile(f"{RELEASES_PREFIX}{rid}/{path}", data, sha, ctype))
    legal = []
    for name, ctype in LEGAL_TYPES.items():
        f = legal_dir / name
        if not f.is_file():
            raise Refused(f"{f}: missing (the release's license files go beside its weights)")
        data = f.read_bytes()
        legal.append(ReleaseFile(f"{RELEASES_PREFIX}{rid}/{name}", data, hashlib.sha256(data).hexdigest(), ctype))
    notice_first = legal[1].data.decode("utf-8").split("\n", 1)[0]
    if rid not in notice_first:
        raise Refused(f"{legal_dir / 'NOTICE'}: its first line does not name release {rid}; update NOTICE and PROVENANCE.md "
                      "for this release (as for a build) before publishing it")
    return LocalRelease(rid, doc, doc_bytes, pinned, legal)


def node_verify(args: list[str], run=None) -> dict:
    """scripts/verify-remote-release.mjs: the vendored runtime's own checks (and, with --sessions,
    ONNX Runtime sessions in Node)."""
    import subprocess

    run = run or subprocess.run
    try:
        r = run(["node", str(REPO / "scripts" / "verify-remote-release.mjs"), *args], capture_output=True, text=True,
                timeout=NODE_VERIFY_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": f"verify-remote-release.mjs gave no result within {NODE_VERIFY_TIMEOUT_S} s"}
    lines = [l for l in (r.stdout or "").splitlines() if l.startswith("{")]
    try:
        out = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        out = {}
    if not out:
        out = {"ok": False, "reason": f"verify-remote-release.mjs gave no result: {(r.stderr or '').strip()[-300:]}"}
    elif out.get("ok") and r.returncode != 0:
        out = {"ok": False, "reason": f"verify-remote-release.mjs said ok but exited with code {r.returncode}: {(r.stderr or '').strip()[-300:]}"}
    return out


def runtime_problems(doc: dict, min_v: str, max_v: Optional[str], runtimes: dict) -> list[str]:
    """Step 2: every pointer-aware version the pointer would reach can load the release (ONNX
    Runtime major.minor). A version it would not reach is fine; none at all is refused."""
    want = str((doc.get("runtime") or {}).get("ortWeb", ""))
    mm = lambda v: ".".join(v.split(".")[:2])
    reached = [v for v in runtimes if VERSION_RE.match(v) and version_tuple(v) >= version_tuple(min_v) and (max_v is None or version_tuple(v) < version_tuple(max_v))]
    if not reached:
        return [f"no extension version in cdn/RUNTIMES.json is in [{min_v}, {max_v or '∞'}): nothing would load it"]
    return [f"extension {v} runs onnxruntime-web {runtimes[v]['ortWeb']}, the release needs {want} (major.minor): raise --min-version"
            for v in reached if mm(runtimes[v]["ortWeb"]) != mm(want)]


def remote_state(s3, bucket: str, files: list[ReleaseFile], fix_metadata: bool) -> tuple[list[ReleaseFile], list[ReleaseFile]]:
    """Step 4, through the S3 API only (never the public URL, so that no 404 is cached at the edge
    before the upload). Returns (to upload, already there). Another file's bytes under one of the keys
    refuses the whole run before anything is uploaded."""
    upload, there = [], []
    for f in files:
        try:
            head = s3.head_object(Bucket=bucket, Key=f.key)
        except Exception as e:
            code = str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                upload.append(f)
                continue
            raise
        meta = (head.get("Metadata") or {}).get("sha256")
        headers_ok = head.get("ContentType") == f.content_type and head.get("CacheControl") == RELEASE_CACHE
        if meta == f.sha256 and head.get("ContentLength") == len(f.data) and headers_ok:
            there.append(f)
            continue
        if meta != f.sha256 or head.get("ContentLength") != len(f.data):
            body = s3.get_object(Bucket=bucket, Key=f.key)["Body"].read()
            if hashlib.sha256(body).hexdigest() != f.sha256:
                raise Refused(f"{f.key} is already on the CDN with other bytes: release folders are never overwritten "
                              "(a changed release is a new id)")
        if not fix_metadata:
            raise Refused(f"{f.key}: same bytes, but its sha256 metadata, Content-Type or Cache-Control is not what "
                          "the contract says; re-run with --fix-metadata")
        upload.append(f)
    return upload, there


def upload_release(s3, bucket: str, lr: LocalRelease, todo: list[ReleaseFile], log: Callable[[str], None] = print) -> int:
    """Step 5: the pinned, legal, and spatial index files, then stage settings (geometric.json /
    spatial.json), then release.json last within the folder; each one HEAD-checked. Stops at the
    first failure: nothing after it is written."""
    doc = lr.doc_file
    stage_keys = {k for k in (lr.geometric.key if lr.geometric else None, lr.spatial.key if lr.spatial else None) if k}
    order = ([f for f in todo if f.key != doc.key and f.key not in stage_keys]
             + [f for f in todo if f.key in stage_keys]
             + [f for f in todo if f.key == doc.key])
    for f in order:
        try:
            s3.put_object(Bucket=bucket, Key=f.key, Body=f.data, ContentType=f.content_type,
                          CacheControl=RELEASE_CACHE, Metadata={"sha256": f.sha256})
            head = s3.head_object(Bucket=bucket, Key=f.key)
            if head.get("ContentLength") != len(f.data) or (head.get("Metadata") or {}).get("sha256") != f.sha256:
                raise RuntimeError("the uploaded object does not match")
        except Exception as e:
            log(f"FAILED {f.key}: {e}; nothing after it was written. Re-run to retry.")
            return 1
        log(f"release: {f.key} written ({len(f.data)} bytes)")
    return 0


def read_release_index(s3, bucket: str) -> dict:
    """The tool's own record of what was published (not part of the contract), as it is on the
    bucket. Read before anything is uploaded. A fresh record only when there is none yet: any
    other failure to read it refuses the run, since a fresh record would replace every entry."""
    try:
        body = s3.get_object(Bucket=bucket, Key=RELEASES_INDEX_KEY)["Body"].read()
    except Exception as e:  # botocore's NoSuchKey; anything else is a real error
        code = str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchKey", "NotFound"):
            return {"schemaVersion": 1, "releases": {}}
        raise Refused(f"{RELEASES_INDEX_KEY}: the release index could not be read ({type(e).__name__}: {e}); nothing written") from e
    try:
        idx = json.loads(body)
    except ValueError as e:
        raise Refused(f"{RELEASES_INDEX_KEY}: the release index is not valid JSON ({e}); nothing written") from e
    if not isinstance(idx, dict) or not isinstance(idx.get("releases", {}), dict):
        raise Refused(f"{RELEASES_INDEX_KEY}: the release index is not an object with a releases object; nothing written")
    return idx


def write_release_index(s3, bucket: str, lr: LocalRelease, log: Callable[[str], None] = print, *,
                        idx: Optional[dict] = None, uploaded: bool = True) -> None:
    """Record this release in `idx`, the index read before the uploads (`read_release_index`; read
    now when not given): when files were uploaded (`--fix-metadata` included, which sets a new
    publishedAt), or when the index does not list it yet (a run after a crash that found every file
    already there). When nothing was uploaded and it is listed, the index is left as it is. Two runs
    for different releases at once can drop each other's entry; a later run of that release, with
    nothing to upload, adds it back."""
    if idx is None:
        idx = read_release_index(s3, bucket)
    releases = idx.setdefault("releases", {})
    if not uploaded and lr.id in releases:
        return
    releases[lr.id] = {"publishedAt": utc_now(), "bytes": {f.key.rsplit("/", 1)[1]: len(f.data) for f in lr.pinned}}
    s3.put_object(Bucket=bucket, Key=RELEASES_INDEX_KEY, Body=json.dumps(idx, indent=1).encode(),
                  ContentType="application/json", CacheControl=INDEX_CACHE)
    log(f"index: {RELEASES_INDEX_KEY} written")


def pointer_block(lr: LocalRelease, min_v: str, max_v: Optional[str], geo_manifest_sha: Optional[str] = None,
                  *, requires_webgpu: bool = False, spatial_index_sha: Optional[str] = None) -> dict:
    block: dict = {"id": lr.id, "path": f"{RELEASES_PREFIX}{lr.id}/release.json",
                   "sha256": hashlib.sha256(lr.doc_bytes).hexdigest(), "minimumExtensionVersion": min_v}
    if max_v:
        block["maximumExtensionVersion"] = max_v
    if requires_webgpu:
        block["requiresWebGpu"] = True
    if lr.geometric is not None and geo_manifest_sha:
        block["geometric"] = {"path": lr.geometric.key, "sha256": lr.geometric.sha256, "manifestSha256": geo_manifest_sha}
    if lr.spatial is not None and spatial_index_sha:
        block["spatial"] = {"path": lr.spatial.key, "sha256": lr.spatial.sha256, "indexSha256": spatial_index_sha}
    return block


def pointer_tier_key(ptr: dict) -> tuple[Optional[str], Optional[str], bool]:
    """The routing slot a releases[] entry occupies: version bounds plus requiresWebGpu flag."""
    return (ptr.get("minimumExtensionVersion"), ptr.get("maximumExtensionVersion"), bool(ptr.get("requiresWebGpu")))


def upsert_release_entry(releases: list[dict], block: dict) -> list[dict]:
    """Replace an existing releases[] entry matching `block`'s id or routing slot in place, or append it."""
    target_slot = pointer_tier_key(block)
    out: list[dict] = []
    replaced = False
    for entry in releases:
        if isinstance(entry, dict) and (entry.get("id") == block["id"] or pointer_tier_key(entry) == target_slot):
            if not replaced:
                out.append(block)
                replaced = True
            continue
        out.append(entry)
    if not replaced:
        out.append(block)
    return out


def bundled_release_id(path: Optional[Path] = None) -> Optional[str]:
    """The id of the release the current build bundles (dist/release/release.json), when there is one."""
    p = path or REPO / "dist" / "release" / "release.json"
    try:
        return json.loads(p.read_text()).get("id")
    except Exception:
        return None


def verify_release_live(public_base: str, candidate: Optional[str] = None, expect_id: Optional[str] = None,
                        sessions: bool = False, expect_sha: Optional[str] = None, extension_ids: Optional[list[str]] = None,
                        get=None, node=node_verify, config_url: Optional[str] = None,
                        expect_files: Optional[dict[str, str]] = None, geometric: Optional[dict] = None,
                        spatial: Optional[dict] = None) -> int:
    """verify-release-live (SETTINGS.md): every pointer in config.json (`release` and `releases[]`,
    or a single candidate id), its document, the runtime's own checks over https, and every file's
    headers. Returns failures."""
    get = get or http_get
    bad = 0

    def fail(msg: str) -> None:
        nonlocal bad
        bad += 1
        print(f"FAIL {msg}")

    bust = f"cb={random.getrandbits(32):x}"
    ids = extension_ids if extension_ids is not None else [x.strip() for x in os.environ.get("OPCDN_EXTENSION_IDS", "").split(",") if x.strip()]

    def verify_one(rid: str, want_doc_sha: Optional[str], geo: Optional[dict],
                   files_sha: Optional[dict[str, str]] = None, sp: Optional[dict] = None) -> None:
        before = bad
        doc_url = f"{public_base}/{RELEASES_PREFIX}{rid}/release.json"
        status, h, doc_bytes = get(f"{doc_url}?{bust}")
        if status != 200:
            fail(f"release.json: HTTP {status}")
            return
        sha = hashlib.sha256(doc_bytes).hexdigest()
        if want_doc_sha and sha != want_doc_sha:
            fail(f"release.json: sha256 {sha} is not the pointer's {want_doc_sha}")
        result = node(["--url", doc_url, "--expect-id", rid, *(["--sessions"] if sessions else [])])
        if not result.get("ok"):
            fail(f"runtime check: {result.get('reason')}")
        else:
            print(f"ok   runtime check: release {result['id']}, bank {result['bankEntries']} entries / {result['bankCards']} cards, "
                  f"catalog {result['catalogCards']} cards, sessions {result['sessions']}")
        try:
            doc = json.loads(doc_bytes)
        except ValueError:
            fail("release.json: not valid JSON")
            return
        if not ids:
            fail("OPCDN_EXTENSION_IDS is not set: the CORS check needs each real extension id (store and unpacked)")
        checks = [("release.json", "application/json", sha)] + [(r["path"], release_content_type(r["path"]), r["sha256"]) for r in pinned_refs(doc)]
        checks += [(name, ctype, (files_sha or {}).get(name)) for name, ctype in LEGAL_TYPES.items()]
        if geo:
            checks.append(("geometric.json", "application/json", geo.get("sha256")))
        if sp:
            checks.append(("spatial.json", "application/json", sp.get("sha256")))
        bodies: dict[str, bytes] = {}
        for name, ctype, want_sha in checks:
            url = f"{public_base}/{RELEASES_PREFIX}{rid}/{name}"
            status, h, data = get(f"{url}?{bust}", origin=f"chrome-extension://{ids[0]}" if ids else None)
            if status != 200:
                fail(f"{name}: HTTP {status}")
                continue
            problems = []
            if want_sha and hashlib.sha256(data).hexdigest() != want_sha:
                problems.append("sha256 differs from the release document")
            if h.get("content-type") != ctype:
                problems.append(f"content-type {h.get('content-type')!r}, want {ctype!r}")
            if h.get("cache-control") != RELEASE_CACHE:
                problems.append(f"cache-control {h.get('cache-control')!r}, want {RELEASE_CACHE!r}")
            if nel_problem(h):
                problems.append(nel_problem(h))
            for ext in ids:
                origin = f"chrome-extension://{ext}"
                cstatus, ch, _ = get(f"{url}?{bust}", origin=origin, method="HEAD")
                if cstatus == 0:
                    problems.append(f"CORS probe for {origin} failed ({ch.get('x-error', 'network error')})")
                elif cstatus != 200:
                    problems.append(f"CORS probe for {origin} returned HTTP {cstatus}")
                elif ch.get("access-control-allow-origin") not in ("*", origin):
                    problems.append(f"no CORS header for {origin}")
            if problems:
                fail(f"{name}: " + "; ".join(problems))
                continue
            bodies[name] = data
            note = ""
            if ctype == "application/json":
                # A GET: a CDN may leave content-encoding off a HEAD answer. The body is not decoded or used.
                estatus, eh, _ = get(f"{url}?{bust}", headers={"Accept-Encoding": "gzip, br, zstd"})
                if estatus == 0:
                    note = f", WARNING: could not check compression ({eh.get('x-error', 'network error')})"
                elif estatus != 200:
                    note = f", WARNING: could not check compression (HTTP {estatus})"
                else:
                    enc = eh.get("content-encoding")
                    note = f", content-encoding {enc}" if enc else ", WARNING: served uncompressed"
            print(f"ok   {name}: {len(data)} bytes{note}")
        if geo and "geometric.json" in bodies:
            try:
                key = geo_index_key(json.loads(bodies["geometric.json"]), public_base)
                status, h, mbytes = get(f"{public_base}/{key}?{bust}")
                if status != 200:
                    fail(f"geometric index {key}: HTTP {status}")
                elif hashlib.sha256(mbytes).hexdigest() != geo.get("manifestSha256"):
                    fail(f"geometric index {key}: sha256 is not the pointer's manifestSha256")
                else:
                    m = json.loads(mbytes)
                    gp = geo_binding_problems(m, doc.get("bank"))
                    bank_name = (doc.get("bank") or {}).get("path")
                    cover = geo_cover_problem(m, bodies[bank_name]) if bank_name in bodies else "the bank was not fetched"
                    for p in gp + ([cover] if cover else []):
                        fail(f"geometric index {key}: {p}")
                    if not gp and not cover:
                        print(f"ok   geometric index {key}: bound to the release's bank, {len(m.get('cards', []))} cards")
            except (Refused, json.JSONDecodeError) as e:
                fail(f"geometric.json: {e}")
        if sp and "spatial.json" in bodies:
            try:
                sdoc = json.loads(bodies["spatial.json"])
                skey = spatial_index_key(sdoc, public_base)
                idx_info = sdoc.get("index") if isinstance(sdoc, dict) and isinstance(sdoc.get("index"), dict) else {}
                if idx_info.get("sha256") != sp.get("indexSha256"):
                    fail(f"spatial.json: index.sha256 {idx_info.get('sha256')!r} is not the pointer's {sp.get('indexSha256')!r}")
                else:
                    surl = f"{public_base}/{skey}"
                    origin0 = f"chrome-extension://{ids[0]}" if ids else None
                    sp_problems: list[str] = []
                    hstatus, hh, _ = get(f"{surl}?{bust}", origin=origin0, method="HEAD")
                    if hstatus == 0:
                        sp_problems.append(f"HEAD failed ({hh.get('x-error', 'network error')})")
                    elif hstatus != 200:
                        sp_problems.append(f"HEAD HTTP {hstatus}")
                    else:
                        if hh.get("content-type") != "application/octet-stream":
                            sp_problems.append(f"content-type {hh.get('content-type')!r}, want 'application/octet-stream'")
                        if hh.get("cache-control") != RELEASE_CACHE:
                            sp_problems.append(f"cache-control {hh.get('cache-control')!r}, want {RELEASE_CACHE!r}")
                        want_bytes = idx_info.get("bytes")
                        if isinstance(want_bytes, int) and hh.get("content-length") is not None:
                            if str(want_bytes) != str(hh.get("content-length")):
                                sp_problems.append(f"content-length {hh.get('content-length')!r}, want {want_bytes}")
                        if nel_problem(hh):
                            sp_problems.append(nel_problem(hh))
                        for ext in ids:
                            ext_origin = f"chrome-extension://{ext}"
                            cstatus, ch, _ = get(f"{surl}?{bust}", origin=ext_origin, method="HEAD")
                            if cstatus == 0:
                                sp_problems.append(f"CORS probe for {ext_origin} failed ({ch.get('x-error', 'network error')})")
                            elif cstatus != 200:
                                sp_problems.append(f"CORS probe for {ext_origin} returned HTTP {cstatus}")
                            elif ch.get("access-control-allow-origin") not in ("*", ext_origin):
                                sp_problems.append(f"no CORS header for {ext_origin}")
                    # Verify HTTP 206 Range + CVSPAT magic header (required by LazyRangeSpatialIndex).
                    rstatus, rh, rdata = get(f"{surl}?{bust}", origin=origin0, headers={"Range": "bytes=0-63"})
                    if rstatus == 0:
                        sp_problems.append(f"Range bytes=0-63 failed ({rh.get('x-error', 'network error')})")
                    elif rstatus != 206:
                        sp_problems.append(f"Range bytes=0-63 returned HTTP {rstatus}, want 206")
                    else:
                        if len(rdata) != 64:
                            sp_problems.append(f"Range bytes=0-63 returned {len(rdata)} bytes, want 64")
                        if not rdata.startswith(SPATIAL_MAGIC):
                            sp_problems.append(f"Range bytes=0-63 does not start with {SPATIAL_MAGIC!r}")
                        cr = rh.get("content-range") or ""
                        if not cr.startswith("bytes 0-63/"):
                            sp_problems.append(f"content-range {cr!r}, want 'bytes 0-63/...'")
                        if origin0 and rh.get("access-control-allow-origin") not in ("*", origin0):
                            sp_problems.append(f"no CORS header on 206 Range response for {origin0}")
                    if sp_problems:
                        fail(f"spatial index {skey}: " + "; ".join(sp_problems))
                    else:
                        print(f"ok   spatial index {skey}: HTTP 206 Range + CVSPAT header verified ({idx_info.get('bytes', '?')} bytes)")
            except (Refused, json.JSONDecodeError) as e:
                fail(f"spatial.json: {e}")
        if not geo and not sp:
            print("note: no geometric or spatial pointer: installs run this release with both refinement stages off")
        delta = bad - before
        print(f"verify-release-live {rid}: " + ("all checks passed" if not delta else f"{delta} failure(s)"))

    if candidate:
        if not RELEASE_ID.match(candidate):
            fail(f"--candidate {candidate!r} is not a 16-hex id")
            return bad
        if expect_id and candidate != expect_id:
            fail(f"release {candidate} is not the expected {expect_id}")
        verify_one(candidate, expect_sha, geometric, expect_files, sp=spatial)
        return bad

    url = config_url or f"{public_base}/{CONFIG_KEY}"
    status, h, body = get(f"{url}{'&' if '?' in url else '?'}{bust}")
    if status == 0:
        err = h.get("x-error", "")
        hint = " This Python trusts no certificate authority: run it from cdn/.venv (README), or pip install certifi." if "CERTIFICATE" in err.upper() else ""
        fail(f"config.json: no answer ({err}).{hint}")
        return bad
    if status != 200:
        fail(f"config.json: HTTP {status}")
        return bad
    try:
        cfg = json.loads(body)
    except ValueError:
        fail("config.json: not valid JSON")
        return bad
    if not isinstance(cfg, dict):
        fail("config.json: not a JSON object")
        return bad
    errs = release_pointer_problems(cfg.get("release")) + releases_pointer_problems(cfg.get("releases"))
    for e in errs:
        fail(e)
    if errs:
        return bad
    pointers = config_pointers(cfg)
    if not pointers:
        if expect_id:
            fail(f"config.json has no release pointer, and {expect_id} was expected")
            return bad
        print("ok   config.json: no release pointer (installs run their bundled release)")
        return 0
    if expect_id and not any(p["id"] == expect_id for _, p in pointers):
        if len(pointers) == 1:
            fail(f"release {pointers[0][1]['id']} is not the expected {expect_id}")
        else:
            fail(f"config.json names releases {', '.join(p['id'] for _, p in pointers)}, none is the expected {expect_id}")
    for label, ptr in pointers:
        if len(pointers) > 1:
            print(f"-- {label}: release {ptr['id']}")
        verify_one(ptr["id"], ptr["sha256"], ptr.get("geometric"), sp=ptr.get("spatial"))
    if len(pointers) > 1:
        print(f"verify-release-live ({len(pointers)} pointers): " + ("all checks passed" if not bad else f"{bad} failure(s)"))
    return bad


def live_models(public_base: str, runtimes: dict, min_v: str, max_v: Optional[str], get=None) -> list[tuple[str, str, str]]:
    """The models installs run now: every valid live pointer's release (`release` and `releases[]`),
    else the release bundled in each extension version the new pointer would reach (cdn/RUNTIMES.json).
    (label, detector sha256, recognizer sha256) each. Any failed or unreadable live config or release
    document refuses rather than silently falling back to bundled models."""
    get = get or http_get
    hint = "cannot check whether the models changed (re-run with --sessions to check both ONNX Runtime sessions anyway)"
    status, h, body = get(f"{public_base}/{CONFIG_KEY}?cb={random.getrandbits(32):x}")
    if status == 404:
        cfg = None
    elif status == 0:
        raise Refused(f"could not read live {CONFIG_KEY} ({h.get('x-error', 'network error')}): {hint}")
    elif status != 200:
        raise Refused(f"live {CONFIG_KEY} returned HTTP {status}: {hint}")
    else:
        try:
            cfg = json.loads(body)
        except ValueError as e:
            raise Refused(f"live {CONFIG_KEY} is not valid JSON ({e}): {hint}")
        if not isinstance(cfg, dict):
            raise Refused(f"live {CONFIG_KEY} is not a JSON object: {hint}")
    live_out: list[tuple[str, str, str]] = []
    if cfg is not None:
        if cfg.get("release") is not None and not isinstance(cfg.get("release"), dict):
            raise Refused(f"live {CONFIG_KEY}: release must be an object: {hint}")
        raw_releases = cfg.get("releases")
        if raw_releases is not None and (not isinstance(raw_releases, list) or any(not isinstance(e, dict) for e in raw_releases)):
            raise Refused(f"live {CONFIG_KEY}: releases must be an array of objects: {hint}")
        seen_ids: set[str] = set()
        for label, rel in config_pointers(cfg):
            errs = release_pointer_problems(rel, label=label)
            if errs:
                raise Refused(f"live {label} pointer is invalid ({'; '.join(errs)}): {hint}")
            if rel["id"] in seen_ids:
                continue
            seen_ids.add(rel["id"])
            s2, h2, doc_bytes = get(f"{public_base}/{rel['path']}?cb={random.getrandbits(32):x}")
            if s2 == 0:
                raise Refused(f"could not read live {label} ({rel['path']}: {h2.get('x-error', 'network error')}): {hint}")
            if s2 != 200:
                raise Refused(f"live {label} ({rel['path']}) returned HTTP {s2}: {hint}")
            try:
                doc = json.loads(doc_bytes)
                det_sha, rec_sha = doc["detector"]["sha256"], doc["recognizer"]["sha256"]
            except (ValueError, KeyError, TypeError) as e:
                raise Refused(f"live {label} ({rel['path']}) is not a valid release document ({e}): {hint}")
            if not isinstance(det_sha, str) or not isinstance(rec_sha, str):
                raise Refused(f"live {label} ({rel['path']}) has invalid model sha256 fields: {hint}")
            live_out.append((f"live release {rel['id']}", det_sha, rec_sha))
    if live_out:
        return live_out
    out = []
    for v, row in runtimes.items():
        if not VERSION_RE.match(v) or version_tuple(v) < version_tuple(min_v) or (max_v and version_tuple(v) >= version_tuple(max_v)):
            continue
        b = row.get("bundledRelease") or {}
        out.append((f"{v}'s bundled release {b.get('id')}", b.get("detectorSha256", ""), b.get("recognizerSha256", "")))
    return out


def planned_config(args, lr: LocalRelease, block: dict, public_base: str) -> Optional[bytes]:
    """The config.json this run would publish (step 7), checked before anything is uploaded. None:
    no --config (the folder is published, the pointer not moved)."""
    if not args.config:
        return None
    set_pointer = bool(getattr(args, "set_pointer", False))
    set_releases = bool(getattr(args, "set_releases", False))
    if set_pointer and set_releases:
        raise Refused("--set-pointer and --set-releases cannot be used together")
    cfg = json.loads(Path(args.config).read_text())
    if set_releases:
        existing = cfg.get("releases")
        if existing is not None and not isinstance(existing, list):
            raise Refused(f"{args.config}: releases must be an array (or absent)")
        cfg["releases"] = upsert_release_entry(list(existing or []), block)
    elif set_pointer:
        cfg["release"] = block
    elif cfg.get("release") != block and not (isinstance(cfg.get("releases"), list) and block in cfg["releases"]):
        raise Refused(f"{args.config}: neither its release nor its releases[] field has this release's pointer; set it to\n{json.dumps(block, indent=2)}\n(or pass --set-pointer / --set-releases)")
    errs = validate_config(cfg, public_base)
    if errs:
        raise Refused("; ".join(errs))
    problem = webp_gate(cfg, public_base)
    if problem:
        raise Refused(problem)
    return (json.dumps(cfg, indent=2) + "\n").encode()


def publish_release(args, t: Target, s3=None, verify_live=None, node=node_verify, log: Callable[[str], None] = print,
                    get=None, runtimes: Optional[dict] = None) -> int:
    """publish-release (SETTINGS.md, "Publishing a release"): every check first (seal, runtimes,
    models vs --sessions, the geometric or spatial settings and index, the config it would write,
    remote state, the release index), then upload, the release index, verify live, and config.json
    last; with --set-pointer or --set-releases the --config file is rewritten only after config.json
    is uploaded. A dry run makes every check and writes nothing."""
    lr = load_local_release(Path(args.release), Path(args.legal) if args.legal else REPO / "release-legal")
    min_v, max_v = args.min_version, args.max_version
    if not min_v or not VERSION_RE.match(min_v) or (max_v and not VERSION_RE.match(max_v)):
        raise Refused("--min-version x.y.z is required (and --max-version, when given, is x.y.z)")
    requires_webgpu = bool(getattr(args, "requires_webgpu", False))
    eps = (lr.doc.get("runtime") or {}).get("executionProviders")
    if isinstance(eps, list) and eps == ["webgpu"] and not requires_webgpu:
        raise Refused("this release declares executionProviders=['webgpu'] only; pass --requires-webgpu so non-WebGPU browsers do not load it")
    runtimes = runtimes if runtimes is not None else json.loads(RUNTIMES_PATH.read_text())
    problems = runtime_problems(lr.doc, min_v, max_v, runtimes)
    if problems:
        raise Refused("; ".join(problems))
    if not args.sessions:
        changed = [label for label, d, r in live_models(t.public_base, runtimes, min_v, max_v, get=get)
                   if (d, r) != (lr.doc["detector"]["sha256"], lr.doc["recognizer"]["sha256"])]
        if changed:
            raise Refused(f"the models differ from {', '.join(changed)}: re-run with --sessions (both ONNX Runtime sessions in Node)")
    local = node(["--dir", str(Path(args.release)), "--expect-id", lr.id, *(["--sessions"] if args.sessions else [])])
    if not local.get("ok"):
        raise Refused(f"the runtime's own check refused the release: {local.get('reason')}")
    log(f"seal: release {lr.id} ok (bank {local['bankEntries']} entries, catalog {local['catalogCards']} cards, sessions {local['sessions']})")
    s3 = s3 or r2_client(t)
    geo_sha = None
    if args.geometric:
        geo_sha = args.geo_manifest_sha256
        if not geo_sha or not HEX64.fullmatch(geo_sha):
            raise Refused("--geometric needs --geo-manifest-sha256 (64 lowercase hex: the packed index's manifest.json)")
        gbytes = Path(args.geometric).read_bytes()
        if len(gbytes) > MAX_GEOMETRIC_BYTES:
            raise Refused(f"{args.geometric}: over {MAX_GEOMETRIC_BYTES} bytes")
        try:
            gsettings = json.loads(gbytes)
        except json.JSONDecodeError:
            raise Refused(f"{args.geometric}: not JSON")
        mkey = geo_index_key(gsettings, t.public_base)
        # The index goes first (publish-geo), immutable; it must be there, pinned and bound to this bank.
        if _remote(s3, t.bucket, mkey) is None:
            raise Refused(f"{mkey}: the index is not on the CDN; publish it first (publish-geo)")
        mfolder, mname = mkey.rsplit("/", 1)
        layout = geo_layout_problem(s3, t.bucket, mfolder + "/", flat=(mname == "manifest.json"))
        if layout:
            raise Refused(layout)
        mbytes = s3.get_object(Bucket=t.bucket, Key=mkey)["Body"].read()
        if hashlib.sha256(mbytes).hexdigest() != geo_sha:
            raise Refused(f"{mkey}: its sha256 is not --geo-manifest-sha256")
        m = json.loads(mbytes)
        problems = geo_binding_problems(m, lr.doc.get("bank"))
        cover = geo_cover_problem(m, next(f.data for f in lr.pinned if f.key.endswith("/" + lr.doc["bank"]["path"])))
        if problems or cover:
            raise Refused("unbound: " + "; ".join(problems + ([cover] if cover else [])))
        lr.geometric = ReleaseFile(f"{RELEASES_PREFIX}{lr.id}/geometric.json", gbytes, hashlib.sha256(gbytes).hexdigest(), "application/json")
        log(f"geometric: {mkey} is on the CDN, pinned and bound to the bank ({len(m.get('cards', []))} cards)")
    spatial_index_sha = None
    spatial_arg = getattr(args, "spatial", None)
    if spatial_arg:
        sp_path = Path(spatial_arg)
        if not sp_path.is_file():
            raise Refused(f"{sp_path}: missing")
        sbytes = sp_path.read_bytes()
        if len(sbytes) > MAX_SPATIAL_BYTES:
            raise Refused(f"{sp_path}: over {MAX_SPATIAL_BYTES} bytes")
        try:
            ssettings = json.loads(sbytes)
        except json.JSONDecodeError:
            raise Refused(f"{sp_path}: not JSON")
        if not isinstance(ssettings, dict) or ssettings.get("schemaVersion") != 1 or ssettings.get("kind") not in SPATIAL_KINDS:
            raise Refused(f"{sp_path}: must be a schemaVersion 1 {' or '.join(SPATIAL_KINDS)} JSON file")
        sp_cfg_problems = spatial_config_problems(ssettings)
        if sp_cfg_problems:
            raise Refused(f"{sp_path}: " + "; ".join(sp_cfg_problems))
        skey = spatial_index_key(ssettings, t.public_base)
        idx_info = ssettings.get("index") if isinstance(ssettings.get("index"), dict) else {}
        spatial_index_sha = idx_info.get("sha256")
        want_bytes = idx_info.get("bytes")
        if not isinstance(spatial_index_sha, str) or not HEX64.fullmatch(spatial_index_sha):
            raise Refused(f"{sp_path}: index.sha256 must be 64 lowercase hex digits")
        if not isinstance(want_bytes, int) or want_bytes <= len(SPATIAL_MAGIC):
            raise Refused(f"{sp_path}: index.bytes must be a positive integer")
        sp_bin_arg = getattr(args, "spatial_bin", None)
        if sp_bin_arg:
            bin_path = Path(sp_bin_arg)
        else:
            cand1 = sp_path.resolve().parent / Path(skey).name
            cand2 = Path(args.release).resolve() / Path(skey).name
            bin_path = cand1 if cand1.is_file() else cand2
        if not bin_path.is_file():
            raise Refused(f"{bin_path}: missing spatial binary (pass --spatial-bin FILE if stored elsewhere)")
        bdata = bin_path.read_bytes()
        if not bdata.startswith(SPATIAL_MAGIC):
            raise Refused(f"{bin_path}: does not start with {SPATIAL_MAGIC!r}")
        if len(bdata) != want_bytes or hashlib.sha256(bdata).hexdigest() != spatial_index_sha:
            raise Refused(f"{bin_path}: size or sha256 differs from {sp_path}")
        lr.spatial = ReleaseFile(f"{RELEASES_PREFIX}{lr.id}/spatial.json", sbytes, hashlib.sha256(sbytes).hexdigest(), "application/json")
        lr.spatial_bin = ReleaseFile(skey, bdata, spatial_index_sha, "application/octet-stream")
        log(f"spatial: {skey} verified locally ({len(bdata)} bytes, sha256 {spatial_index_sha[:16]})")
    if not args.geometric and not spatial_arg:
        log("note: no --geometric or --spatial: installs would run this release with both refinement stages off")
    block = pointer_block(lr, min_v, max_v, geo_sha, requires_webgpu=requires_webgpu, spatial_index_sha=spatial_index_sha)
    config = planned_config(args, lr, block, t.public_base)
    set_releases = bool(getattr(args, "set_releases", False))
    if config is not None:
        cfg_doc = json.loads(config)
        targets_releases = set_releases or (not args.set_pointer and isinstance(cfg_doc.get("releases"), list) and block in cfg_doc["releases"])
        if not getattr(args, "replace_live", False):  # the rest of the file must not be behind the live one
            if targets_releases:
                problem = live_config_gate(t.public_base, cfg_doc, get=get, check_release=True, check_releases=False,
                                           keep_releases_except=block)
            else:
                problem = live_config_gate(t.public_base, cfg_doc, get=get, check_release=False)
            if problem:
                raise Refused(problem)
        other_target: dict = {}
        if targets_releases and isinstance(cfg_doc.get("release"), dict):
            other_target["release"] = cfg_doc["release"]
        other_releases = [p for p in (cfg_doc.get("releases") or []) if p != block]
        if other_releases:
            other_target["releases"] = other_releases
        if other_target:
            problem = pointer_gate(t.public_base, other_target, get=get, runtimes=runtimes, verify_live=verify_live)
            if problem:
                raise Refused(problem)
    files = (lr.pinned + lr.legal
             + ([lr.spatial_bin] if lr.spatial_bin else [])
             + ([lr.geometric] if lr.geometric else [])
             + ([lr.spatial] if lr.spatial else [])
             + [lr.doc_file])
    todo, there = remote_state(s3, t.bucket, files, args.fix_metadata)
    index = read_release_index(s3, t.bucket)
    log(f"remote: {len(todo)} to upload, {len(there)} already there")
    for f in todo:
        log(f"  upload {f.key} ({len(f.data)} bytes)")
    log("pointer: " + json.dumps(block) + ("" if config is not None else " (no --config: not moved)"))
    if bundled_release_id() == lr.id:
        log(f"note: {lr.id} is the release the current build bundles: a pointer to it downloads nothing (a no-op move)")
    if args.dry_run:
        return 0
    if upload_release(s3, t.bucket, lr, todo, log):
        return 1
    write_release_index(s3, t.bucket, lr, log, idx=index, uploaded=bool(todo))
    verify_live = verify_live or verify_release_live
    if verify_live(t.public_base, candidate=lr.id, expect_sha=block["sha256"], sessions=args.sessions,
                   expect_files={f.key.rsplit("/", 1)[1]: f.sha256 for f in lr.legal},
                   geometric=block.get("geometric"), spatial=block.get("spatial")):
        log("the release folder did not verify live: config.json NOT written")
        return 1
    if config is None:
        log("no --config: the release folder is published; the pointer is not moved")
        return 0
    if execute(s3, t.bucket, None, config, log=log):
        return 1
    copy_failed = False
    if args.set_pointer or set_releases:  # only once the live file has it, so this copy is never ahead of the live one
        try:
            Path(args.config).write_bytes(config)
            log(f"{args.config}: {'releases[] updated' if set_releases else 'release set'}")
        except OSError as e:
            copy_failed = True
            log(f"{args.config} could NOT be written ({e}). The live config.json now names release {lr.id}; "
                "copy the live file into it by hand.")
    return 1 if verify(t.public_base, 4) or copy_failed else 0


def pointer_gate(public_base: str, target: dict, get=None, runtimes: Optional[dict] = None, verify_live=None) -> Optional[str]:
    """`publish --config` with `release` and/or `releases[]` (or a single pointer dict): why it may
    not go out, or None. Any pointer identical to one already live in `config.json` needs no new
    check (an emergency `namesOnly` must not wait on it); every new or changed pointer must verify
    live and be loadable by every extension version it reaches."""
    if not isinstance(target, dict):
        return None
    if "release" in target or "releases" in target or "schemaVersion" in target:
        pointers = config_pointers(target)
    else:
        pointers = [("release", target)]
    if not pointers:
        return None
    get = get or http_get
    status, _, body = get(f"{public_base}/{CONFIG_KEY}?cb={random.getrandbits(32):x}")
    live_cfg: Optional[dict] = None
    if status == 200:
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                live_cfg = parsed
        except ValueError:
            live_cfg = None
    live_ptrs = [p for _, p in config_pointers(live_cfg)] if live_cfg is not None else []
    problems: list[str] = []
    loaded_runtimes = runtimes
    for label, rel in pointers:
        if rel in live_ptrs:
            print(f"note: {label} pointer is already live ({rel['id']}); not checked again")
            continue
        # Cache-busted: never leave a cached 404 at the edge under a release's real URL.
        s2, _, doc_bytes = get(f"{public_base}/{rel['path']}?cb={random.getrandbits(32):x}")
        if s2 != 200:
            problems.append(f"{label} ({rel['id']}): its document is not on the CDN (HTTP {s2})")
            continue
        try:
            doc = json.loads(doc_bytes)
        except ValueError:
            problems.append(f"{label} ({rel['id']}): its document is not valid JSON")
            continue
        if loaded_runtimes is None:
            loaded_runtimes = json.loads(RUNTIMES_PATH.read_text())
        rt_problems = runtime_problems(doc, rel["minimumExtensionVersion"], rel.get("maximumExtensionVersion"), loaded_runtimes)
        if rt_problems:
            problems.extend(f"{label}: {p}" for p in rt_problems)
            continue
        if (verify_live or verify_release_live)(public_base, candidate=rel["id"], expect_sha=rel["sha256"],
                                                geometric=rel.get("geometric"), spatial=rel.get("spatial")):
            problems.append(f"config.json {label} points at release {rel['id']}, which does not verify live")
    return "; ".join(problems) if problems else None


def live_config_gate(public_base: str, cfg: dict, get=None, check_release: bool = True,
                     check_releases: bool = True, keep_releases_except: Optional[dict] = None) -> Optional[str]:
    """`publish --config` and `publish-release --config` without --replace-live: why this file may not
    replace the live config.json, or None. Card updates change the live file on their own
    (`publish-release --set-pointer` / `--set-releases` writes the pointer, `publish-l10n` adds a
    language), and the repository's cdn/config.json only catches up in the next release pull request
    (an owner decision). Until then a copy of it is behind, and publishing it would move installs
    back to an older release, wipe or alter `releases[]`, drop a language, or undo an emergency
    `namesOnly`, `geometric: false`, or `spatial: false`. So the file's `release` block must equal
    the live one (not checked for publish-release --set-pointer), its `releases` block must equal
    the live one (or, for --set-releases, preserve every unrelated live entry), every live
    `localizedArt` entry must be in it unchanged (new languages may be added), a live `namesOnly:
    true` must stay on, live `geometric: false` and `spatial: false` must stay off, and a live
    primary on a WebP generation must stay on that generation or a later one (an emergency
    `primary: null` or `namesOnly: true` file still goes through). A rollback, or a deliberate
    switch, passes --replace-live. No live file (HTTP 404) or one that is not JSON has nothing to
    keep, so it passes."""
    get = get or http_get
    status, _, body = get(f"{public_base}/{CONFIG_KEY}?cb={random.getrandbits(32):x}")
    if status == 404:
        return None
    if status != 200:
        return f"could not read the live config.json to compare with (HTTP {status}); try again, or pass --replace-live"
    try:
        live = json.loads(body)
    except ValueError:
        return None
    if not isinstance(live, dict):
        return None
    problems = []
    name = lambda r: r.get("id", "?") if isinstance(r, dict) else "none"
    list_name = lambda rs: "none" if rs is None else ("[" + ", ".join(name(r) for r in rs) + "]" if isinstance(rs, list) else "malformed")
    if check_release and live.get("release") != cfg.get("release"):
        lr, cr = live.get("release"), cfg.get("release")
        if name(lr) == name(cr):
            problems.append(f"its release block differs from the live one (both name release {name(cr)})")
        else:
            problems.append(f"it names release {name(cr)}, but the live file names {name(lr)}")
    if check_releases and live.get("releases") != cfg.get("releases"):
        lrs, crs = live.get("releases"), cfg.get("releases")
        if list_name(lrs) == list_name(crs):
            problems.append(f"its releases block differs from the live one (both name {list_name(crs)})")
        else:
            problems.append(f"its releases block is {list_name(crs)}, but the live file has {list_name(lrs)}")
    elif not check_releases and keep_releases_except is not None and isinstance(live.get("releases"), list):
        target_slot = pointer_tier_key(keep_releases_except)
        target_id = keep_releases_except.get("id")
        mine_rels = cfg.get("releases") if isinstance(cfg.get("releases"), list) else []
        for entry in live["releases"]:
            if not isinstance(entry, dict):
                continue
            if entry.get("id") == target_id or pointer_tier_key(entry) == target_slot:
                continue
            if entry not in mine_rels:
                problems.append(f"it drops or alters live releases[] entry {name(entry)}")
    mine = cfg.get("localizedArt") if isinstance(cfg.get("localizedArt"), dict) else {}
    for lang, entry in sorted((live.get("localizedArt") or {}).items()):
        if lang not in mine:
            problems.append(f"it drops the live localizedArt entry {lang!r}")
        elif mine[lang] != entry:
            problems.append(f"it changes the live localizedArt entry {lang!r}")
    if live.get("namesOnly") is True and cfg.get("namesOnly") is not True:
        problems.append("it turns off the live namesOnly switch")
    if live.get("geometric") is False and cfg.get("geometric") is not False:
        problems.append("it turns the geometric stage back on, which the live file switches off (geometric: false)")
    if live.get("spatial") is False and cfg.get("spatial") is not False:
        problems.append("it turns the spatial stage back on, which the live file switches off (spatial: false)")
    source = lambda c: c["primary"].get("template") if isinstance(c.get("primary"), dict) else None
    live_gen, mine_gen = webp_generation_of(source(live), public_base), webp_generation_of(source(cfg), public_base)
    emergency = cfg.get("namesOnly") is True or ("primary" in cfg and cfg["primary"] is None)
    if live_gen is not None and not emergency and (mine_gen is None or mine_gen < live_gen):
        problems.append(f"it switches the card pictures back from the WebP copies the live file uses "
                        f"({webp_folder(live_gen)}) to {source(cfg) or 'another source'}")
    if not problems:
        return None
    return ("this config.json is behind the live one: " + "; ".join(problems) + ". Card updates change the live "
            "file on their own, and the repository's copy catches up in the next release pull request. Start "
            "from a fresh copy of the live file instead, or bring the repository's copy up to date in a pull request "
            "(for a rollback or a deliberate switch, pass --replace-live)")


# ---------------------------------------------------------------------------- CLI

# ---------------------------------------------------------------------------- the geometric index

@dataclass
class GeoFile:
    name: str           # file name in the folder (manifest.json, shard-N.bin)
    data: bytes
    sha256: str
    content_type: str


def geo_plan(folder: Path, expect_sha256: str) -> tuple[str, list[GeoFile]]:
    """The packed index of `cardvision pack-features` in `folder`: its manifest must have the
    SHA-256 the extension pins (`expect_sha256`), and every shard the manifest names must be
    present with its SHA-256. Returns the CDN folder, `vision/geo/<first 16 hex of the source
    index's sha256>/`, and the files to upload, shards first and the manifest last."""
    if not HEX64.fullmatch(expect_sha256 or ""):
        raise Refused("--expect-sha256 must be 64 lowercase hex digits (the manifest's SHA-256 the extension pins)")
    mpath = folder / "manifest.json"
    if not mpath.is_file():
        raise Refused(f"{mpath}: missing")
    mbytes = mpath.read_bytes()
    msha = hashlib.sha256(mbytes).hexdigest()
    if msha != expect_sha256:
        raise Refused(f"manifest.json has SHA-256 {msha}, not the expected {expect_sha256}")
    try:
        m = json.loads(mbytes)
    except json.JSONDecodeError as e:
        raise Refused(f"manifest.json is not JSON ({e})")
    if not isinstance(m, dict) or m.get("schemaVersion") != 1 or m.get("kind") != "geometric-index-packed":
        raise Refused("manifest.json is not a packed geometric index (schemaVersion 1, kind geometric-index-packed)")
    source = (m.get("source") or {}).get("sha256") if isinstance(m.get("source"), dict) else None
    if not isinstance(source, str) or not HEX64.fullmatch(source):
        raise Refused("manifest.json: source.sha256 must be 64 lowercase hex digits")
    shards = m.get("shards")
    if not isinstance(shards, list) or not shards:
        raise Refused("manifest.json: shards must be a non-empty list")
    files: list[GeoFile] = []
    seen: set[str] = set()
    for i, sh in enumerate(shards):
        name = sh.get("path") if isinstance(sh, dict) else None
        sha = sh.get("sha256") if isinstance(sh, dict) else None
        if not isinstance(name, str) or not GEO_SHARD.fullmatch(name) or name in seen:
            raise Refused(f"manifest.json: shards[{i}].path must be a distinct shard-N.bin name")
        if not isinstance(sha, str) or not HEX64.fullmatch(sha):
            raise Refused(f"manifest.json: shards[{i}].sha256 must be 64 lowercase hex digits")
        seen.add(name)
        p = folder / name
        if not p.is_file():
            raise Refused(f"{p}: missing")
        data = p.read_bytes()
        got = hashlib.sha256(data).hexdigest()
        if got != sha:
            raise Refused(f"{name}: SHA-256 {got}, the manifest says {sha}")
        files.append(GeoFile(name, data, sha, "application/octet-stream"))
    files.append(GeoFile("manifest.json", mbytes, msha, "application/json"))
    return f"{GEO_PREFIX}{source[:16]}/", files


def _remote(s3, bucket: str, key: str) -> Optional[dict]:
    """HEAD of an object, or None when there is none."""
    try:
        return s3.head_object(Bucket=bucket, Key=key)
    except Exception as e:  # botocore's ClientError 404; anything else is a real error
        code = str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def _remote_sha(s3, bucket: str, key: str, head: dict) -> str:
    """The object's SHA-256: from the metadata this tool writes, else by reading it."""
    meta = {k.lower(): v for k, v in (head.get("Metadata") or {}).items()}
    if HEX64.fullmatch(meta.get("sha256", "")):
        return meta["sha256"]
    return hashlib.sha256(s3.get_object(Bucket=bucket, Key=key)["Body"].read()).hexdigest()


def _metadata_problems(head: dict, f: GeoFile) -> list[str]:
    out = []
    if head.get("ContentType") != f.content_type:
        out.append(f"content-type {head.get('ContentType')!r}, want {f.content_type!r}")
    if head.get("CacheControl") != GEO_CACHE:
        out.append(f"cache-control {head.get('CacheControl')!r}, want {GEO_CACHE!r}")
    return out


def _check(s3, bucket: str, key: str, f: GeoFile) -> Optional[str]:
    """Why the object at `key` is not exactly `f` (bytes, type, caching), or None."""
    head = _remote(s3, bucket, key)
    if head is None:
        return "missing"
    if head.get("ContentLength") != len(f.data) or _remote_sha(s3, bucket, key, head) != f.sha256:
        return "other bytes"
    problems = _metadata_problems(head, f)
    return "; ".join(problems) if problems else None


GEO_SERIES_FILE = re.compile(r"(manifest|shard)-[0-9a-f]{16}\.(json|bin)")


def geo_layout_problem(s3, bucket: str, folder: str, flat: bool) -> Optional[str]:
    """An index folder holds one layout only (contract Addendum 4): a flat index (manifest.json and
    shard-N.bin, written once) or a series (manifest-<16 hex>.json and shard-<16 hex>.bin, grown by
    appending). Writing one kind into a folder that holds the other is refused: the browser's cache
    keeps everything under the loaded manifest's folder, so the other kind's shards would never be
    freed. Listed through the S3 API."""
    names, token = [], None
    while True:
        page = s3.list_objects_v2(Bucket=bucket, Prefix=folder, **({"ContinuationToken": token} if token else {}))
        names += [o["Key"][len(folder):] for o in page.get("Contents", [])]
        if not page.get("IsTruncated"):
            break
        token = page.get("NextContinuationToken")
    if flat:
        series = [n for n in names if GEO_SERIES_FILE.fullmatch(n)]
        return f"{folder} holds a series index ({series[0]}…); a flat index never goes into a series folder" if series else None
    return f"{folder} holds a flat index (manifest.json); a series never starts in a flat folder" if "manifest.json" in names else None


def publish_geo(s3, bucket: str, folder: str, files: list[GeoFile], dry_run: bool = False,
                fix_metadata: bool = False, log: Callable[[str], None] = print) -> int:
    """Upload the index under `folder`, shards first, then the manifest only once every shard is
    checked (size, SHA-256, Content-Type, Cache-Control). Nothing is ever overwritten with other
    bytes: such an object refuses the run before anything is uploaded. An object with the same
    bytes but the wrong Content-Type or Cache-Control refuses it too, unless `fix_metadata`,
    which rewrites its metadata in place (a copy onto itself; the bytes do not change). Returns
    the number of failures (0: all published and checked)."""
    layout = geo_layout_problem(s3, bucket, folder, flat=True)
    if layout:
        raise Refused(layout)
    todo: list[GeoFile] = []
    to_fix: list[GeoFile] = []
    wrong_meta: list[str] = []
    for f in files:
        key = folder + f.name
        head = _remote(s3, bucket, key)
        if head is None:
            todo.append(f)
            continue
        if head.get("ContentLength") != len(f.data) or _remote_sha(s3, bucket, key, head) != f.sha256:
            raise Refused(f"{key} is already on the CDN with other bytes; an index folder is never overwritten")
        problems = _metadata_problems(head, f)
        if problems:
            wrong_meta.append(f"{key}: {'; '.join(problems)}")
            to_fix.append(f)
        else:
            log(f"same  {key} (already there)")
    if wrong_meta and not fix_metadata:
        raise Refused("already on the CDN with the right bytes but wrong metadata (re-run with --fix-metadata to "
                      "rewrite the metadata only): " + " | ".join(wrong_meta))
    for f in todo:
        log(f"{'would upload' if dry_run else 'upload'} {folder + f.name} ({len(f.data)} bytes)")
    for f in to_fix:
        log(f"{'would fix metadata of' if dry_run else 'fix metadata of'} {folder + f.name}")
    if dry_run:
        log(f"dry run: {len(todo)} to upload, {len(to_fix)} to fix, {len(files) - len(todo) - len(to_fix)} already there; nothing changed")
        return 0

    def put(f: GeoFile) -> Optional[str]:
        key = folder + f.name
        try:
            if f in to_fix:
                s3.copy_object(Bucket=bucket, Key=key, CopySource={"Bucket": bucket, "Key": key}, MetadataDirective="REPLACE",
                               ContentType=f.content_type, CacheControl=GEO_CACHE, Metadata={"sha256": f.sha256})
            elif f in todo:
                s3.put_object(Bucket=bucket, Key=key, Body=f.data, ContentType=f.content_type,
                              CacheControl=GEO_CACHE, Metadata={"sha256": f.sha256})
        except Exception as e:
            return f"upload failed: {e}"
        return _check(s3, bucket, key, f)

    shards = [f for f in files if f.name != "manifest.json"]
    manifest = [f for f in files if f.name == "manifest.json"]
    bad = 0
    for f in shards:
        problem = put(f)
        if problem:
            bad += 1
            log(f"FAILED {folder + f.name}: {problem}")
        else:
            log(f"ok    {folder + f.name}")
    if bad:
        # A manifest is never live before every shard it names is there and right.
        log(f"{bad} shard(s) failed; manifest.json NOT uploaded. Re-run to retry.")
        return bad
    for f in manifest:
        problem = put(f)
        if problem:
            bad += 1
            log(f"FAILED {folder + f.name}: {problem}")
        else:
            log(f"ok    {folder + f.name}")
    return bad


def verify_geo(public_base: str, folder: str, files: list[GeoFile], get=http_get) -> int:
    """Read the index back over HTTPS: every file's bytes, its Cache-Control, and the CORS header
    an extension's request gets."""
    bad = 0
    for f in files:
        url = f"{public_base}/{folder}{f.name}"
        status, h, body = get(url, origin="chrome-extension://kenbunshoku")
        problems = []
        if status != 200:
            problems.append(f"HTTP {status} {h.get('x-error', '')}".strip())
        else:
            if hashlib.sha256(body).hexdigest() != f.sha256:
                problems.append("bytes differ from the local file")
            if h.get("cache-control") != GEO_CACHE:
                problems.append(f"cache-control {h.get('cache-control')!r}, want {GEO_CACHE!r}")
            if (h.get("content-type") or "").split(";")[0].strip() != f.content_type:
                problems.append(f"content-type {h.get('content-type')!r}, want {f.content_type!r}")
            if nel_problem(h):
                problems.append(nel_problem(h))
            if h.get("access-control-allow-origin") not in ("*", "chrome-extension://kenbunshoku"):
                problems.append("no CORS header for an extension origin")
        if problems:
            bad += 1
            print(f"FAIL {url}: {'; '.join(problems)}")
        else:
            print(f"ok   {url} ({len(body)} bytes)")
    return bad


def l10n_plan(folder: Path, lang: str) -> tuple[str, list[GeoFile], str]:
    """A language's pictures in `folder`: list.json (`{ "<card id>": "<file>" }`) and every file it
    names, each <official id>.<first 8 of its sha256>.<ext> with image bytes of that type. Returns
    the CDN folder (`l10n/<lang>/`), the files to upload (pictures first, the list last, renamed
    list.<first 16 of its sha256>.json) and the list's SHA-256."""
    if not L10N_LANG.fullmatch(lang or "") or lang == "en":
        raise Refused("--lang must be a lowercase language code other than en (fr, ja…)")
    lpath = folder / "list.json"
    if not lpath.is_file():
        raise Refused(f"{lpath}: missing")
    lbytes = lpath.read_bytes()
    try:
        cards = json.loads(lbytes)
    except json.JSONDecodeError as e:
        raise Refused(f"list.json is not JSON ({e})")
    if not isinstance(cards, dict) or not cards:
        raise Refused("list.json must be a non-empty object { card id: file }")
    files: dict[str, GeoFile] = {}
    want = {"webp": "image/webp", "png": "image/png", "jpg": "image/jpeg"}
    for card_id, name in cards.items():
        m = L10N_FILE.fullmatch(name) if isinstance(name, str) else None
        if not isinstance(card_id, str) or not card_id or not m:
            raise Refused(f"list.json: {card_id!r} -> {name!r} is not <official id>.<8 hex>.<webp|png|jpg>")
        if name in files:
            continue
        p = folder / name
        if not p.is_file():
            raise Refused(f"{p}: missing")
        data = p.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if sha[:8] != m.group(2):
            raise Refused(f"{name}: its SHA-256 starts {sha[:8]}, not {m.group(2)}")
        ctype = sniff_type(data)
        if ctype != want[m.group(3)]:
            raise Refused(f"{name}: the bytes are {ctype or 'not an image'}, not {want[m.group(3)]}")
        files[name] = GeoFile(name, data, sha, ctype)
    lsha = hashlib.sha256(lbytes).hexdigest()
    out = sorted(files.values(), key=lambda f: f.name)
    out.append(GeoFile(f"list.{lsha[:16]}.json", lbytes, lsha, "application/json"))
    return f"{L10N_PREFIX}{lang}/", out, lsha


def publish_l10n(s3, bucket: str, folder: str, files: list[GeoFile], dry_run: bool = False,
                 fix_metadata: bool = False, log: Callable[[str], None] = print) -> int:
    """Upload a language's pictures, then its list once every picture is checked. A name already on
    the CDN with other bytes refuses the run before anything is uploaded (names carry the
    SHA-256, so it never should). Returns the number of failures."""
    todo, to_fix, wrong = [], [], []
    for f in files:
        key = folder + f.name
        head = _remote(s3, bucket, key)
        if head is None:
            todo.append(f)
            continue
        if head.get("ContentLength") != len(f.data) or _remote_sha(s3, bucket, key, head) != f.sha256:
            raise Refused(f"{key} is already on the CDN with other bytes; nothing written")
        problems = _metadata_problems(head, f)
        if problems:
            wrong.append(f"{key}: {'; '.join(problems)}")
            to_fix.append(f)
    if wrong and not fix_metadata:
        raise Refused("already on the CDN with the right bytes but wrong metadata (re-run with --fix-metadata): " + " | ".join(wrong[:5]))
    log(f"{folder}: {len(todo)} to upload, {len(to_fix)} to fix, {len(files) - len(todo) - len(to_fix)} already there")
    if dry_run:
        for f in todo[:10]:
            log(f"would upload {folder + f.name} ({len(f.data)} bytes)")
        if len(todo) > 10:
            log(f"… and {len(todo) - 10} more")
        log("dry run: nothing changed")
        return 0

    def put(f: GeoFile) -> Optional[str]:
        key = folder + f.name
        try:
            if f in to_fix:
                s3.copy_object(Bucket=bucket, Key=key, CopySource={"Bucket": bucket, "Key": key}, MetadataDirective="REPLACE",
                               ContentType=f.content_type, CacheControl=GEO_CACHE, Metadata={"sha256": f.sha256})
            else:
                s3.put_object(Bucket=bucket, Key=key, Body=f.data, ContentType=f.content_type,
                              CacheControl=GEO_CACHE, Metadata={"sha256": f.sha256})
        except Exception as e:
            return f"upload failed: {e}"
        return _check(s3, bucket, key, f)

    pictures = [f for f in todo + to_fix if not f.name.startswith("list.")]
    lists = [f for f in todo + to_fix if f.name.startswith("list.")]
    bad = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for f, problem in zip(pictures, pool.map(put, pictures)):
            if problem:
                bad += 1
                log(f"FAILED {folder + f.name}: {problem}")
    if bad:
        log(f"{bad} picture(s) failed; the list was NOT uploaded. Re-run to retry.")
        return bad
    for f in lists:
        problem = put(f)
        if problem:
            bad += 1
            log(f"FAILED {folder + f.name}: {problem}")
    log(f"{'ok' if not bad else 'FAILED'}: {len(pictures)} picture(s) uploaded" + ("" if bad else ", list last"))
    return bad


def localized_block(public_base: str, lang: str, list_sha: str) -> dict:
    folder = f"{public_base.rstrip('/')}/{L10N_PREFIX}{lang}/"
    return {lang: {"template": folder + "{sourceFile}", "list": f"{folder}list.{list_sha[:16]}.json", "listSha256": list_sha}}


def l10n_gate(cfg: dict, get=None) -> Optional[str]:
    """A config.json only names a language's list once that list is live with its SHA-256."""
    get = get or http_get
    for lang, entry in (cfg.get("localizedArt") or {}).items():
        status, _, body = get(entry["list"])
        if status != 200:
            return f"localizedArt.{lang}: the list is not live (HTTP {status} for {entry['list']})"
        if hashlib.sha256(body).hexdigest() != entry["listSha256"]:
            return f"localizedArt.{lang}: the live list has other bytes than listSha256"
    return None


def verify_l10n(public_base: str, lang: str, samples: int, get=http_get) -> int:
    """Read a language's pictures back as the live config.json names them: the list (SHA-256), and
    `samples` pictures (bytes, type, caching, CORS). Returns the number of problems."""
    bad = 0
    status, _, body = get(f"{public_base.rstrip('/')}/config.json")
    entry = (json.loads(body).get("localizedArt") or {}).get(lang) if status == 200 else None
    if not entry:
        print(f"FAIL the live config.json offers no pictures in {lang}")
        return 1
    status, _, lbytes = get(entry["list"])
    if status != 200 or hashlib.sha256(lbytes).hexdigest() != entry["listSha256"]:
        print(f"FAIL list {entry['list']}: HTTP {status} or other bytes")
        return 1
    cards = json.loads(lbytes)
    print(f"ok   list: {len(cards)} cards, {len(set(cards.values()))} pictures")
    names = sorted(set(cards.values()))
    step = max(1, len(names) // max(1, samples))
    for name in names[::step][:samples]:
        url = entry["template"].replace("{sourceFile}", name)
        status, h, data = get(url, origin="chrome-extension://verify")
        sha_ok = hashlib.sha256(data).hexdigest().startswith(name.rsplit(".", 2)[1])
        h = {k.lower(): v for k, v in h.items()}
        problems = [p for p, ok in (
            (f"HTTP {status}", status == 200), ("other bytes", sha_ok), (f"type {h.get('content-type')}", h.get("content-type") == sniff_type(data)),
            (f"cache-control {h.get('cache-control')}", h.get("cache-control") == GEO_CACHE),
            ("no CORS", h.get("access-control-allow-origin") == "*")) if not ok]
        print(("ok   " if not problems else "FAIL ") + url + ("" if not problems else ": " + "; ".join(problems)))
        bad += bool(problems)
    return bad


# ---------------------------------------------------------------------------- WebP copies of the art (`art/webp<N>/`)
#
# The catalog's English pictures are mostly PNG (about 310 KB on average). A generation folder holds a
# WebP copy of each, keyed by the same `art` path plus `.webp`, served immutable: config.json's
# primary template moves to `<base>/art/webp<N>/{art}.webp` and every installed version follows it,
# since the template is the only thing that names the folder. A generation never changes a picture:
# new art is added to it, but a replaced original needs a new generation (N+1).

WEBP_FOLDER = re.compile(r"webp([1-9][0-9]{0,2})")
WEBP_QUALITY = 75
WEBP_METHOD = 6
WEBP_INDEX_NAME = "index.json"


def webp_folder(generation: int) -> str:
    return f"{ART_PREFIX}webp{generation}/"


def webp_template(public_base: str, generation: int) -> str:
    return f"{public_base.rstrip('/')}/{webp_folder(generation)}{{art}}.webp"


def webp_generation_of(template: object, public_base: str) -> Optional[int]:
    """The generation a primary template serves, or None when it is not a WebP generation's."""
    if not isinstance(template, str):
        return None
    m = re.fullmatch(re.escape(public_base.rstrip("/") + "/" + ART_PREFIX) + r"webp([1-9][0-9]{0,2})/\{art\}\.webp", template)
    return int(m.group(1)) if m else None


def encode_webp(path: Path, quality: int) -> bytes:
    """One picture as WebP, full size: lossy at `quality`, alpha kept only when a pixel uses it, no
    metadata but the colour profile."""
    import io

    from PIL import Image  # lazily: only publish-webp needs Pillow

    with Image.open(path) as im:
        im.load()
        icc = im.info.get("icc_profile")
        alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
        im = im.convert("RGBA" if alpha else "RGB")
        if alpha and im.getchannel("A").getextrema() == (255, 255):
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=quality, method=WEBP_METHOD, **({"icc_profile": icc} if icc else {}))
        return buf.getvalue()


def read_webp_index(s3, bucket: str, generation: int) -> dict:
    key = webp_folder(generation) + WEBP_INDEX_NAME
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except Exception as e:
        code = str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))
        if code in ("NoSuchKey", "404", "NotFound"):
            return {}
        raise
    idx = json.loads(body)
    if not isinstance(idx, dict) or idx.get("schemaVersion") != 1 or not isinstance(idx.get("files"), dict):
        raise Refused(f"live {key} is malformed; refusing to merge into it")
    return idx


@dataclass
class WebpPlan:
    todo: list[LocalFile]      # originals with no copy in this generation yet
    unchanged: int
    changed: list[str]         # art paths whose original differs from the one the copy was made from


def webp_plan(files: list[LocalFile], live: dict) -> WebpPlan:
    have = live.get("files", {}) if isinstance(live, dict) else {}
    todo, changed, unchanged = [], [], 0
    for f in files:
        rec = have.get(f.path)
        if rec is None:
            todo.append(f)
        elif rec.get("source") != f.sha256:
            changed.append(f.path)
        else:
            unchanged += 1
    return WebpPlan(todo, unchanged, changed)


def publish_webp(s3, bucket: str, generation: int, files: list[LocalFile], quality: int = WEBP_QUALITY,
                 dry_run: bool = False, fix_metadata: bool = False, encode: Callable[[Path, int], bytes] = encode_webp,
                 log: Callable[[str], None] = print, workers: int = 8) -> int:
    """Encode and upload the WebP copy of every catalog picture missing from generation `generation`,
    check each one (size, SHA-256, type, caching), then write the generation's index of what landed.
    Never overwrites: an original that changed since its copy was made, or a key already holding a
    copy of another original, refuses the run before anything is uploaded. Returns failures."""
    folder = webp_folder(generation)
    live = read_webp_index(s3, bucket, generation)
    if live and (live.get("quality"), live.get("method")) != (quality, WEBP_METHOD):
        raise Refused(f"{folder} was made at quality {live.get('quality')}, method {live.get('method')}; a generation has one "
                      f"setting: use --quality {live.get('quality')}, or a new generation")
    plan = webp_plan(files, live)
    if plan.changed:
        shown = ", ".join(plan.changed[:10]) + (" …" if len(plan.changed) > 10 else "")
        raise Refused(f"{len(plan.changed)} original(s) changed since their WebP copy was made ({shown}); copies are "
                      f"immutable: publish into generation {generation + 1} and point config.json at it; nothing written")

    def head(f: LocalFile) -> tuple[LocalFile, Optional[dict]]:
        return f, _remote(s3, bucket, folder + f.path + ".webp")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        heads = list(pool.map(head, plan.todo))
    upload, adopt, to_fix, wrong = [], [], [], []
    for f, h in heads:
        if h is None:
            upload.append(f)
            continue
        meta = {k.lower(): v for k, v in (h.get("Metadata") or {}).items()}
        if meta.get("source-sha256") != f.sha256 or not HEX64.fullmatch(meta.get("sha256", "")):
            raise Refused(f"{folder}{f.path}.webp is already on the CDN, made from another original; nothing written")
        problems = _metadata_problems(h, GeoFile(f.path, b"", meta["sha256"], "image/webp"))
        if problems:
            wrong.append(f"{f.path}: {'; '.join(problems)}")
            to_fix.append((f, h, meta))
        else:
            adopt.append((f, h, meta))
    if wrong and not fix_metadata:
        raise Refused("already on the CDN with the right bytes but wrong metadata (re-run with --fix-metadata): " + " | ".join(wrong[:5]))
    mb = sum(f.bytes for f in upload) / 1e6
    log(f"{folder}: {len(upload)} to encode and upload ({mb:.1f} MB of originals), {len(adopt)} already uploaded but not "
        f"indexed, {len(to_fix)} to fix, {plan.unchanged} unchanged; quality {quality}, method {WEBP_METHOD}")
    if dry_run:
        for f in upload[:10]:
            log(f"would encode {f.path} -> {folder}{f.path}.webp")
        if len(upload) > 10:
            log(f"… and {len(upload) - 10} more")
        log("dry run: nothing changed")
        return 0

    landed: dict[str, dict] = {}
    for f, h, meta in adopt:
        landed[f.path] = {"sha256": meta["sha256"], "bytes": h.get("ContentLength"), "source": f.sha256}

    def fix(item) -> Optional[str]:
        f, h, meta = item
        key = folder + f.path + ".webp"
        try:
            s3.copy_object(Bucket=bucket, Key=key, CopySource={"Bucket": bucket, "Key": key}, MetadataDirective="REPLACE",
                           ContentType="image/webp", CacheControl=GEO_CACHE, Metadata=meta)
        except Exception as e:
            return f"metadata fix failed: {e}"
        landed[f.path] = {"sha256": meta["sha256"], "bytes": h.get("ContentLength"), "source": f.sha256}
        return None

    def put(f: LocalFile) -> Optional[str]:
        key = folder + f.path + ".webp"
        try:
            data = encode(f.file, quality)
        except Exception as e:
            return f"encode failed: {e}"
        if sniff_type(data) != "image/webp" or len(data) > MAX_IMAGE_BYTES:
            return "the encoder did not return a WebP picture under the size limit"
        sha = hashlib.sha256(data).hexdigest()
        g = GeoFile(f.path, data, sha, "image/webp")
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=data, ContentType="image/webp", CacheControl=GEO_CACHE,
                          Metadata={"sha256": sha, "source-sha256": f.sha256, "quality": str(quality)})
        except Exception as e:
            return f"upload failed: {e}"
        problem = _check(s3, bucket, key, g)
        if problem is None:
            landed[f.path] = {"sha256": sha, "bytes": len(data), "source": f.sha256}
        return problem

    bad = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [(item[0].path, pool.submit(fix, item)) for item in to_fix] + [(f.path, pool.submit(put, f)) for f in upload]
        for n, (path, fut) in enumerate(jobs, 1):
            problem = fut.result()
            if problem:
                bad += 1
                log(f"FAILED {folder}{path}.webp: {problem}")
            if n % 250 == 0 or n == len(jobs):
                log(f"webp: {n}/{len(jobs)}")
    merged = dict(live.get("files", {})) if live else {}
    merged.update(landed)
    sizes = [r["bytes"] for r in landed.values() if isinstance(r.get("bytes"), int)]
    index = {"schemaVersion": 1, "updatedAt": utc_now(), "quality": quality, "method": WEBP_METHOD,
             "files": dict(sorted(merged.items()))}
    s3.put_object(Bucket=bucket, Key=folder + WEBP_INDEX_NAME, Body=json.dumps(index, indent=1).encode(),
                  ContentType="application/json", CacheControl=INDEX_CACHE)
    log(f"index: {folder}{WEBP_INDEX_NAME} written ({len(merged)} paths)"
        + (f"; this run {sum(sizes) / 1e6:.1f} MB, {sum(sizes) / max(1, len(sizes)) / 1e3:.0f} KB a picture" if sizes else ""))
    if bad:
        log(f"{bad} picture(s) failed; they are not in the index. Re-run to retry.")
    else:
        log(f"primary template for config.json: {{\"id\": \"cdn\", \"template\": \"<OPCDN_PUBLIC_BASE>/{folder}{{art}}.webp\"}}")
    return bad


def webp_coverage_problem(public_base: str, generation: int, get=http_get) -> Optional[str]:
    """Why config.json may not name generation `generation` yet: every picture in art/index.json
    must have a copy there made from the same original."""
    bust = f"cb={random.getrandbits(32):x}"
    s1, _, art = get(f"{public_base}/{INDEX_KEY}?{bust}")
    s2, _, web = get(f"{public_base}/{webp_folder(generation)}{WEBP_INDEX_NAME}?{bust}")
    if s1 != 200 or s2 != 200:
        return f"WebP generation {generation}: cannot read {INDEX_KEY} (HTTP {s1}) or its index (HTTP {s2}); publish-webp first"
    originals = json.loads(art).get("files", {})
    copies = json.loads(web).get("files", {})
    missing = sorted(p for p, r in originals.items() if (copies.get(p) or {}).get("source") != r.get("sha256"))
    if missing:
        shown = ", ".join(missing[:5]) + (" …" if len(missing) > 5 else "")
        return f"WebP generation {generation} lacks a current copy of {len(missing)} picture(s) ({shown}); run publish-webp first"
    return None


def webp_gate(cfg: object, public_base: str, get=None) -> Optional[str]:
    """`publish --config` and `publish-release --config`: a primary on a WebP generation only goes out
    once that generation covers every picture on the CDN. A `namesOnly` file (the kill switch) is never
    held back."""
    if isinstance(cfg, dict) and cfg.get("namesOnly") is True:
        return None
    tpl = (cfg.get("primary") or {}).get("template") if isinstance(cfg, dict) and isinstance(cfg.get("primary"), dict) else None
    generation = webp_generation_of(tpl, public_base)
    return None if generation is None else webp_coverage_problem(public_base, generation, get or http_get)


def verify_webp(public_base: str, generation: int, samples: int, get=http_get) -> int:
    """Read a generation back over HTTPS: its coverage of art/index.json, and `samples` copies (bytes
    against the index, type, caching, CORS for an extension origin, no NEL). Returns failures."""
    bad = 0
    problem = webp_coverage_problem(public_base, generation, get)
    if problem:
        print(f"FAIL {problem}")
        bad += 1
    folder = webp_folder(generation)
    status, _, body = get(f"{public_base}/{folder}{WEBP_INDEX_NAME}?cb={random.getrandbits(32):x}")
    if status != 200:
        print(f"FAIL {folder}{WEBP_INDEX_NAME}: HTTP {status}")
        return bad + 1
    idx = json.loads(body)
    files = idx.get("files", {})
    total = sum(r.get("bytes") or 0 for r in files.values())
    print(f"ok   {folder}{WEBP_INDEX_NAME}: {len(files)} pictures, {total / 1e6:.0f} MB, quality {idx.get('quality')}")
    for path in random.sample(sorted(files), min(samples, len(files))):
        url = f"{public_base}/{folder}{urllib.parse.quote(path)}.webp"
        status, h, data = get(url, origin="chrome-extension://kenbunshoku")
        problems = []
        if status != 200:
            problems.append(f"HTTP {status}")
        else:
            if hashlib.sha256(data).hexdigest() != files[path].get("sha256"):
                problems.append("sha256 differs from the index")
            if (h.get("content-type") or "").split(";")[0].strip() != "image/webp":
                problems.append(f"content-type {h.get('content-type')!r}, want 'image/webp'")
            if h.get("cache-control") != GEO_CACHE:
                problems.append(f"cache-control {h.get('cache-control')!r}, want {GEO_CACHE!r}")
            if h.get("access-control-allow-origin") not in ("*", "chrome-extension://kenbunshoku"):
                problems.append("no CORS header for an extension origin")
            if nel_problem(h):
                problems.append(nel_problem(h))
        if problems:
            bad += 1
            print(f"FAIL {url}: {'; '.join(problems)}")
        else:
            print(f"ok   {url} ({len(data)} bytes)")
    return bad


def build(args, public_base: Optional[str]) -> tuple[list[LocalFile], int, int, Optional[bytes]]:
    config = load_config(Path(args.config), public_base) if args.config else None
    if not args.catalog:
        return [], 0, 0, config
    if not args.images:
        raise Refused("--catalog needs --images")
    paths, artless = catalog_art_paths(json.loads(Path(args.catalog).read_text()))
    files = scan_images(paths, Path(args.images))
    return files, artless, sum(len(v) for v in paths.values()), config


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=("plan", "publish", "verify", "publish-geo", "verify-geo", "selftest", "publish-release", "verify-release-live",
                                        "publish-l10n", "verify-l10n", "publish-webp", "verify-webp"))
    ap.add_argument("--lang", help="publish-l10n/verify-l10n: the language code (fr, ja…)")
    ap.add_argument("--catalog", help="catalog JSON (entries with an id and an `art` path or null)")
    ap.add_argument("--images", help="directory the `art` paths are relative to")
    ap.add_argument("--config", help="config.json to publish (SETTINGS.md); uploaded last")
    ap.add_argument("--env-file", help="read OPCDN_* entries from this file")
    ap.add_argument("--offline", action="store_true", help="plan: no credentials, treat the CDN as empty")
    ap.add_argument("--dry-run", action="store_true", help="publish: read the live index, print the plan, upload nothing")
    ap.add_argument("--samples", type=int, default=8, help="verify: images to fetch")
    ap.add_argument("--dir", help="publish-geo/verify-geo: the packed geometric index (manifest.json, shard-N.bin)")
    ap.add_argument("--expect-sha256", help="publish-geo/verify-geo: the manifest's SHA-256 the extension pins")
    ap.add_argument("--fix-metadata", action="store_true",
                    help="publish-geo/publish-release: rewrite the metadata of objects already there with the right bytes (bytes never change)")
    ap.add_argument("--release", help="publish-release: the release folder (named after its id; cardvision build-release)")
    ap.add_argument("--min-version", help="publish-release: the pointer's minimumExtensionVersion (x.y.z)")
    ap.add_argument("--max-version", help="publish-release: maximumExtensionVersion (exclusive); leave it out unless needed")
    ap.add_argument("--legal", help="publish-release: LICENSE, NOTICE, PROVENANCE.md for this release (default release-legal/)")
    ap.add_argument("--geometric", help="publish-release: the release's geometric settings file (index.path on this CDN)")
    ap.add_argument("--geo-manifest-sha256", help="publish-release: the SHA-256 of that index's manifest")
    ap.add_argument("--spatial", help="publish-release: the release's spatial settings file (spatial.json; uploads spatial.bin too)")
    ap.add_argument("--spatial-bin", help="publish-release: override local path to spatial.bin (default: beside --spatial or inside --release)")
    ap.add_argument("--requires-webgpu", action="store_true", help="publish-release: set requiresWebGpu: true on the pointer")
    ap.add_argument("--set-pointer", action="store_true", help="publish-release: write the pointer into --config's `release`, after config.json is uploaded")
    ap.add_argument("--set-releases", action="store_true", help="publish-release: upsert the pointer into --config's `releases[]`, after config.json is uploaded")
    ap.add_argument("--replace-live", action="store_true",
                    help="publish/publish-release --config: allow release/releases blocks, language entries, namesOnly, geometric, spatial or a WebP picture source that differ from the live config.json's (a rollback, or a deliberate switch)")
    ap.add_argument("--sessions", action="store_true", help="also start the ONNX Runtime sessions in Node (a new model)")
    ap.add_argument("--candidate", help="verify-release-live: a release id on the CDN, without a pointer")
    ap.add_argument("--config-url", help="verify-release-live: read the pointer from this config.json")
    ap.add_argument("--expect-id", help="verify-release-live: the id the pointer must name")
    ap.add_argument("--generation", type=int, help="publish-webp/verify-webp: the WebP generation (art/webp<N>/), 1 or more")
    ap.add_argument("--quality", type=int, default=WEBP_QUALITY, help=f"publish-webp: WebP quality (default {WEBP_QUALITY}); one per generation")
    args = ap.parse_args(argv)

    if args.command == "selftest":
        return selftest()
    if args.env_file:
        load_env_file(Path(args.env_file))
    try:
        if args.command == "verify":
            return 1 if verify(target_from_env(need_secrets=False).public_base, args.samples) else 0
        if args.command == "verify-release-live":
            base = target_from_env(need_secrets=False).public_base
            return 1 if verify_release_live(base, candidate=args.candidate, expect_id=args.expect_id, sessions=args.sessions,
                                            config_url=args.config_url) else 0
        if args.command == "verify-l10n":
            return 1 if verify_l10n(target_from_env(need_secrets=False).public_base, args.lang or "", args.samples) else 0
        if args.command == "publish-l10n":
            if not args.dir:
                raise Refused("publish-l10n needs --dir (list.json and its pictures)")
            folder, files, lsha = l10n_plan(Path(args.dir), args.lang or "")
            t = target_from_env()
            print(f"target: bucket {t.bucket}, served at {t.public_base}; folder {folder}")
            bad = publish_l10n(r2_client(t), t.bucket, folder, files, dry_run=args.dry_run, fix_metadata=args.fix_metadata)
            if not bad:
                print("config.json entry (add it under \"localizedArt\", then publish --config):")
                print(json.dumps(localized_block(t.public_base, args.lang, lsha), indent=2))
            return 1 if bad else 0
        if args.command in ("publish-webp", "verify-webp"):
            if not args.generation or not WEBP_FOLDER.fullmatch(f"webp{args.generation}"):
                raise Refused(f"{args.command} needs --generation N (1 to 999)")
            if args.command == "verify-webp":
                return 1 if verify_webp(target_from_env(need_secrets=False).public_base, args.generation, args.samples) else 0
            if not (1 <= args.quality <= 100):
                raise Refused("--quality must be 1 to 100")
            if not args.catalog or not args.images:
                raise Refused("publish-webp needs --catalog and --images (the same as publish)")
            t = target_from_env()
            files, _, _, _ = build(argparse.Namespace(config=None, catalog=args.catalog, images=args.images), t.public_base)
            print(f"target: bucket {t.bucket}, served at {t.public_base}; folder {webp_folder(args.generation)}")
            return 1 if publish_webp(r2_client(t), t.bucket, args.generation, files, quality=args.quality,
                                     dry_run=args.dry_run, fix_metadata=args.fix_metadata) else 0
        if args.command == "publish-release":
            if not args.release:
                raise Refused("publish-release needs --release DIR")
            return publish_release(args, target_from_env())
        if args.command in ("publish-geo", "verify-geo"):
            if not args.dir:
                raise Refused(f"{args.command} needs --dir")
            folder, files = geo_plan(Path(args.dir), args.expect_sha256 or "")
            if args.command == "verify-geo":
                return 1 if verify_geo(target_from_env(need_secrets=False).public_base, folder, files) else 0
            t = target_from_env()
            print(f"target: bucket {t.bucket}, served at {t.public_base}; folder {folder}")
            return 1 if publish_geo(r2_client(t), t.bucket, folder, files, dry_run=args.dry_run, fix_metadata=args.fix_metadata) else 0
        if args.command == "plan" and args.offline:
            base = os.environ.get("OPCDN_PUBLIC_BASE")
            files, artless, cards, config = build(args, base.rstrip("/") if base else None)
            print_plan(make_plan(files, {}, artless, cards), config)
            return 0
        if not args.catalog and not args.config:
            raise Refused("nothing to do: give --catalog/--images and/or --config")
        t = target_from_env()
        files, artless, cards, config = build(args, t.public_base)
        # A copy that is behind the live file must not move the pointer back or drop a language.
        if config is not None and args.command == "publish" and not args.replace_live:  # a dry run checks it too
            problem = live_config_gate(t.public_base, json.loads(config))
            if problem:
                raise Refused(problem + "; nothing written")
        # A pointer only ever moves to a folder that verifies live (this covers rollbacks too).
        cfg_doc = json.loads(config) if config is not None else None
        if cfg_doc is not None and config_pointers(cfg_doc) and args.command == "publish":  # a dry run checks it too
            problem = pointer_gate(t.public_base, cfg_doc)
            if problem:
                raise Refused(problem + "; nothing written")
        # Likewise a language's list is named only once it is live with its SHA-256.
        if config is not None and args.command == "publish":
            problem = l10n_gate(json.loads(config))
            if problem:
                raise Refused(problem + "; nothing written")
        # The primary only moves to WebP copies that cover every picture on the CDN.
        problem = webp_gate(json.loads(config), t.public_base) if config is not None and args.command == "publish" else None
        if problem:
            raise Refused(problem + "; nothing written")
        s3 = r2_client(t)
        live = read_live_index(s3, t.bucket)
        plan = make_plan(files, live, artless, cards) if args.catalog else None
        print(f"target: bucket {t.bucket}, served at {t.public_base}")
        if plan:
            print_plan(plan, config)
        else:
            print("config: config.json only")
        if args.command == "plan" or args.dry_run:
            return 0
        return 1 if execute(s3, t.bucket, plan, config) else 0
    except Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 3


# ---------------------------------------------------------------------------- selftest

def selftest() -> int:
    import tempfile

    def refused(fn) -> bool:
        try:
            fn()
        except Refused:
            return True
        return False

    jpg = b"\xff\xd8\xff\xe0" + b"x" * 100
    png = b"\x89PNG\r\n\x1a\n" + b"y" * 100
    base = "https://cdn.example.org"
    good_cfg = json.loads(Path(__file__).with_name("config.example.json").read_text())

    # target guards
    acct, kid, sec = "a" * 32, "b" * 32, "c" * 64
    env = {"OPCDN_R2_ACCOUNT_ID": acct, "OPCDN_R2_ACCESS_KEY_ID": kid, "OPCDN_R2_SECRET_ACCESS_KEY": sec,
           "OPCDN_PUBLIC_BASE": base, "OPCDN_BUCKET": "op-art"}
    assert target_from_env(env).public_base == base
    assert refused(lambda: target_from_env(env | {"R2_ACCOUNT_ID": acct})), "same account as another project"
    for k, v in (("OPCDN_R2_ACCOUNT_ID", f"https://{acct}.r2.cloudflarestorage.com"),
                 ("OPCDN_R2_ACCOUNT_ID", acct + " "), ("OPCDN_R2_ACCOUNT_ID", acct.upper()),
                 ("OPCDN_R2_ACCESS_KEY_ID", "x" * 40), ("OPCDN_R2_SECRET_ACCESS_KEY", "tokenvalue"),
                 ("OPCDN_BUCKET", "s3://op-art")):
        assert refused(lambda: target_from_env(env | {k: v})), (k, v)
    try:
        target_from_env(env | {"OPCDN_R2_SECRET_ACCESS_KEY": "s3cr3t-value"})
    except Refused as e:
        assert "s3cr3t" not in str(e), "never echo a credential"
    assert refused(lambda: target_from_env(env | {"OPCDN_BUCKET": "riftsight-assets"}))
    assert refused(lambda: target_from_env(env | {"OPCDN_PUBLIC_BASE": "https://assets.riftsight.gg"}))
    assert refused(lambda: target_from_env(env | {"OPCDN_PUBLIC_BASE": "http://cdn.example.org"}))
    assert refused(lambda: target_from_env({"OPCDN_PUBLIC_BASE": base}))
    assert target_from_env({"OPCDN_PUBLIC_BASE": base}, need_secrets=False)

    # catalog shapes and path rules
    for shape in ([{"id": "OP01-001", "art": "OP01-001.jpg"}, {"id": "X", "art": None}],
                  {"cards": [{"cardId": "OP01-001", "art": "OP01-001.jpg"}, {"cardId": "X", "art": None}]},
                  {"cards": {"OP01-001": {"art": "OP01-001.jpg"}, "X": {"art": None}}}):
        paths, artless = catalog_art_paths(shape)
        assert paths == {"OP01-001.jpg": ["OP01-001"]} and artless == 1, shape
    for bad in ("../x.jpg", "/x.jpg", "a//b.jpg", "x.gif", "a\\b.jpg", ""):
        assert refused(lambda b=bad: catalog_art_paths([{"id": "A", "art": b}])), bad
    assert refused(lambda: catalog_art_paths([{"id": "A"}])), "art field required"
    shared, _ = catalog_art_paths([{"id": "A", "art": "s.png"}, {"id": "B", "art": "s.png"}])
    assert shared == {"s.png": ["A", "B"]}

    # config contract
    assert validate_config(good_cfg, None) == []
    assert validate_config(good_cfg | {"cardLink": "https://x.example/?q={printedId}"}, None) == []
    good_cfg_here = good_cfg | {"primary": {"id": "cdn", "template": base + "/art/{art}"}}
    assert validate_config(good_cfg_here, base) == []
    assert validate_config(good_cfg, "https://other.example.org"), "primary must be on our base"
    for mutate in ({"schemaVersion": 2}, {"schemaVersion": True}, {"namesOnly": "no"},
                   {"fallbacks": None}, {"fallbacks": [{"id": "c", "template": "http://x/{cardId}"}]},
                   {"fallbacks": [{"id": "c", "template": "https://x/{name}"}]},
                   {"cardLink": "https://assets.riftsight.gg/{cardId}"}, {"primary": {"template": "https://x/{art}"}},
                   {"primary": {"id": "cdn", "template": "https://cdn.example.org/art/{sourceFile}"}}):
        assert validate_config(good_cfg | mutate, None), mutate
    for value in (True, False, None):
        assert validate_config(good_cfg | {"geometric": value}, None) == [], value
    for value in ("false", 0, 1, {}):
        assert validate_config(good_cfg | {"geometric": value}, None), value
    no_primary = dict(good_cfg); del no_primary["primary"]
    assert validate_config(no_primary, None), "primary required"
    assert validate_config(good_cfg | {"primary": None, "namesOnly": True, "fallbacks": [], "cardLink": None}, base) == []
    # cardLink is obsolete: absent or malformed only warns; pointing at another project still refuses
    no_link = dict(good_cfg); no_link.pop("cardLink", None)
    warned: list[str] = []
    assert validate_config(no_link, None, warned) == [] and warned, "cardLink absent: a warning, not a refusal"
    warned = []
    assert validate_config(good_cfg | {"cardLink": "http://x.example/{cardId}"}, None, warned) == [] and warned
    assert validate_config(good_cfg | {"cardLink": "https://assets.riftsight.gg/{cardId}"}, None), "another project"
    for foreign in ("http://assets.riftsight.gg/{cardId}", "HTTPS://Assets.RiftSight.gg/{cardId}"):
        warned = []
        assert validate_config(good_cfg | {"cardLink": foreign}, None, warned), f"another project, any scheme: {foreign}"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "images"
        (root / "jp").mkdir(parents=True)
        (root / "OP01-001.jpg").write_bytes(jpg)
        (root / "jp" / "P-001.png").write_bytes(png)
        (root / "fake.png").write_bytes(b"<html>not found</html>")
        (root / "png-named.jpg").write_bytes(png)
        (Path(tmp) / "outside.jpg").write_bytes(jpg)

        paths = {"OP01-001.jpg": ["OP01-001"], "jp/P-001.png": ["P-001"]}
        files = scan_images(paths, root)
        assert [f.path for f in files] == ["OP01-001.jpg", "jp/P-001.png"]
        assert refused(lambda: scan_images({"missing.jpg": ["M"]}, root))
        assert refused(lambda: scan_images({"fake.png": ["F"]}, root)), "not an image"
        renamed = scan_images({"png-named.jpg": ["R"]}, root)
        assert renamed[0].content_type == "image/png", "type comes from the bytes"
        assert make_plan(renamed, {}, 0, 1).mismatched == {".jpg holding image/png": 1}
        s3r = []
        class Rec:
            def put_object(self, **kw): s3r.append(kw)
        execute(Rec(), "b", make_plan(renamed, {}, 0, 1), None, workers=1, log=lambda _: None)
        assert s3r[0]["Key"] == "art/png-named.jpg" and s3r[0]["ContentType"] == "image/png"
        (root / "escape.jpg").symlink_to(Path(tmp) / "outside.jpg")
        assert refused(lambda: scan_images({"escape.jpg": ["E"]}, root)), "symlink escape"

        # plan: new / changed / unchanged / live-only, merged index
        live = {"schemaVersion": 1, "files": {
            "OP01-001.jpg": {"sha256": files[0].sha256, "bytes": files[0].bytes},
            "jp/P-001.png": {"sha256": "0" * 64, "bytes": 1},
            "OLD-001.jpg": {"sha256": "1" * 64, "bytes": 1}}}
        plan = make_plan(files, live, 0, 2)
        assert (len(plan.new), len(plan.changed), plan.unchanged, plan.live_only) == (0, 1, 1, 1)
        assert "OLD-001.jpg" in plan.index["files"], "uploads are additive"
        fresh = make_plan(files, {}, 0, 2)
        assert len(fresh.new) == 2 and fresh.live_only == 0

        # execute: order, headers, failure handling
        class FakeS3:
            def __init__(self, fail_keys=()):
                self.puts, self.fail_keys = [], set(fail_keys)

            def put_object(self, *, Bucket, Key, Body, ContentType, CacheControl):
                if Key in self.fail_keys:
                    raise RuntimeError("boom")
                self.puts.append((Key, ContentType, CacheControl, Body))

        cfg_bytes = json.dumps(good_cfg_here).encode()
        s3 = FakeS3()
        assert execute(s3, "b", make_plan(files, {}, 0, 2), cfg_bytes, workers=1, log=lambda _: None) == 0
        keys = [p[0] for p in s3.puts]
        assert set(keys[:2]) == {"art/OP01-001.jpg", "art/jp/P-001.png"}
        assert keys[2:] == [INDEX_KEY, CONFIG_KEY], keys
        assert dict((p[0], (p[1], p[2])) for p in s3.puts)["art/jp/P-001.png"] == ("image/png", ART_CACHE)
        assert s3.puts[-1][2] == CONFIG_CACHE

        s3 = FakeS3(fail_keys={"art/jp/P-001.png"})
        assert execute(s3, "b", make_plan(files, {}, 0, 2), cfg_bytes, workers=1, log=lambda _: None) == 1
        keys = [p[0] for p in s3.puts]
        assert CONFIG_KEY not in keys, "no config after a failed image"
        index = json.loads(next(p[3] for p in s3.puts if p[0] == INDEX_KEY))
        assert "jp/P-001.png" not in index["files"] and "OP01-001.jpg" in index["files"]

        s3 = FakeS3()
        assert execute(s3, "b", make_plan(files, {"schemaVersion": 1, "files": {
            f.path: {"sha256": f.sha256, "bytes": f.bytes} for f in files}}, 0, 2), None,
            workers=1, log=lambda _: None) == 0
        assert [p[0] for p in s3.puts] == [INDEX_KEY], "nothing changed: only the index"

        s3 = FakeS3()
        assert execute(s3, "b", None, cfg_bytes, log=lambda _: None) == 0
        assert [p[0] for p in s3.puts] == [CONFIG_KEY], "config-only publish leaves the index alone"

        # verify against a fake public CDN
        index_body = json.dumps({"schemaVersion": 1, "files": {f.path: {"sha256": f.sha256, "bytes": f.bytes, "contentType": f.content_type} for f in files}}).encode()
        store = {
            CONFIG_KEY: (200, {"content-type": "application/json", "cache-control": CONFIG_CACHE, "access-control-allow-origin": "*"}, cfg_bytes),
            INDEX_KEY: (200, {"content-type": "application/json"}, index_body),
            "art/OP01-001.jpg": (200, {"content-type": "image/jpeg", "cache-control": ART_CACHE}, jpg),
            "art/jp/P-001.png": (200, {"content-type": "image/png", "cache-control": ART_CACHE}, png),
        }

        def fake_get(url, origin=None):
            key = urllib.parse.unquote(url[len(base) + 1:].split("?")[0])
            return store.get(key, (404, {}, b""))

        quiet = open(os.devnull, "w")
        stdout, sys.stdout = sys.stdout, quiet
        try:
            assert verify(base, 5, get=fake_get) == 0
            good_config = store[CONFIG_KEY]
            store[CONFIG_KEY] = (200, {**good_config[1], "nel": '{"report_to":"cf-nel"}', "report-to": "{}"}, cfg_bytes)
            assert verify(base, 5, get=fake_get) == 1, "NEL/Report-To on the zone"
            store[CONFIG_KEY] = good_config
            store["art/jp/P-001.png"] = (200, {"content-type": "image/png", "cache-control": ART_CACHE}, png + b"!")
            assert verify(base, 5, get=fake_get) == 1, "sha mismatch"
            store[CONFIG_KEY] = (200, {"content-type": "application/json", "cache-control": CONFIG_CACHE}, cfg_bytes)
            assert verify(base, 5, get=fake_get) == 2, "missing CORS"
            assert verify(base, 5, get=lambda url, origin=None: (0, {"x-error": "gaierror: no such host"}, b"")) == 1
        finally:
            sys.stdout = stdout
            quiet.close()

        # env file reads only OPCDN_* entries
        envf = Path(tmp) / ".env"
        envf.write_text("export OPCDN_BUCKET='op-art'\nR2_SECRET_ACCESS_KEY=nope\n# c\n")
        saved = {k: os.environ.get(k) for k in ("OPCDN_BUCKET", "R2_SECRET_ACCESS_KEY")}
        try:
            os.environ.pop("R2_SECRET_ACCESS_KEY", None)
            load_env_file(envf)
            assert os.environ["OPCDN_BUCKET"] == "op-art" and "R2_SECRET_ACCESS_KEY" not in os.environ
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    # the geometric index: plan, publish (fake R2), verify (fake HTTPS)
    class FakeS3:
        def __init__(self, corrupt: bool = False, fail_on: Optional[str] = None):
            self.objects: dict[str, dict] = {}
            self.puts: list[str] = []
            self.copies: list[str] = []
            self.corrupt = corrupt
            self.fail_on = fail_on

        def copy_object(self, Bucket, Key, CopySource, MetadataDirective, ContentType, CacheControl, Metadata):
            assert CopySource == {"Bucket": Bucket, "Key": Key} and MetadataDirective == "REPLACE"
            self.copies.append(Key)
            o = self.objects[Key]
            o.update(ContentType=ContentType, CacheControl=CacheControl, Metadata=Metadata)

        def head_object(self, Bucket, Key):
            o = self.objects.get(Key)
            if o is None:
                e = Exception("404")
                e.response = {"Error": {"Code": "404"}}
                raise e
            return {"ContentLength": len(o["Body"]), "Metadata": dict(o.get("Metadata", {})),
                    "ContentType": o.get("ContentType"), "CacheControl": o.get("CacheControl")}

        def get_object(self, Bucket, Key):
            import io
            return {"Body": io.BytesIO(self.objects[Key]["Body"])}

        def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
            keys = sorted(k for k in self.objects if k.startswith(Prefix))
            start = int(ContinuationToken or 0)
            page = keys[start:start + 2]  # two per page, so the paging is exercised
            more = start + 2 < len(keys)
            return {"Contents": [{"Key": k} for k in page], "IsTruncated": more, **({"NextContinuationToken": str(start + 2)} if more else {})}

        def put_object(self, Bucket, Key, Body, ContentType, CacheControl, Metadata):
            if self.fail_on and Key.endswith(self.fail_on):
                raise OSError("connection reset")
            self.puts.append(Key)
            self.objects[Key] = {"Body": (Body + b"!" if self.corrupt else Body), "ContentType": ContentType,
                                 "CacheControl": CacheControl, "Metadata": Metadata}

    with tempfile.TemporaryDirectory() as tmp:
        g = Path(tmp) / "packed"
        g.mkdir()
        shard0, shard1 = b"\x01" * 64, b"\x02" * 96
        src = "cd676903704f456d" + "e" * 48
        man = {"schemaVersion": 1, "kind": "geometric-index-packed", "source": {"sha256": src},
               "shards": [{"path": "shard-0.bin", "sha256": hashlib.sha256(shard0).hexdigest(), "rows": 2},
                          {"path": "shard-1.bin", "sha256": hashlib.sha256(shard1).hexdigest(), "rows": 3}]}
        (g / "shard-0.bin").write_bytes(shard0)
        (g / "shard-1.bin").write_bytes(shard1)
        mbytes = json.dumps(man).encode()
        (g / "manifest.json").write_bytes(mbytes)
        msha = hashlib.sha256(mbytes).hexdigest()
        assert refused(lambda: geo_plan(g, "0" * 64)), "manifest sha must be the pinned one"
        assert refused(lambda: geo_plan(g, "")), "the pin is required"
        folder, gfiles = geo_plan(g, msha)
        assert folder == "vision/geo/cd676903704f456d/", folder
        assert [f.name for f in gfiles] == ["shard-0.bin", "shard-1.bin", "manifest.json"], "shards first, manifest last"
        assert [f.content_type for f in gfiles] == ["application/octet-stream"] * 2 + ["application/json"]
        quiet = lambda _m: None

        s3 = FakeS3()
        assert publish_geo(s3, "b", folder, gfiles, dry_run=True, log=quiet) == 0 and s3.puts == [], "dry run uploads nothing"
        assert publish_geo(s3, "b", folder, gfiles, log=quiet) == 0
        assert s3.puts == [folder + "shard-0.bin", folder + "shard-1.bin", folder + "manifest.json"]
        o = s3.objects[folder + "manifest.json"]
        assert o["ContentType"] == "application/json" and o["CacheControl"] == GEO_CACHE == "public, max-age=31536000, immutable"
        assert s3.objects[folder + "shard-0.bin"]["ContentType"] == "application/octet-stream"
        assert publish_geo(s3, "b", folder, gfiles, log=quiet) == 0 and len(s3.puts) == 3, "a re-run keeps what is there"
        s3.objects[folder + "shard-1.bin"]["Metadata"] = {}
        assert publish_geo(s3, "b", folder, gfiles, log=quiet) == 0 and len(s3.puts) == 3, "same bytes without metadata: read and kept"
        s3.objects[folder + "shard-1.bin"]["Body"] = b"\x03" * 96
        assert refused(lambda: publish_geo(s3, "b", folder, gfiles, log=quiet)), "never overwrite other bytes"
        assert len(s3.puts) == 3, "a conflict uploads nothing"
        corrupt = FakeS3(corrupt=True)
        assert publish_geo(corrupt, "b", folder, gfiles, log=quiet) == 2, "the HEAD check catches bad shards"
        assert folder + "manifest.json" not in corrupt.objects, "no manifest before every shard checks out"
        broken = FakeS3(fail_on="shard-1.bin")
        assert publish_geo(broken, "b", folder, gfiles, log=quiet) == 1, "a PUT that throws mid-run"
        assert folder + "manifest.json" not in broken.objects and folder + "shard-0.bin" in broken.objects
        assert publish_geo(FakeS3(), "b", folder, gfiles, log=quiet) == 0
        # One layout per folder (Addendum 4): a flat index never goes where a series is, and back.
        mixed = FakeS3()
        for k in ("manifest-0123456789abcdef.json", "shard-0123456789abcdef.bin", "x.txt"):
            mixed.objects[folder + k] = {"Body": b"x"}
        assert refused(lambda: publish_geo(mixed, "b", folder, gfiles, log=quiet)) and not mixed.puts, "flat into a series folder"
        assert geo_layout_problem(s3, "b", folder, flat=False), "a series into the flat folder just published"
        assert geo_layout_problem(s3, "b", "vision/geo/0123456789abcdef/", flat=False) is None, "an empty folder takes either"
        # The same bytes with the wrong metadata: refused, or fixed in place with --fix-metadata.
        meta = FakeS3()
        publish_geo(meta, "b", folder, gfiles, log=quiet)
        meta.objects[folder + "shard-0.bin"]["CacheControl"] = "public, max-age=60"
        meta.objects[folder + "manifest.json"]["ContentType"] = "text/plain"
        before_bytes = {k: v["Body"] for k, v in meta.objects.items()}
        assert refused(lambda: publish_geo(meta, "b", folder, gfiles, log=quiet)), "wrong metadata is reported, not kept"
        assert publish_geo(meta, "b", folder, gfiles, dry_run=True, fix_metadata=True, log=quiet) == 0 and meta.copies == []
        assert publish_geo(meta, "b", folder, gfiles, fix_metadata=True, log=quiet) == 0
        assert sorted(meta.copies) == sorted([folder + "shard-0.bin", folder + "manifest.json"]) and len(meta.puts) == 3
        assert {k: v["Body"] for k, v in meta.objects.items()} == before_bytes, "metadata fixes never change bytes"
        assert meta.objects[folder + "shard-0.bin"]["CacheControl"] == GEO_CACHE
        assert meta.objects[folder + "manifest.json"]["ContentType"] == "application/json"

        (g / "shard-1.bin").write_bytes(b"\x09" * 96)
        assert refused(lambda: geo_plan(g, msha)), "a shard that does not match the manifest"
        (g / "shard-1.bin").write_bytes(shard1)
        bad_man = json.dumps(man | {"shards": [{"path": "../shard-0.bin", "sha256": man["shards"][0]["sha256"]}]}).encode()
        (g / "manifest.json").write_bytes(bad_man)
        assert refused(lambda: geo_plan(g, hashlib.sha256(bad_man).hexdigest())), "shard names are plain"
        (g / "manifest.json").write_bytes(mbytes)

        served = {f"{base}/{folder}{f.name}": f.data for f in gfiles}

        def geo_get(url, origin=None, cache="public, max-age=31536000, immutable", cors="*", body=None, ctype=None, extra=None):
            if url not in served:
                return 404, {}, b""
            t = ctype or ("application/json" if url.endswith(".json") else "application/octet-stream")
            return 200, {"cache-control": cache, "access-control-allow-origin": cors, "content-type": t, **(extra or {})}, body if body is not None else served[url]

        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            assert verify_geo(base, folder, gfiles, get=geo_get) == 0
            assert verify_geo(base, folder, gfiles, get=lambda u, origin=None: geo_get(u, origin, cache="public, max-age=60")) == 3
            assert verify_geo(base, folder, gfiles, get=lambda u, origin=None: geo_get(u, origin, cors="")) == 3
            assert verify_geo(base, folder, gfiles, get=lambda u, origin=None: geo_get(u, origin, body=b"x")) == 3
            assert verify_geo(base, folder, gfiles, get=lambda u, origin=None: (404, {}, b"")) == 3
            assert verify_geo(base, folder, gfiles, get=lambda u, origin=None: geo_get(u, origin, ctype="text/plain")) == 3
            assert verify_geo(base, folder, gfiles, get=lambda u, origin=None: geo_get(u, origin, extra={"nel": '{"report_to":"cf-nel"}'})) == 3
            assert verify_geo(base, folder, gfiles, get=lambda u, origin=None: geo_get(u, origin, extra={"report-to": "{}"})) == 3

    # pictures in other languages: plan, publish (fake R2), config checks and the live-list gate
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "fr"
        d.mkdir()
        webp = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"z" * 40
        wname = f"OP17-040.{hashlib.sha256(webp).hexdigest()[:8]}.webp"
        (d / wname).write_bytes(webp)
        listing = json.dumps({"OP17-040": wname, "OP17-040_r1": wname}).encode()
        (d / "list.json").write_bytes(listing)
        lsha = hashlib.sha256(listing).hexdigest()
        folder, lfiles, got = l10n_plan(d, "fr")
        assert folder == "l10n/fr/" and got == lsha
        assert [f.name for f in lfiles] == [wname, f"list.{lsha[:16]}.json"], "pictures once each, the list last"
        assert refused(lambda: l10n_plan(d, "en")) and refused(lambda: l10n_plan(d, "FR")), "en and odd codes refused"
        (d / "list.json").write_bytes(json.dumps({"OP17-040": "OP17-040.00000000.webp"}).encode())
        assert refused(lambda: l10n_plan(d, "fr")), "a missing picture refuses"
        (d / "OP17-040.00000000.webp").write_bytes(webp)
        assert refused(lambda: l10n_plan(d, "fr")), "a name must carry its own sha256"
        bad = f"OP17-041.{hashlib.sha256(png).hexdigest()[:8]}.webp"
        (d / bad).write_bytes(png)
        (d / "list.json").write_bytes(json.dumps({"OP17-041": bad}).encode())
        assert refused(lambda: l10n_plan(d, "fr")), "PNG bytes under a .webp name refuse"
        (d / "list.json").write_bytes(json.dumps({"OP17-040": "../x.webp"}).encode())
        assert refused(lambda: l10n_plan(d, "fr")), "a path refuses"
        (d / "list.json").write_bytes(listing)
        quiet = lambda _m: None
        s3 = FakeS3()
        assert publish_l10n(s3, "b", folder, lfiles, dry_run=True, log=quiet) == 0 and s3.puts == []
        assert publish_l10n(s3, "b", folder, lfiles, log=quiet) == 0
        assert s3.puts == [folder + wname, folder + f"list.{lsha[:16]}.json"], "the list goes up last"
        assert publish_l10n(s3, "b", folder, lfiles, log=quiet) == 0 and len(s3.puts) == 2, "a re-run uploads nothing"
        s3.objects[folder + wname]["Body"] = b"other"
        s3.objects[folder + wname]["Metadata"] = {}
        assert refused(lambda: publish_l10n(s3, "b", folder, lfiles, log=quiet)), "never overwrites other bytes"
        broken = FakeS3(fail_on=wname)
        assert publish_l10n(broken, "b", folder, lfiles, log=quiet) == 1 and broken.puts == [], "no list when a picture fails"

        base = "https://cdn.example.org"
        block = localized_block(base, "fr", lsha)
        assert block == {"fr": {"template": base + "/l10n/fr/{sourceFile}", "list": f"{base}/l10n/fr/list.{lsha[:16]}.json", "listSha256": lsha}}
        cfg = good_cfg | {"localizedArt": block}
        assert localized_art_problems(block, base) == [] and localized_art_problems(None, base) == []
        assert validate_config(cfg, None) == [], validate_config(cfg, None)
        for mutate in ({"en": block["fr"]}, {"fr": block["fr"] | {"listSha256": "x"}}, {"fr": block["fr"] | {"extra": 1}},
                       {"fr": block["fr"] | {"template": base + "/l10n/ja/{sourceFile}"}},
                       {"fr": block["fr"] | {"list": base + "/l10n/fr/list.json"}},
                       {"fr": block["fr"] | {"list": f"{base}/l10n/fr/list.{'0' * 16}.json"}},
                       {"fr": block["fr"] | {"template": "https://assets.riftsight.gg/l10n/fr/{sourceFile}"}}, "fr"):
            assert localized_art_problems(mutate, base), mutate
        assert localized_art_problems(block, "https://other.example.org"), "must be on our base"
        assert l10n_gate(cfg, get=lambda u: (200, {}, listing)) is None
        assert l10n_gate(cfg, get=lambda u: (404, {}, b"")), "a list that is not live refuses the config"
        assert l10n_gate(cfg, get=lambda u: (200, {}, b"{}")), "a live list with other bytes refuses the config"
        assert l10n_gate(good_cfg, get=lambda u: (404, {}, b"")) is None, "no localizedArt: nothing to check"

        def l10n_get(u, origin=None, cfg_body=None, ctype="image/webp"):
            if u == base + "/config.json":
                return 200, {}, json.dumps(cfg if cfg_body is None else cfg_body).encode()
            if u.endswith(".json"):
                return 200, {}, listing
            return 200, {"Content-Type": ctype, "Cache-Control": GEO_CACHE, "Access-Control-Allow-Origin": "*"}, webp
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            assert verify_l10n(base, "fr", 4, get=l10n_get) == 0
            assert verify_l10n(base, "ja", 4, get=l10n_get) == 1, "a language the live config does not offer"
            assert verify_l10n(base, "fr", 4, get=lambda u, origin=None: l10n_get(u, origin, ctype="image/png")) == 1

    selftest_releases(refused)
    # Checks that node_verify gives the run a time limit, fails a run that never finishes, and fails
    # an "ok" line from a run that then exits with an error.
    import subprocess

    def hangs(*a, **k):
        assert k.get("timeout") == NODE_VERIFY_TIMEOUT_S, "node_verify gives the run a time limit"
        raise subprocess.TimeoutExpired(a[0], k["timeout"])
    assert "within" in node_verify([], run=hangs)["reason"], "a hung verify run is a failure"
    done = lambda code: (lambda *a, **k: subprocess.CompletedProcess(a[0], code, '{"ok": true}\n', "boom"))
    assert node_verify([], run=done(0)) == {"ok": True}, "a clean ok run passes"
    assert node_verify([], run=done(1))["ok"] is False, "an ok line with a failing exit code is a failure"
    selftest_webp(refused)
    print("selftest: ok")
    return 0


def selftest_webp(refused) -> None:
    """publish-webp, the coverage gate and verify-webp, with a fake bucket, a fake encoder and a fake CDN."""
    import contextlib
    import io
    import tempfile

    base = "https://cdn.example.org"
    assert webp_generation_of(f"{base}/art/webp1/{{art}}.webp", base) == 1
    assert webp_generation_of(f"{base}/art/webp12/{{art}}.webp", base) == 12
    for tpl in (f"{base}/art/{{art}}", f"{base}/art/webp0/{{art}}.webp", f"{base}/art/webp1/{{art}}",
                f"https://other.example.org/art/webp1/{{art}}.webp", None):
        assert webp_generation_of(tpl, base) is None, tpl
    assert refused(lambda: check_art_path("webp1/OP01-001.png", "OP01-001")), "webp<N>/ is reserved for the copies"
    check_art_path("webpx/OP01-001.png", "OP01-001")
    cfg = json.loads(Path(__file__).with_name("config.example.json").read_text())
    for tpl, ok in ((f"{base}/art/webp1/{{art}}.webp", True), (f"{base}/art/{{art}}", True),
                    (f"{base}/art/webp1/{{art}}", False), (f"{base}/art/webp0/{{art}}.webp", False)):
        errs = validate_config(cfg | {"primary": {"id": "cdn", "template": tpl}}, base)
        assert (not errs) == ok, (tpl, errs)

    def fake_webp(path: Path, quality: int) -> bytes:
        body = path.read_bytes() + b"q" + str(quality).encode()
        return b"RIFF" + len(body).to_bytes(4, "little") + b"WEBP" + body

    class Bucket:
        def __init__(self):
            self.objects: dict[str, dict] = {}
            self.fail_on: Optional[str] = None

        def _404(self):
            e = Exception("404")
            e.response = {"Error": {"Code": "404"}}
            return e

        def head_object(self, Bucket, Key):
            o = self.objects.get(Key)
            if o is None:
                raise self._404()
            return {"ContentLength": len(o["Body"]), "Metadata": dict(o["Metadata"]), "ContentType": o["ContentType"],
                    "CacheControl": o["CacheControl"]}

        def get_object(self, Bucket, Key):
            if Key not in self.objects:
                raise self._404()
            return {"Body": io.BytesIO(self.objects[Key]["Body"])}

        def put_object(self, Bucket, Key, Body, ContentType, CacheControl, Metadata=None):
            if self.fail_on and Key.endswith(self.fail_on):
                raise OSError("connection reset")
            self.objects[Key] = {"Body": Body, "ContentType": ContentType, "CacheControl": CacheControl, "Metadata": Metadata or {}}

        def copy_object(self, Bucket, Key, CopySource, MetadataDirective, ContentType, CacheControl, Metadata):
            assert CopySource == {"Bucket": Bucket, "Key": Key} and MetadataDirective == "REPLACE"
            self.objects[Key].update(ContentType=ContentType, CacheControl=CacheControl, Metadata=Metadata)

    quiet = contextlib.redirect_stdout(io.StringIO())
    with tempfile.TemporaryDirectory() as tmp, quiet:
        root = Path(tmp)
        (root / "jp").mkdir()
        sources = {"OP01-001.jpg": b"\x89PNG\r\n\x1a\n" + b"a" * 50, "OP01-002.jpg": b"\xff\xd8\xff" + b"b" * 50,
                   "jp/P-001_p1.png": b"\x89PNG\r\n\x1a\n" + b"c" * 50}
        for name, data in sources.items():
            (root / name).write_bytes(data)
        files = scan_images({k: ["x"] for k in sources}, root)
        b = Bucket()
        log: list[str] = []
        pub = lambda **kw: publish_webp(b, "op-art", 1, files, encode=fake_webp, log=log.append, workers=2, **kw)

        assert pub(dry_run=True) == 0 and not b.objects, "a dry run writes nothing"
        assert pub() == 0
        idx = json.loads(b.objects["art/webp1/index.json"]["Body"])
        assert idx["quality"] == WEBP_QUALITY and idx["method"] == WEBP_METHOD and len(idx["files"]) == 3
        o = b.objects["art/webp1/jp/P-001_p1.png.webp"]
        assert o["ContentType"] == "image/webp" and o["CacheControl"] == GEO_CACHE
        assert o["Metadata"]["source-sha256"] == idx["files"]["jp/P-001_p1.png"]["source"] == hashlib.sha256(sources["jp/P-001_p1.png"]).hexdigest()
        assert o["Metadata"]["sha256"] == hashlib.sha256(o["Body"]).hexdigest() == idx["files"]["jp/P-001_p1.png"]["sha256"]
        assert b.objects["art/webp1/index.json"]["CacheControl"] == INDEX_CACHE
        before = {k: v["Body"] for k, v in b.objects.items() if k.endswith(".webp")}
        assert pub() == 0 and {k: v["Body"] for k, v in b.objects.items() if k.endswith(".webp")} == before, "a re-run uploads nothing"

        assert refused(lambda: publish_webp(b, "op-art", 1, files, quality=90, encode=fake_webp, log=log.append)), "one quality per generation"
        (root / "OP01-001.jpg").write_bytes(sources["OP01-001.jpg"] + b"better scan")
        changed = scan_images({k: ["x"] for k in sources}, root)
        assert refused(lambda: publish_webp(b, "op-art", 1, changed, encode=fake_webp, log=log.append)), "a changed original needs a new generation"
        assert publish_webp(b, "op-art", 2, changed, encode=fake_webp, log=log.append) == 0, "a new generation takes it"
        assert b.objects["art/webp1/OP01-001.jpg.webp"]["Body"] == before["art/webp1/OP01-001.jpg.webp"], "generation 1 never changes"
        (root / "OP01-001.jpg").write_bytes(sources["OP01-001.jpg"])

        # A copy uploaded by a run that died before its index: adopted when made from the same original,
        # refused when made from another one; wrong metadata needs --fix-metadata.
        b2 = Bucket()
        b2.objects = {k: dict(v, Metadata=dict(v["Metadata"])) for k, v in b.objects.items() if k.startswith("art/webp1/") and k.endswith(".webp")}
        assert publish_webp(b2, "op-art", 1, files, encode=lambda p, q: (_ for _ in ()).throw(AssertionError("no encode")), log=log.append) == 0
        assert len(json.loads(b2.objects["art/webp1/index.json"]["Body"])["files"]) == 3
        b3 = Bucket()
        b3.objects = {k: dict(v, Metadata=dict(v["Metadata"])) for k, v in b2.objects.items() if k.endswith(".webp")}
        b3.objects["art/webp1/OP01-002.jpg.webp"]["Metadata"]["source-sha256"] = "f" * 64
        assert refused(lambda: publish_webp(b3, "op-art", 1, files, encode=fake_webp, log=log.append)), "made from another original"
        b3.objects["art/webp1/OP01-002.jpg.webp"]["Metadata"]["source-sha256"] = hashlib.sha256(sources["OP01-002.jpg"]).hexdigest()
        b3.objects["art/webp1/OP01-002.jpg.webp"]["CacheControl"] = ART_CACHE
        assert refused(lambda: publish_webp(b3, "op-art", 1, files, encode=fake_webp, log=log.append)), "wrong metadata"
        assert publish_webp(b3, "op-art", 1, files, encode=fake_webp, log=log.append, fix_metadata=True) == 0
        assert b3.objects["art/webp1/OP01-002.jpg.webp"]["CacheControl"] == GEO_CACHE

        # A failed upload stays out of the index; a re-run retries it.
        b4 = Bucket()
        b4.fail_on = "OP01-002.jpg.webp"
        assert publish_webp(b4, "op-art", 1, files, encode=fake_webp, log=log.append) == 1
        assert sorted(json.loads(b4.objects["art/webp1/index.json"]["Body"])["files"]) == ["OP01-001.jpg", "jp/P-001_p1.png"]
        b4.fail_on = None
        assert publish_webp(b4, "op-art", 1, files, encode=fake_webp, log=log.append) == 0
        assert len(json.loads(b4.objects["art/webp1/index.json"]["Body"])["files"]) == 3
        assert publish_webp(Bucket(), "op-art", 1, files, encode=lambda p, q: b"not webp", log=log.append) == 3, "the encoder's output is checked"

        # The coverage gate and verify-webp, over a fake CDN serving bucket b.
        art_index = {"schemaVersion": 1, "files": {f.path: {"sha256": f.sha256, "bytes": f.bytes, "contentType": f.content_type} for f in files}}

        def cdn(url, origin=None, cache=GEO_CACHE, cors="*", drop=None):
            path = urllib.parse.unquote(url.split("?")[0][len(base) + 1:])
            if path == INDEX_KEY:
                return 200, {}, json.dumps(art_index).encode()
            o = b.objects.get(path)
            if o is None or path == drop:
                return 404, {}, b""
            return 200, {"content-type": o["ContentType"], "cache-control": cache if path.endswith(".webp") else o["CacheControl"],
                         "access-control-allow-origin": cors}, o["Body"]

        webp_cfg = cfg | {"primary": {"id": "cdn", "template": webp_template(base, 1)}}
        assert webp_gate(webp_cfg, base, get=cdn) is None
        assert webp_gate(cfg, base, get=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no request"))) is None
        art_index["files"]["OP01-003.jpg"] = {"sha256": "e" * 64, "bytes": 1, "contentType": "image/png"}
        assert "lacks a current copy of 1" in (webp_gate(webp_cfg, base, get=cdn) or "")
        assert webp_gate(webp_cfg | {"namesOnly": True}, base, get=cdn) is None, "the kill switch is never held back"
        del art_index["files"]["OP01-003.jpg"]
        assert webp_gate(webp_cfg, base, get=lambda u, origin=None: cdn(u, drop="art/webp1/index.json")) is not None
        assert verify_webp(base, 1, 3, get=cdn) == 0
        assert verify_webp(base, 1, 3, get=lambda u, origin=None: cdn(u, cache=ART_CACHE)) == 3
        assert verify_webp(base, 1, 3, get=lambda u, origin=None: cdn(u, cors="")) == 3

    # The real encoder, when Pillow is installed (publish-webp needs it; the rest of the tool does not).
    try:
        from PIL import Image
    except ImportError:
        print("selftest: Pillow is not installed; the real WebP encoder was not exercised")
        return
    with tempfile.TemporaryDirectory() as tmp:
        opaque, clear = Path(tmp) / "a.png", Path(tmp) / "b.png"
        Image.new("RGBA", (60, 84), (200, 30, 30, 255)).save(opaque)
        im = Image.new("RGBA", (60, 84), (200, 30, 30, 255))
        im.putpixel((0, 0), (0, 0, 0, 0))
        im.save(clear)
        for path, mode in ((opaque, "RGB"), (clear, "RGBA")):
            data = encode_webp(path, WEBP_QUALITY)
            assert sniff_type(data) == "image/webp"
            with Image.open(io.BytesIO(data)) as out:
                assert out.size == (60, 84) and out.mode == mode, (path.name, out.mode)


def selftest_releases(refused) -> None:
    """publish-release and verify-release-live, with a fake bucket, a fake Node check and a fake CDN."""
    import tempfile
    from types import SimpleNamespace

    rid = "0123456789abcdef"
    ok_ptr = {"id": rid, "path": f"vision/releases/{rid}/release.json", "sha256": "a" * 64, "minimumExtensionVersion": "0.3.0"}
    assert release_pointer_problems(None) == [] and release_pointer_problems(ok_ptr) == []
    geo_ptr = {"path": f"vision/releases/{rid}/geometric.json", "sha256": "b" * 64, "manifestSha256": "c" * 64}
    assert release_pointer_problems({**ok_ptr, "geometric": geo_ptr}) == []
    for bad_geo in ({**geo_ptr, "path": "vision/releases/ffffffffffffffff/geometric.json"}, {**geo_ptr, "sha256": "B" * 64},
                    {k: v for k, v in geo_ptr.items() if k != "manifestSha256"}, "x"):
        assert release_pointer_problems({**ok_ptr, "geometric": bad_geo}), bad_geo
    for bad in ({**ok_ptr, "path": f"vision/releases/{rid}/../x/release.json"}, {**ok_ptr, "id": "ABC"},
                {**ok_ptr, "sha256": "x"}, {k: v for k, v in ok_ptr.items() if k != "minimumExtensionVersion"},
                {**ok_ptr, "maximumExtensionVersion": "1"}, {**ok_ptr, "geometric": {}}, [ok_ptr]):
        assert release_pointer_problems(bad), bad
    cfg = json.loads(Path(__file__).with_name("config.example.json").read_text())
    assert not validate_config({**cfg, "release": ok_ptr}, None)
    assert validate_config({**cfg, "release": {**ok_ptr, "path": "x"}}, None)

    runtimes = {"$comment": "x", "0.3.0": {"ortWeb": "1.29.0"}, "0.4.0": {"ortWeb": "1.30.1"}}
    doc = {"runtime": {"ortWeb": "1.29.0"}}
    assert runtime_problems(doc, "0.3.0", "0.4.0", runtimes) == []
    assert runtime_problems(doc, "0.3.0", None, runtimes), "0.4.0 runs another ORT minor"
    assert runtime_problems(doc, "9.0.0", None, runtimes), "nothing reached"

    with tempfile.TemporaryDirectory() as tmp:
        folder, legal = Path(tmp) / rid, Path(tmp) / "legal"
        folder.mkdir()
        legal.mkdir()
        refs = {}
        for key, name in (("detector", "detector.onnx"), ("recognizer", "recognizer.onnx"), ("bank", "bank.json"),
                          ("groups", "identity-groups.json"), ("catalog", "catalog.json")):
            data = f"{name}-bytes".encode()
            (folder / name).write_bytes(data)
            refs[key] = {"path": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        d = {"id": rid, "detector": refs["detector"], "recognizer": refs["recognizer"], "bank": refs["bank"],
             "identity": {"groups": refs["groups"]}, "catalog": refs["catalog"], "runtime": {"ortWeb": "1.29.0"}}
        (folder / "release.json").write_text(json.dumps(d))
        (legal / "LICENSE").write_text("license")
        (legal / "NOTICE").write_text(f"Kenbunshoku models (release {rid})\nmore")
        (legal / "PROVENANCE.md").write_text("provenance")
        lr = load_local_release(folder, legal)
        assert [f.key.rsplit("/", 1)[1] for f in lr.pinned] == ["detector.onnx", "recognizer.onnx", "bank.json", "identity-groups.json", "catalog.json"]
        assert lr.pinned[0].content_type == "application/octet-stream" and lr.pinned[2].content_type == "application/json"
        other = Path(tmp) / "elsewhere"
        other.mkdir()
        for f in folder.iterdir():
            (other / f.name).write_bytes(f.read_bytes())
        assert refused(lambda: load_local_release(other, legal)), "folder not named after its id"
        (legal / "NOTICE").write_text("Kenbunshoku models (release ffffffffffffffff)")
        assert refused(lambda: load_local_release(folder, legal)), "NOTICE names another release"
        (legal / "NOTICE").write_text(f"Kenbunshoku models (release {rid})")
        (folder / "bank.json").write_bytes(b"changed")
        assert refused(lambda: load_local_release(folder, legal)), "a pinned file changed"
        (folder / "bank.json").write_text("bank.json-bytes")
        bad_doc = json.loads((folder / "release.json").read_text())
        bad_doc["catalog"] = {**refs["catalog"], "path": "sub/catalog.json"}
        (folder / "release.json").write_text(json.dumps(bad_doc))
        assert refused(lambda: load_local_release(folder, legal)), "a pinned path is not a flat name"
        (folder / "release.json").write_text(json.dumps({**d, "padding": "x" * MAX_RELEASE_DOC_BYTES}))
        assert refused(lambda: load_local_release(folder, legal)), "a document the extension would not read whole"
        (folder / "release.json").write_text(json.dumps(d))
        lr = load_local_release(folder, legal)

        class NoKey(Exception):
            response = {"Error": {"Code": "404"}}

        class FakeS3:
            """objects: key -> (bytes, metadata[, content type, cache control])."""
            def __init__(self, objects=None, fail=()):
                self.objects = {k: (v + (None, None))[:4] if len(v) == 2 else v for k, v in (objects or {}).items()}
                self.puts, self.fail = [], set(fail)

            def head_object(self, *, Bucket, Key):
                if Key not in self.objects:
                    raise NoKey()
                data, meta, ctype, cache = self.objects[Key]
                return {"ContentLength": len(data), "Metadata": meta, "ContentType": ctype, "CacheControl": cache}

            def get_object(self, *, Bucket, Key):
                if Key not in self.objects:
                    raise NoKey()
                return {"Body": SimpleNamespace(read=lambda: self.objects[Key][0])}

            def list_objects_v2(self, *, Bucket, Prefix, ContinuationToken=None):
                return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)], "IsTruncated": False}

            def put_object(self, *, Bucket, Key, Body, ContentType, CacheControl, Metadata=None):
                if Key in self.fail:
                    raise RuntimeError("boom")
                self.objects[Key] = (Body, Metadata or {}, ContentType, CacheControl)
                self.puts.append((Key, ContentType, CacheControl))

        files = lr.pinned + lr.legal + [lr.doc_file]
        todo, there = remote_state(FakeS3(), "b", files, False)
        assert len(todo) == 9 and not there
        f0 = lr.pinned[0]
        good = (f0.data, {"sha256": f0.sha256}, f0.content_type, RELEASE_CACHE)
        todo, there = remote_state(FakeS3({f0.key: good}), "b", files, False)
        assert len(todo) == 8 and there == [f0], "same bytes, metadata and headers: skipped"
        assert refused(lambda: remote_state(FakeS3({f0.key: (b"other", {"sha256": "x"}, f0.content_type, RELEASE_CACHE)}), "b", files, True)), "other bytes refuse the run"
        assert refused(lambda: remote_state(FakeS3({f0.key: (f0.data, {}, f0.content_type, RELEASE_CACHE)}), "b", files, False)), "missing metadata"
        assert refused(lambda: remote_state(FakeS3({f0.key: (f0.data, {"sha256": f0.sha256}, "text/plain", RELEASE_CACHE)}), "b", files, False)), "wrong type"
        assert refused(lambda: remote_state(FakeS3({f0.key: (f0.data, {"sha256": f0.sha256}, f0.content_type, "no-cache")}), "b", files, False)), "wrong cache"
        todo, _ = remote_state(FakeS3({f0.key: (f0.data, {}, f0.content_type, RELEASE_CACHE)}), "b", files, True)
        assert f0 in todo, "--fix-metadata re-uploads it"

        s3 = FakeS3()
        assert upload_release(s3, "b", lr, files, log=lambda _: None) == 0
        assert s3.puts[-1][0] == lr.doc_file.key, "release.json last within the folder"
        assert all(p[2] == RELEASE_CACHE for p in s3.puts)
        s3 = FakeS3(fail={lr.pinned[2].key})
        assert upload_release(s3, "b", lr, files, log=lambda _: None) == 1
        assert lr.doc_file.key not in s3.objects, "nothing after a failure, release.json above all"

        node_ok = lambda args: {"ok": True, "id": rid, "bankEntries": 1, "bankCards": 1, "catalogCards": 1, "sessions": "skipped"}
        cfg_file = Path(tmp) / "config.json"
        cfg_file.write_text(json.dumps(cfg))
        tgt = Target("a" * 32, "b" * 32, "c" * 64, "card-art", "https://cdn.example.org")
        same_models = {"0.3.0": {"ortWeb": "1.29.0", "bundledRelease": {"id": "f" * 16, "detectorSha256": refs["detector"]["sha256"], "recognizerSha256": refs["recognizer"]["sha256"]}}}
        new_models = {"0.3.0": {"ortWeb": "1.29.0", "bundledRelease": {"id": "f" * 16, "detectorSha256": "1" * 64, "recognizerSha256": refs["recognizer"]["sha256"]}}}
        no_pointer = lambda url, **k: (200, {}, json.dumps(cfg).encode()) if url.split("?")[0].endswith(CONFIG_KEY) else (404, {}, b"")
        args = SimpleNamespace(release=str(folder), legal=str(legal), min_version="0.3.0", max_version=None, sessions=False,
                               fix_metadata=False, dry_run=True, geometric=None, geo_manifest_sha256=None, config=str(cfg_file), set_pointer=False)
        pr = lambda a, s3, **k: publish_release(a, tgt, s3=s3, node=k.pop("node", node_ok), log=lambda _: None, get=no_pointer,
                                                runtimes=k.pop("runtimes", same_models), **k)
        assert refused(lambda: pr(args, FakeS3())), "dry run: a config without the pointer is refused before anything"
        s3 = FakeS3()
        assert pr(SimpleNamespace(**{**vars(args), "set_pointer": True}), s3) == 0 and not s3.puts, "dry run writes nothing"
        assert cfg_file.read_text() == json.dumps(cfg), "a dry run leaves the config file as it was"
        live_off = lambda url, **k: (200, {}, json.dumps({**cfg, "namesOnly": True}).encode()) if url.split("?")[0].endswith(CONFIG_KEY) else (404, {}, b"")
        sp = SimpleNamespace(**{**vars(args), "set_pointer": True})
        assert refused(lambda: publish_release(sp, tgt, s3=FakeS3(), node=node_ok, log=lambda _: None, get=live_off, runtimes=same_models)), \
            "publish-release refuses a config that is behind the live one"
        assert publish_release(SimpleNamespace(**{**vars(sp), "replace_live": True}), tgt, s3=FakeS3(), node=node_ok, log=lambda _: None,
                               get=live_off, runtimes=same_models) == 0, "--replace-live lets it through"
        live_geo_off = lambda url, **k: (200, {}, json.dumps({**cfg, "geometric": False}).encode()) if url.split("?")[0].endswith(CONFIG_KEY) else (404, {}, b"")
        s3 = FakeS3()
        assert refused(lambda: publish_release(SimpleNamespace(**{**vars(sp), "dry_run": False}), tgt, s3=s3, node=node_ok, log=lambda _: None,
                                               get=live_geo_off, runtimes=same_models, verify_live=lambda *a, **k: 1)), \
            "publish-release keeps a live geometric: false"
        assert not s3.puts and cfg_file.read_text() == json.dumps(cfg), "refused before anything is written"
        assert publish_release(SimpleNamespace(**{**vars(sp), "replace_live": True}), tgt, s3=FakeS3(), node=node_ok, log=lambda _: None,
                               get=live_geo_off, runtimes=same_models) == 0, "--replace-live lets geometric back on"
        cfg_file.write_text(json.dumps({**cfg, "geometric": False}))
        assert publish_release(sp, tgt, s3=FakeS3(), node=node_ok, log=lambda _: None, get=live_geo_off,
                               runtimes=same_models) == 0, "a copy that keeps geometric: false goes through, and keeps it"
        cfg_file.write_text(json.dumps(cfg))
        assert refused(lambda: pr(SimpleNamespace(**{**vars(args), "min_version": None}), FakeS3()))
        assert refused(lambda: pr(args, FakeS3(), node=lambda a: {"ok": False, "reason": "x"})), "the runtime's check refuses"
        assert refused(lambda: pr(SimpleNamespace(**{**vars(args), "set_pointer": True}), FakeS3(), runtimes=new_models)), "a new model needs --sessions"
        assert pr(SimpleNamespace(**{**vars(args), "set_pointer": True, "sessions": True}), FakeS3(), runtimes=new_models) == 0
        args.dry_run = False
        s3 = FakeS3()
        assert pr(SimpleNamespace(**{**vars(args), "set_pointer": True}), s3, verify_live=lambda *a, **k: 1) == 1, "not live: stop"
        assert CONFIG_KEY not in s3.objects and cfg_file.read_text() == json.dumps(cfg), "nothing written to the config"
        args.set_pointer = True
        s3 = FakeS3()
        global verify
        real_verify, verify = verify, (lambda base, samples, get=None: 0)
        try:
            assert pr(args, s3, verify_live=lambda *a, **k: 0) == 0
        finally:
            verify = real_verify
        keys = [p[0] for p in s3.puts]
        assert keys[-1] == CONFIG_KEY and keys.index(lr.doc_file.key) < keys.index(CONFIG_KEY), "release, then config last"
        written = json.loads(cfg_file.read_text())
        assert written["release"] == pointer_block(lr, "0.3.0", None) and "maximumExtensionVersion" not in written["release"]
        assert "geometric" not in written["release"], "no --geometric: no geometric pointer"

        # the release index: read before anything is uploaded; only "no such key" starts a fresh one
        class BrokenIndex(FakeS3):
            def __init__(self, error=None, body=None):
                super().__init__({RELEASES_INDEX_KEY: (body, {})} if body is not None else None)
                self.error = error

            def get_object(self, *, Bucket, Key):
                if Key == RELEASES_INDEX_KEY and self.error is not None:
                    raise self.error
                return super().get_object(Bucket=Bucket, Key=Key)

        class Throttled(Exception):
            response = {"Error": {"Code": "SlowDown"}}

        class NoSuchKey(Exception):
            response = {"Error": {"Code": "NoSuchKey"}}

        stop = dict(verify_live=lambda *a, **k: 1)  # stop after the index, before config.json
        cfg_file.write_text(json.dumps(cfg))
        for broken in (BrokenIndex(Throttled("Please reduce your request rate.")), BrokenIndex(OSError("connection reset")),
                       BrokenIndex(body=b"{not json"), BrokenIndex(body=b"[]"), BrokenIndex(body=b'{"releases": []}')):
            for dry in (True, False):
                before = dict(broken.objects)
                assert refused(lambda: pr(SimpleNamespace(**{**vars(args), "dry_run": dry}), broken, **stop)), (broken.error, dry)
                assert not broken.puts and broken.objects == before, "an index that cannot be read: nothing written"
        assert cfg_file.read_text() == json.dumps(cfg), "nor the config file"
        for fresh in (FakeS3(), BrokenIndex(NoSuchKey("The specified key does not exist."))):
            assert pr(args, fresh, **stop) == 1
            assert list(json.loads(fresh.objects[RELEASES_INDEX_KEY][0])["releases"]) == [rid], "no index yet: a new one"
        old = {"schemaVersion": 1, "releases": {"f" * 16: {"publishedAt": "2026-01-01T00:00:00Z", "bytes": {}}}}
        s3 = FakeS3({RELEASES_INDEX_KEY: (json.dumps(old).encode(), {})})
        assert pr(args, s3, **stop) == 1
        releases = json.loads(s3.objects[RELEASES_INDEX_KEY][0])["releases"]
        assert set(releases) == {"f" * 16, rid} and releases["f" * 16] == old["releases"]["f" * 16], "earlier releases are kept"
        s3.puts.clear()
        assert pr(args, s3, **stop) == 1 and not s3.puts, "nothing to upload and already listed: the index is left as it is"
        del releases[rid]
        s3.objects[RELEASES_INDEX_KEY] = (json.dumps({"schemaVersion": 1, "releases": releases}).encode(), {}, None, None)
        assert pr(args, s3, **stop) == 1 and [p[0] for p in s3.puts] == [RELEASES_INDEX_KEY], "a run after a crash adds the missing entry"
        assert set(json.loads(s3.objects[RELEASES_INDEX_KEY][0])["releases"]) == {"f" * 16, rid}

        # --set-pointer rewrites the --config file only once config.json is uploaded
        s3 = FakeS3(fail={CONFIG_KEY})
        try:
            pr(args, s3, verify_live=lambda *a, **k: 0)
            raise AssertionError("a failed config.json upload must not succeed")
        except RuntimeError:
            pass
        assert CONFIG_KEY not in s3.objects and cfg_file.read_text() == json.dumps(cfg), "the copy is not ahead of the live file"
        if os.geteuid() != 0:  # root can write a read-only file
            cfg_file.chmod(0o444)
            s3, verified = FakeS3(), []
            real_verify, verify = verify, (lambda base, samples, get=None: verified.append(base) or 0)
            try:
                assert pr(args, s3, verify_live=lambda *a, **k: 0) == 1, "a copy that cannot be written fails the run"
            finally:
                verify = real_verify
                cfg_file.chmod(0o644)
            assert CONFIG_KEY in s3.objects and verified, "but config.json went out and was still verified"

        # --geometric: the stage's settings file, its index already on the CDN, bound to this bank
        bank_bytes = json.dumps({"entries": [{"cardId": "OP01-001"}, {"cardId": "OP01-002"}]}).encode()
        (folder / "bank.json").write_bytes(bank_bytes)
        d2 = {**d, "bank": {"path": "bank.json", "sha256": hashlib.sha256(bank_bytes).hexdigest(), "bytes": len(bank_bytes)}}
        (folder / "release.json").write_text(json.dumps(d2))
        mkey = "vision/geo/cd676903704f456d/manifest.json"
        manifest = {"kind": "geometric-index-packed", "bank": {"sha256": d2["bank"]["sha256"]}, "cards": [{"cardId": "OP01-001"}, {"cardId": "OP01-002"}]}
        mbytes = json.dumps(manifest).encode()
        msha = hashlib.sha256(mbytes).hexdigest()
        gfile = Path(tmp) / "geometric.json"
        gfile.write_text(json.dumps({"seed": 0, "index": {"path": f"https://cdn.example.org/{mkey}", "sha256": "e" * 64}}))
        gargs = SimpleNamespace(**{**vars(args), "geometric": str(gfile), "geo_manifest_sha256": msha, "config": str(cfg_file)})
        with_index = lambda m=mbytes: FakeS3({mkey: (m, {"sha256": hashlib.sha256(m).hexdigest()})})
        assert refused(lambda: pr(gargs, FakeS3(), verify_live=lambda *a, **k: 0)), "the index is not on the CDN yet"
        assert refused(lambda: pr(SimpleNamespace(**{**vars(gargs), "geo_manifest_sha256": "f" * 64}), with_index(), verify_live=lambda *a, **k: 0)), "another manifest"
        assert refused(lambda: pr(SimpleNamespace(**{**vars(gargs), "geo_manifest_sha256": None}), with_index(), verify_live=lambda *a, **k: 0)), "no manifest pin"
        unbound = json.dumps({**manifest, "bank": {"sha256": "0" * 64}}).encode()
        assert refused(lambda: pr(SimpleNamespace(**{**vars(gargs), "geo_manifest_sha256": hashlib.sha256(unbound).hexdigest()}), with_index(unbound), verify_live=lambda *a, **k: 0)), "bound to another bank"
        short = json.dumps({**manifest, "cards": [{"cardId": "OP01-001"}]}).encode()
        assert refused(lambda: pr(SimpleNamespace(**{**vars(gargs), "geo_manifest_sha256": hashlib.sha256(short).hexdigest()}), with_index(short), verify_live=lambda *a, **k: 0)), "a bank card without a row"
        mixed = with_index()
        mixed.objects["vision/geo/cd676903704f456d/manifest-0123456789abcdef.json"] = (b"{}", {})
        assert refused(lambda: pr(gargs, mixed, verify_live=lambda *a, **k: 0)) and not mixed.puts, "a flat index whose folder also holds a series"
        for bad_path in ("https://cdn.example.org/vision/geo/cd676903704f456d/manifest-x.json", "https://optcgapi.com/vision/geo/cd676903704f456d/manifest.json",
                         "https://cdn.example.org/vision/releases/cd676903704f456d/manifest.json", "https://cdn.example.org/vision/geo/cd676903704f456d/manifest.json?v=1"):
            assert refused(lambda: geo_index_key({"index": {"path": bad_path}}, "https://cdn.example.org")), bad_path
        assert geo_index_key({"index": {"path": "https://cdn.example.org/vision/geo/0123456789abcdef/manifest-89abcdef01234567.json"}}, "https://cdn.example.org") == "vision/geo/0123456789abcdef/manifest-89abcdef01234567.json", "a series manifest"
        s3 = with_index()
        seen_geo: list = []
        real_verify, verify = verify, (lambda base, samples, get=None: 0)
        try:
            assert pr(gargs, s3, verify_live=lambda *a, **k: (seen_geo.append(k.get("geometric")), 0)[1]) == 0
        finally:
            verify = real_verify
        keys = [p[0] for p in s3.puts]
        gkey = f"{RELEASES_PREFIX}{rid}/geometric.json"
        assert keys.index(gkey) < keys.index(f"{RELEASES_PREFIX}{rid}/release.json") < keys.index(CONFIG_KEY), "geometric.json, then release.json, then config"
        written = json.loads(cfg_file.read_text())
        assert written["release"]["geometric"] == {"path": gkey, "sha256": hashlib.sha256(gfile.read_bytes()).hexdigest(), "manifestSha256": msha}
        assert seen_geo == [written["release"]["geometric"]], "verified live with its geometric pointer"
        (folder / "release.json").write_text(json.dumps(d))
        (folder / "bank.json").write_text("bank.json-bytes")

        # verify-release-live against a fake CDN
        served = {f"{RELEASES_PREFIX}{rid}/{f.key.rsplit('/', 1)[1]}": f for f in files}
        def fake_get(url, origin=None, method="GET", headers=None, cors=True, sha_ok=True, pointer=True, legal_ok=True):
            path = url.split("cdn.example.org/", 1)[1].split("?")[0]
            if path == CONFIG_KEY:
                return 200, {"content-type": "application/json"}, json.dumps({**cfg, **({"release": pointer_block(lr, "0.3.0", None)} if pointer else {})}).encode()
            f = served.get(path)
            if not f:
                return 404, {}, b""
            h = {"content-type": f.content_type, "cache-control": RELEASE_CACHE}
            if cors and origin:
                h["access-control-allow-origin"] = origin
            if headers and f.content_type == "application/json":
                h["content-encoding"] = "zstd"
            data = f.data if sha_ok or not path.endswith("bank.json") else b"x"
            return 200, h, (b"changed" if not legal_ok and path.endswith("NOTICE") else data)
        legal_shas = {f.key.rsplit("/", 1)[1]: f.sha256 for f in lr.legal}
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            assert verify_release_live("https://cdn.example.org", get=fake_get, node=node_ok, extension_ids=["e" * 32]) == 0
            assert verify_release_live("https://cdn.example.org", candidate=rid, get=fake_get, node=node_ok, extension_ids=["e" * 32], expect_files=legal_shas) == 0
            assert verify_release_live("https://cdn.example.org", candidate=rid, get=lambda *a, **k: fake_get(*a, **k, legal_ok=False), node=node_ok, extension_ids=["e" * 32], expect_files=legal_shas) > 0, "a legal file changed"
            assert verify_release_live("https://cdn.example.org", get=fake_get, node=node_ok, extension_ids=[]) > 0, "no extension ids"
            assert verify_release_live("https://cdn.example.org", get=lambda *a, **k: fake_get(*a, **k, cors=False), node=node_ok, extension_ids=["e" * 32]) > 0
            assert verify_release_live("https://cdn.example.org", get=lambda *a, **k: fake_get(*a, **k, sha_ok=False), node=node_ok, extension_ids=["e" * 32]) > 0
            assert verify_release_live("https://cdn.example.org", get=fake_get, node=lambda a: {"ok": False, "reason": "x"}, extension_ids=["e" * 32]) > 0
            assert verify_release_live("https://cdn.example.org", expect_id="ffffffffffffffff", get=fake_get, node=node_ok, extension_ids=["e" * 32]) > 0
            assert verify_release_live("https://cdn.example.org", expect_id=rid, get=lambda *a, **k: fake_get(*a, **k, pointer=False), node=node_ok, extension_ids=["e" * 32]) > 0, "expected a pointer, none live"
            assert verify_release_live("https://cdn.example.org", get=lambda *a, **k: fake_get(*a, **k, pointer=False), node=node_ok, extension_ids=["e" * 32]) == 0, "no pointer, none expected"

            # verify-release-live with a geometric pointer
            gbank = json.dumps({"entries": [{"cardId": "OP01-001"}]}).encode()
            gman = json.dumps({"kind": "geometric-index-packed", "bank": {"sha256": hashlib.sha256(gbank).hexdigest()}, "cards": [{"cardId": "OP01-001"}]}).encode()
            gset = json.dumps({"index": {"path": "https://cdn.example.org/vision/geo/cd676903704f456d/manifest.json"}}).encode()
            gdoc = {**d, "bank": {"path": "bank.json", "sha256": hashlib.sha256(gbank).hexdigest(), "bytes": len(gbank)}}
            gdoc_bytes = json.dumps(gdoc).encode()
            gptr = {"path": f"{RELEASES_PREFIX}{rid}/geometric.json", "sha256": hashlib.sha256(gset).hexdigest(), "manifestSha256": hashlib.sha256(gman).hexdigest()}
            def geo_get(url, origin=None, method="GET", headers=None, man=gman):
                path = url.split("cdn.example.org/", 1)[1].split("?")[0]
                h = {"content-type": "application/json", "cache-control": RELEASE_CACHE, **({"access-control-allow-origin": origin} if origin else {})}
                body = {f"{RELEASES_PREFIX}{rid}/release.json": gdoc_bytes, f"{RELEASES_PREFIX}{rid}/bank.json": gbank,
                        f"{RELEASES_PREFIX}{rid}/geometric.json": gset, "vision/geo/cd676903704f456d/manifest.json": man}.get(path)
                if body is not None:
                    return 200, h, body
                return fake_get(url, origin=origin, method=method, headers=headers)
            vl = lambda **k: verify_release_live("https://cdn.example.org", candidate=rid, expect_sha=hashlib.sha256(gdoc_bytes).hexdigest(), node=node_ok, extension_ids=["e" * 32], **k)
            assert vl(get=geo_get, geometric=gptr) == 0, "geometric pointer verifies"
            assert vl(get=geo_get, geometric={**gptr, "manifestSha256": "0" * 64}) > 0, "another manifest"
            wrong_bank = json.dumps({"kind": "geometric-index-packed", "bank": {"sha256": "0" * 64}, "cards": [{"cardId": "OP01-001"}]}).encode()
            assert vl(get=lambda *a, **k: geo_get(*a, **k, man=wrong_bank), geometric={**gptr, "manifestSha256": hashlib.sha256(wrong_bank).hexdigest()}) > 0, "unbound index"
            assert vl(get=geo_get, geometric={**gptr, "sha256": "0" * 64}) > 0, "geometric.json changed"
            short_man = json.dumps({"kind": "geometric-index-packed", "bank": {"sha256": hashlib.sha256(gbank).hexdigest()}, "cards": []}).encode()
            assert vl(get=lambda *a, **k: geo_get(*a, **k, man=short_man), geometric={**gptr, "manifestSha256": hashlib.sha256(short_man).hexdigest()}) > 0, "a bank card without a row"
            seen_gate: list = []
            pointer_gate("https://cdn.example.org", {**pointer_block(lr, "0.3.0", None), "geometric": gptr}, get=lambda *a, **k: fake_get(*a, **k, pointer=False),
                         runtimes=same_models, verify_live=lambda *a, **k: (seen_gate.append(k.get("geometric")), 0)[1])
            assert seen_gate == [gptr], "the publish --config gate verifies the pointer's geometric part too"

            # the publish --config gate
            ptr = pointer_block(lr, "0.3.0", None)
            assert pointer_gate("https://cdn.example.org", ptr, get=fake_get, runtimes=same_models, verify_live=lambda *a, **k: 1) is None, "the live pointer again: not re-checked"
            seen: list[str] = []
            pointer_gate("https://cdn.example.org", ptr, get=lambda url, **k: (seen.append(url), fake_get(url, **k, pointer=False))[1],
                         runtimes=same_models, verify_live=lambda *a, **k: 0)
            assert seen and all("?cb=" in u for u in seen), "the gate never asks for a bare public URL"
            off = lambda *a, **k: fake_get(*a, **k, pointer=False)
            assert pointer_gate("https://cdn.example.org", ptr, get=off, runtimes=same_models, verify_live=lambda *a, **k: 0) is None
            assert pointer_gate("https://cdn.example.org", ptr, get=off, runtimes=same_models, verify_live=lambda *a, **k: 1), "a new pointer that does not verify"
            assert pointer_gate("https://cdn.example.org", ptr, get=off, runtimes={"0.3.0": {"ortWeb": "1.30.0"}}, verify_live=lambda *a, **k: 0), "another ORT minor"
            assert pointer_gate("https://cdn.example.org", {**ptr, "id": "f" * 16, "path": f"vision/releases/{'f' * 16}/release.json"}, get=off, runtimes=same_models, verify_live=lambda *a, **k: 0), "no document"

            # the publish --config gate against the live file (a copy behind it)
            def live_is(doc, status=200):
                return lambda url, **k: (status, {}, doc if isinstance(doc, bytes) else json.dumps(doc).encode())
            base_cfg = {"namesOnly": False, "release": ptr, "localizedArt": {"fr": {"list": "a"}}}
            lcg = lambda live, cfg: live_config_gate("https://cdn.example.org", cfg, get=live_is(live) if not callable(live) else live)
            assert lcg(base_cfg, {**base_cfg, "namesOnly": True}) is None, "an emergency namesOnly from the live file"
            assert lcg(base_cfg, {**base_cfg, "localizedArt": {"fr": {"list": "a"}, "ja": {"list": "b"}}}) is None, "a new language"
            other = {**ptr, "id": "f" * 16}
            assert "names release " + ptr["id"] in lcg({**base_cfg, "release": other}, base_cfg), "a copy behind the live pointer"
            assert "both name release" in lcg({**base_cfg, "release": {**ptr, "sha256": "0" * 64}}, base_cfg), "same id, another block"
            assert "names release none" in lcg(base_cfg, {k: v for k, v in base_cfg.items() if k != "release"}), "a copy without a pointer"
            assert "drops the live localizedArt entry 'fr'" in lcg(base_cfg, {**base_cfg, "localizedArt": {}}), "a dropped language"
            assert "changes the live localizedArt entry 'fr'" in lcg(base_cfg, {**base_cfg, "localizedArt": {"fr": {"list": "z"}}}), "a changed language"
            assert lcg(live_is(b"", 404), base_cfg) is None, "no live file yet"
            assert lcg(live_is(b"not json"), base_cfg) is None, "a live file that is not JSON"
            assert "HTTP 503" in lcg(live_is(b"", 503), base_cfg), "the live file can't be read"
            assert "turns off the live namesOnly" in lcg({**base_cfg, "namesOnly": True}, base_cfg), "an emergency namesOnly undone"
            assert lcg(base_cfg, {**base_cfg, "geometric": False}) is None, "an emergency geometric: false from the live file"
            assert lcg({**base_cfg, "geometric": False}, {**base_cfg, "geometric": False}) is None, "a live geometric: false kept"
            for back_on in ({**base_cfg}, {**base_cfg, "geometric": None}, {**base_cfg, "geometric": True}):
                assert "geometric stage back on" in lcg({**base_cfg, "geometric": False}, back_on), back_on
            assert "geometric stage back on" in live_config_gate("https://cdn.example.org", {**base_cfg, "release": other}, get=live_is({**base_cfg, "geometric": False}), check_release=False), "publish-release keeps it off too"
            assert live_config_gate("https://cdn.example.org", {**base_cfg, "release": other}, get=live_is(base_cfg), check_release=False) is None, "publish-release sets the pointer itself"
            webp1 = {"id": "cdn", "template": "https://cdn.example.org/art/webp1/{art}.webp"}
            webp2 = {"id": "cdn", "template": "https://cdn.example.org/art/webp2/{art}.webp"}
            originals = {"id": "cdn", "template": "https://cdn.example.org/art/{art}"}
            on_webp = {**base_cfg, "primary": webp1}
            assert lcg(base_cfg, on_webp) is None, "switching to WebP copies from the live file"
            assert lcg(on_webp, on_webp) is None, "the live WebP primary kept"
            assert lcg(on_webp, {**base_cfg, "primary": webp2}) is None, "a later generation"
            assert "back from the WebP copies the live file uses (art/webp1/)" in lcg(on_webp, {**base_cfg, "primary": originals}), "back to the originals"
            assert "back from the WebP copies" in lcg({**base_cfg, "primary": webp2}, on_webp), "an earlier generation"
            assert "back from the WebP copies" in lcg(on_webp, {k: v for k, v in on_webp.items() if k != "primary"}), "a copy without a primary"
            assert "back from the WebP copies" in lcg(on_webp, {**base_cfg, "primary": {"id": "cdn", "template": "https://cdn.example.org/art/png/{art}"}}), "another source on the same host"
            assert lcg(on_webp, {**base_cfg, "primary": None}) is None, "an emergency primary: null"
            assert lcg(on_webp, {**base_cfg, "primary": originals, "namesOnly": True}) is None, "an emergency namesOnly"
            assert "back from the WebP copies" in live_config_gate("https://cdn.example.org", {**base_cfg, "primary": originals, "release": other}, get=live_is(on_webp), check_release=False), "publish-release keeps the WebP copies too"
            assert "drops" in live_config_gate("https://cdn.example.org", {**base_cfg, "localizedArt": {}}, get=live_is(base_cfg), check_release=False), "publish-release keeps the live languages"

            # main() runs the gate for publish --config, dry runs included, and --replace-live skips it
            import contextlib, io, tempfile
            calls: list = []
            saved = {k: globals()[k] for k in ("target_from_env", "live_config_gate", "pointer_gate")}
            try:
                globals()["target_from_env"] = lambda *a, **k: Target("a", "k", "s", "b", "https://cdn.kenbunshoku.com")
                globals()["live_config_gate"] = lambda *a, **k: (calls.append("live"), "planted")[1]
                globals()["pointer_gate"] = lambda *a, **k: (calls.append("pointer"), "stop here")[1]
                with tempfile.TemporaryDirectory() as td, contextlib.redirect_stderr(io.StringIO()):
                    f = Path(td) / "config.json"
                    f.write_bytes((Path(__file__).resolve().parent / "config.json").read_bytes())
                    assert main(["publish", "--config", str(f), "--dry-run"]) == 3 and calls == ["live"], calls
                    calls.clear()
                    assert main(["publish", "--config", str(f), "--dry-run", "--replace-live"]) == 3 and calls == ["pointer"], calls
                    # A config with only releases[] (no singular release) must still hit pointer_gate.
                    calls.clear()
                    releases_only = {k: v for k, v in json.loads(f.read_text()).items() if k != "release"}
                    releases_only["releases"] = [ptr]
                    f.write_text(json.dumps(releases_only))
                    assert main(["publish", "--config", str(f), "--dry-run", "--replace-live"]) == 3 and calls == ["pointer"], calls
            finally:
                globals().update(saved)

            # releases[]: schema validation, live_config_gate, pointer_gate, verify_release_live, and live_models
            rid2 = "1122334455667788"
            d_alt_det = {**d, "id": rid2, "detector": {**refs["detector"], "sha256": hashlib.sha256(b"detector2-bytes").hexdigest(), "bytes": len(b"detector2-bytes")}}
            d_alt_bytes = json.dumps(d_alt_det).encode()
            ptr2 = {"id": rid2, "path": f"{RELEASES_PREFIX}{rid2}/release.json", "sha256": hashlib.sha256(d_alt_bytes).hexdigest(),
                    "minimumExtensionVersion": "0.3.0"}
            geo2 = {"path": f"{RELEASES_PREFIX}{rid2}/geometric.json", "sha256": "d" * 64, "manifestSha256": "e" * 64}

            # 1. releases_pointer_problems & validate_config
            assert releases_pointer_problems(None) == [] and releases_pointer_problems([]) == []
            assert releases_pointer_problems([ptr, {**ptr2, "geometric": geo2}]) == []
            assert validate_config({**cfg, "releases": [ptr, {**ptr2, "geometric": geo2}]}, None) == []
            for bad_rels in ("not-an-array-riftsight", {}, 123, True, [None], ["bad"],
                             [{"id": "BAD", "path": "../evil", "sha256": "nope"}],
                             [ptr, {**ptr2, "path": "vision/releases/wrong/release.json"}],
                             [ptr, {**ptr2, "geometric": {**geo2, "path": f"{RELEASES_PREFIX}{rid}/geometric.json"}}],
                             [ptr, {k: v for k, v in ptr2.items() if k != "minimumExtensionVersion"}],
                             [ptr, {**ptr2, "maximumExtensionVersion": "not-a-ver"}]):
                assert releases_pointer_problems(bad_rels), bad_rels
                assert validate_config({**cfg, "release": ptr, "releases": bad_rels}, None), bad_rels

            # 2. live_config_gate protects releases[] (including check_release=False for publish-release)
            with_rels = {**base_cfg, "releases": [ptr2]}
            assert lcg(with_rels, with_rels) is None, "identical releases[] passes"
            assert lcg(with_rels, {**with_rels, "namesOnly": True}) is None, "emergency namesOnly keeping releases[]"
            assert f"releases block is none, but the live file has [{rid2}]" in lcg(with_rels, base_cfg), "dropping live releases[]"
            assert f"releases block is [{rid2}], but the live file has none" in lcg(base_cfg, with_rels), "adding releases[] without --replace-live"
            assert f"releases block is [{rid}], but the live file has [{rid2}]" in lcg(with_rels, {**base_cfg, "releases": [ptr]}), "changing releases[] id"
            assert f"both name [{rid2}]" in lcg(with_rels, {**base_cfg, "releases": [{**ptr2, "sha256": "0" * 64}]}), "changing releases[] sha"
            assert f"releases block is [], but the live file has [{rid2}]" in lcg(with_rels, {**base_cfg, "releases": []}), "emptying live releases[]"
            assert f"releases block is none, but the live file has [{rid2}]" in live_config_gate(
                "https://cdn.example.org", {**base_cfg, "release": other}, get=live_is(with_rels), check_release=False
            ), "publish-release without --replace-live must not wipe live releases[]"
            assert live_config_gate(
                "https://cdn.example.org", {**with_rels, "release": other}, get=live_is(with_rels), check_release=False
            ) is None, "publish-release keeping live releases[] passes"

            # publish_release refuses dropping live releases[], and --replace-live still verifies new releases[]
            cfg_file.write_text(json.dumps(cfg))
            live_with_rels_same_models = lambda url, **k: (
                (200, {}, json.dumps({**cfg, "releases": [ptr]}).encode()) if url.split("?")[0].endswith(CONFIG_KEY)
                else fake_get(url, **k)
            )
            sp_dry = SimpleNamespace(**{**vars(args), "set_pointer": True, "dry_run": True})
            assert refused(lambda: publish_release(sp_dry, tgt, s3=FakeS3(), node=node_ok, log=lambda _: None,
                                                   get=live_with_rels_same_models, runtimes=same_models)), \
                "publish-release refuses a local config that drops live releases[]"
            cfg_file.write_text(json.dumps({**cfg, "releases": [ptr2]}))
            assert refused(lambda: publish_release(SimpleNamespace(**{**vars(sp_dry), "replace_live": True}), tgt, s3=FakeS3(),
                                                   node=node_ok, log=lambda _: None, get=no_pointer, runtimes=same_models,
                                                   verify_live=lambda *a, **k: 0)), \
                "publish-release --replace-live still refuses an unverified releases[] entry"
            cfg_file.write_text(json.dumps(cfg))

            # 3. pointer_gate checks every entry of releases[] alongside release
            served2 = {
                f"{RELEASES_PREFIX}{rid2}/release.json": ReleaseFile(f"{RELEASES_PREFIX}{rid2}/release.json", d_alt_bytes, hashlib.sha256(d_alt_bytes).hexdigest(), "application/json"),
                f"{RELEASES_PREFIX}{rid2}/detector.onnx": ReleaseFile(f"{RELEASES_PREFIX}{rid2}/detector.onnx", b"detector2-bytes", hashlib.sha256(b"detector2-bytes").hexdigest(), "application/octet-stream"),
                **{f"{RELEASES_PREFIX}{rid2}/{f.key.rsplit('/', 1)[1]}": f for f in files if f.key.rsplit("/", 1)[1] not in ("release.json", "detector.onnx")},
            }
            def dual_get(url, origin=None, method="GET", headers=None, live_doc=None, rid2_ok=True, rid2_cors=True):
                path = url.split("cdn.example.org/", 1)[1].split("?")[0]
                if path == CONFIG_KEY:
                    return 200, {"content-type": "application/json"}, json.dumps(live_doc if live_doc is not None else cfg).encode()
                f = served.get(path) or (served2.get(path) if rid2_ok else None)
                if not f:
                    return 404, {}, b""
                h = {"content-type": f.content_type, "cache-control": RELEASE_CACHE}
                if origin and (rid2_cors or not path.startswith(f"{RELEASES_PREFIX}{rid2}/")):
                    h["access-control-allow-origin"] = origin
                if headers and f.content_type == "application/json":
                    h["content-encoding"] = "zstd"
                return 200, h, f.data

            seen_checked: list[tuple[str, object]] = []
            record_verify = lambda *a, **k: (seen_checked.append((k["candidate"], k.get("geometric"))), 0)[1]
            # Live has release=ptr; local keeps release=ptr and adds releases=[ptr2+geo2] -> only ptr2 checked, with geometric.
            ptr2_geo = {**ptr2, "geometric": geo2}
            assert pointer_gate(
                "https://cdn.example.org", {**cfg, "release": ptr, "releases": [ptr2_geo]},
                get=lambda *a, **k: dual_get(*a, **k, live_doc={**cfg, "release": ptr}),
                runtimes=same_models, verify_live=record_verify
            ) is None
            assert seen_checked == [(rid2, geo2)], seen_checked
            # Both release and releases[] already live -> emergency namesOnly skips re-checking both.
            assert pointer_gate(
                "https://cdn.example.org", {**cfg, "namesOnly": True, "release": ptr, "releases": [ptr2]},
                get=lambda *a, **k: dual_get(*a, **k, live_doc={**cfg, "release": ptr, "releases": [ptr2]}),
                runtimes=same_models, verify_live=lambda *a, **k: 1
            ) is None, "emergency publish keeping live release + releases[] needs no re-check"
            # Incompatible ORT minor in releases[] is refused.
            assert "releases[0]" in (pointer_gate(
                "https://cdn.example.org", {**cfg, "release": ptr, "releases": [ptr2]},
                get=lambda *a, **k: dual_get(*a, **k, live_doc={**cfg, "release": ptr}),
                runtimes={"0.3.0": {"ortWeb": "1.30.0"}}, verify_live=lambda *a, **k: 0
            ) or ""), "ORT-incompatible releases[] entry refused"
            # Missing document for releases[] entry is refused.
            assert "releases[0]" in (pointer_gate(
                "https://cdn.example.org", {**cfg, "release": ptr, "releases": [ptr2]},
                get=lambda *a, **k: dual_get(*a, **k, live_doc={**cfg, "release": ptr}, rid2_ok=False),
                runtimes=same_models, verify_live=lambda *a, **k: 0
            ) or ""), "missing releases[] document refused"
            # Failing verify_live for releases[] entry is refused.
            assert "releases[0]" in (pointer_gate(
                "https://cdn.example.org", {**cfg, "release": ptr, "releases": [ptr2]},
                get=lambda *a, **k: dual_get(*a, **k, live_doc={**cfg, "release": ptr}),
                runtimes=same_models, verify_live=lambda *a, **k: 1
            ) or ""), "unverified releases[] entry refused"

            # 4. verify_release_live inspects releases[] alongside release
            node_ids: list[str] = []
            def node_track(a):
                expect = a[a.index("--expect-id") + 1]
                node_ids.append(expect)
                return {"ok": True, "id": expect, "bankEntries": 1, "bankCards": 1, "catalogCards": 1, "sessions": "skipped"}

            both_doc = {**cfg, "release": ptr, "releases": [ptr2]}
            assert verify_release_live("https://cdn.example.org", get=lambda *a, **k: dual_get(*a, **k, live_doc=both_doc),
                                       node=node_track, extension_ids=["e" * 32]) == 0
            assert node_ids == [rid, rid2], node_ids
            assert verify_release_live("https://cdn.example.org", expect_id=rid2, get=lambda *a, **k: dual_get(*a, **k, live_doc=both_doc),
                                       node=node_track, extension_ids=["e" * 32]) == 0
            assert verify_release_live("https://cdn.example.org", expect_id="ffffffffffffffff",
                                       get=lambda *a, **k: dual_get(*a, **k, live_doc=both_doc),
                                       node=node_track, extension_ids=["e" * 32]) > 0
            assert verify_release_live("https://cdn.example.org", get=lambda *a, **k: dual_get(*a, **k, live_doc=both_doc, rid2_ok=False),
                                       node=node_track, extension_ids=["e" * 32]) > 0, "broken releases[] target fails verify-release-live"
            assert verify_release_live("https://cdn.example.org", get=lambda *a, **k: dual_get(*a, **k, live_doc=both_doc, rid2_cors=False),
                                       node=node_track, extension_ids=["e" * 32]) > 0, "bad CORS on releases[] target fails"
            assert verify_release_live("https://cdn.example.org",
                                       get=lambda *a, **k: dual_get(*a, **k, live_doc={**cfg, "release": ptr, "releases": [ptr2_geo]}),
                                       node=node_track, extension_ids=["e" * 32]) > 0, "missing geometric.json on releases[] target fails"
            # Config with ONLY releases[] (no singular release) still verifies it.
            node_ids.clear()
            rels_only_doc = {**cfg, "releases": [ptr2]}
            assert verify_release_live("https://cdn.example.org", get=lambda *a, **k: dual_get(*a, **k, live_doc=rels_only_doc),
                                       node=node_track, extension_ids=["e" * 32]) == 0 and node_ids == [rid2]
            assert verify_release_live("https://cdn.example.org", get=lambda *a, **k: dual_get(*a, **k, live_doc=rels_only_doc, rid2_ok=False),
                                       node=node_track, extension_ids=["e" * 32]) > 0
            # Malformed releases in live config.json fails verify-release-live even if release is valid.
            assert verify_release_live("https://cdn.example.org",
                                       get=lambda *a, **k: dual_get(*a, **k, live_doc={**cfg, "release": ptr, "releases": "bad"}),
                                       node=node_track, extension_ids=["e" * 32]) > 0
            assert verify_release_live("https://cdn.example.org",
                                       get=lambda *a, **k: dual_get(*a, **k, live_doc={**cfg, "releases": []}),
                                       node=node_track, extension_ids=["e" * 32]) == 0

            # 5. live_models inspects releases[] alongside release
            lm_both = live_models("https://cdn.example.org", same_models, "0.3.0", None,
                                  get=lambda *a, **k: dual_get(*a, **k, live_doc=both_doc))
            assert [row[0] for row in lm_both] == [f"live release {rid}", f"live release {rid2}"], lm_both
            lm_rels_only = live_models("https://cdn.example.org", same_models, "0.3.0", None,
                                       get=lambda *a, **k: dual_get(*a, **k, live_doc=rels_only_doc))
            assert [row[0] for row in lm_rels_only] == [f"live release {rid2}"], lm_rels_only
            # Duplicate release id across release and releases[] is fetched once.
            lm_dup = live_models("https://cdn.example.org", same_models, "0.3.0", None,
                                 get=lambda *a, **k: dual_get(*a, **k, live_doc={**cfg, "release": ptr, "releases": [ptr]}))
            assert [row[0] for row in lm_dup] == [f"live release {rid}"], lm_dup
            # publish_release notices model diff against live releases[] entry and requires --sessions.
            sp_no_cfg = SimpleNamespace(**{**vars(args), "config": None, "set_pointer": False, "dry_run": True, "sessions": False})
            assert refused(lambda: publish_release(sp_no_cfg, tgt, s3=FakeS3(), node=node_ok, log=lambda _: None,
                                                   get=lambda *a, **k: dual_get(*a, **k, live_doc=both_doc),
                                                   runtimes=same_models)), "model diff against live releases[] entry requires --sessions"
            assert publish_release(SimpleNamespace(**{**vars(sp_no_cfg), "sessions": True}), tgt, s3=FakeS3(), node=node_ok,
                                   log=lambda _: None, get=lambda *a, **k: dual_get(*a, **k, live_doc=both_doc),
                                   runtimes=same_models) == 0, "--sessions allows model diff against live releases[]"

            # 6. v0.20.0 dual-tier releases[]: requiresWebGpu, bank.bin, spatial.json + spatial.bin, --set-releases, spatial: false
            for value in (True, False, None):
                assert validate_config(cfg | {"spatial": value}, None) == [], value
            for value in ("false", 0, 1, {}):
                assert validate_config(cfg | {"spatial": value}, None), value
            assert "spatial stage back on" in lcg({**base_cfg, "spatial": False}, base_cfg)
            assert lcg({**base_cfg, "spatial": False}, {**base_cfg, "spatial": False}) is None
            assert lcg(base_cfg, {**base_cfg, "spatial": False}) is None

            sp_ptr = {"path": f"{RELEASES_PREFIX}{rid}/spatial.json", "sha256": "e" * 64, "indexSha256": "f" * 64}
            assert release_pointer_problems({**ok_ptr, "requiresWebGpu": True, "spatial": sp_ptr}) == []
            for bad_v20 in ({**ok_ptr, "requiresWebGpu": "yes"}, {**ok_ptr, "spatial": "bad"},
                            {**ok_ptr, "spatial": {**sp_ptr, "path": "vision/releases/ffffffffffffffff/spatial.json"}},
                            {**ok_ptr, "spatial": {**sp_ptr, "indexSha256": "nope"}}):
                assert release_pointer_problems(bad_v20), bad_v20

            # Build a v0.20.0 WebGPU-only release with bank.bin + spatial.json + spatial.bin
            rid_v20 = "28b7e5eaf7274f8f"
            v20_dir = Path(tmp) / rid_v20
            v20_dir.mkdir()
            v20_legal = Path(tmp) / "legal_v20"
            v20_legal.mkdir()
            (v20_legal / "LICENSE").write_text("license")
            (v20_legal / "NOTICE").write_text(f"Kenbunshoku models (release {rid_v20})\nmore")
            (v20_legal / "PROVENANCE.md").write_text("provenance")
            v20_refs = {}
            for key, name in (("detector", "detector.onnx"), ("recognizer", "recognizer.onnx"), ("bank", "bank.bin"),
                              ("groups", "bank.identity-groups.json"), ("catalog", "catalog.json")):
                data = f"v20-{name}-bytes".encode()
                (v20_dir / name).write_bytes(data)
                v20_refs[key] = {"path": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
            v20_doc = {
                "id": rid_v20,
                "detector": v20_refs["detector"],
                "recognizer": v20_refs["recognizer"],
                "bank": v20_refs["bank"],
                "identity": {"groups": v20_refs["groups"]},
                "catalog": v20_refs["catalog"],
                "runtime": {"ortWeb": "1.29.0", "executionProviders": ["webgpu"]},
            }
            (v20_dir / "release.json").write_text(json.dumps(v20_doc))
            sp_bin_data = SPATIAL_MAGIC + b"\x00\x02" + b"S" * 120
            sp_bin_sha = hashlib.sha256(sp_bin_data).hexdigest()
            (v20_dir / "spatial.bin").write_bytes(sp_bin_data)
            sp_settings_doc = {
                "schemaVersion": 1,
                "kind": "spatial-settings",
                "index": {"path": f"/vision/releases/{rid_v20}/spatial.bin", "sha256": sp_bin_sha, "bytes": len(sp_bin_data)},
                "candidates": {"embeddingTopK": 5},
                "fusion": {"minRawScore": 0.5, "penalty": 0.05},
            }
            sp_settings_bytes = json.dumps(sp_settings_doc).encode()
            (v20_dir / "spatial.json").write_bytes(sp_settings_bytes)

            # spatial_config_problems() rejects misplaced keys (such as flat "config") and bad value types.
            assert spatial_config_problems(sp_settings_doc) == []
            assert spatial_config_problems({
                "schemaVersion": 1, "kind": "spatial-stage",
                "index": sp_settings_doc["index"],
            }) == []
            for bad_sp_doc in (
                {**sp_settings_doc, "config": {"minRawScore": 0.5}},
                {**sp_settings_doc, "schemaVersion": True},
                {**sp_settings_doc, "kind": "other"},
                {**sp_settings_doc, "fusion": {"unknownKey": 1}},
                {**sp_settings_doc, "fusion": {"minRawScore": "0.5"}},
                {**sp_settings_doc, "candidates": {"embeddingTopK": 5.5}},
                {**sp_settings_doc, "gate": {"sources": [123]}},
            ):
                assert spatial_config_problems(bad_sp_doc), bad_sp_doc
            bad_sp_file = Path(tmp) / "bad-spatial.json"
            bad_sp_file.write_text(json.dumps({**sp_settings_doc, "config": {"minRawScore": 0.5}}))

            lr_v20 = load_local_release(v20_dir, v20_legal)
            bank_rf = next(f for f in lr_v20.pinned if f.key.endswith("/bank.bin"))
            assert bank_rf.content_type == "application/octet-stream", "bank.bin is binary"
            assert spatial_index_key(sp_settings_doc, "https://cdn.example.org") == f"vision/releases/{rid_v20}/spatial.bin"
            assert spatial_index_key({"index": {"path": f"https://cdn.example.org/vision/spatial/{rid_v20}/spatial.bin"}},
                                     "https://cdn.example.org") == f"vision/spatial/{rid_v20}/spatial.bin"
            for bad_sp_path in ("https://optcgapi.com/vision/releases/28b7e5eaf7274f8f/spatial.bin",
                                "/vision/releases/28b7e5eaf7274f8f/other.bin",
                                "/vision/releases/28b7e5eaf7274f8f/spatial.bin?v=1"):
                assert refused(lambda p=bad_sp_path: spatial_index_key({"index": {"path": p}}, "https://cdn.example.org")), bad_sp_path

            # Publish v0.20.0 Tier-1 into releases[] via --set-releases + --requires-webgpu + --spatial
            live_v20_cfg = {**cfg, "release": ptr, "releases": [ptr2]}
            cfg_v20_file = Path(tmp) / "config-v20.json"
            cfg_v20_file.write_text(json.dumps(live_v20_cfg))
            v20_runtimes = {"0.9.0": {"ortWeb": "1.29.0", "bundledRelease": {"id": "f" * 16, "detectorSha256": "1" * 64, "recognizerSha256": "2" * 64}}}
            v20_args = SimpleNamespace(
                release=str(v20_dir), legal=str(v20_legal), min_version="0.9.0", max_version=None,
                sessions=True, fix_metadata=False, dry_run=False, geometric=None, geo_manifest_sha256=None,
                spatial=str(v20_dir / "spatial.json"), spatial_bin=None, requires_webgpu=True,
                config=str(cfg_v20_file), set_pointer=False, set_releases=True, replace_live=False,
            )
            # WebGPU-only release without --requires-webgpu is refused.
            assert refused(lambda: publish_release(
                SimpleNamespace(**{**vars(v20_args), "requires_webgpu": False, "dry_run": True}),
                tgt, s3=FakeS3(), node=lambda a: {"ok": True, "id": rid_v20, "bankEntries": 1, "bankCards": 1, "catalogCards": 1, "sessions": "ok"},
                log=lambda _: None, get=lambda *a, **k: dual_get(*a, **k, live_doc=live_v20_cfg), runtimes=v20_runtimes,
            )), "webgpu-only release must require --requires-webgpu"
            # Misplaced settings in spatial.json (e.g. flat "config" block) are refused before upload.
            assert refused(lambda: publish_release(
                SimpleNamespace(**{**vars(v20_args), "spatial": str(bad_sp_file), "dry_run": True}),
                tgt, s3=FakeS3(), node=lambda a: {"ok": True, "id": rid_v20, "bankEntries": 1, "bankCards": 1, "catalogCards": 1, "sessions": "ok"},
                log=lambda _: None, get=lambda *a, **k: dual_get(*a, **k, live_doc=live_v20_cfg), runtimes=v20_runtimes,
            )), "misplaced settings in spatial.json must be refused"
            # --set-pointer and --set-releases together is refused.
            assert refused(lambda: publish_release(
                SimpleNamespace(**{**vars(v20_args), "set_pointer": True, "dry_run": True}),
                tgt, s3=FakeS3(), node=lambda a: {"ok": True, "id": rid_v20, "bankEntries": 1, "bankCards": 1, "catalogCards": 1, "sessions": "ok"},
                log=lambda _: None, get=lambda *a, **k: dual_get(*a, **k, live_doc=live_v20_cfg), runtimes=v20_runtimes,
            )), "--set-pointer and --set-releases are mutually exclusive"
            # Stale local config that dropped an unrelated live releases[] entry (ptr2) is refused.
            stale_v20_file = Path(tmp) / "config-v20-stale.json"
            stale_v20_file.write_text(json.dumps({**cfg, "release": ptr}))
            assert refused(lambda: publish_release(
                SimpleNamespace(**{**vars(v20_args), "config": str(stale_v20_file), "dry_run": True}),
                tgt, s3=FakeS3(), node=lambda a: {"ok": True, "id": rid_v20, "bankEntries": 1, "bankCards": 1, "catalogCards": 1, "sessions": "ok"},
                log=lambda _: None, get=lambda *a, **k: dual_get(*a, **k, live_doc=live_v20_cfg), runtimes=v20_runtimes,
            )), "--set-releases refuses dropping an unrelated live releases[] entry"

            # Full publish succeeds: uploads spatial.bin before spatial.json before release.json before config.json,
            # keeps singular `release` and unrelated Tier-2 `ptr2`, and appends Tier-1 with requiresWebGpu + spatial.
            s3_v20 = FakeS3()
            seen_sp: list = []
            real_verify, verify = verify, (lambda base, samples, get=None: 0)
            try:
                assert publish_release(
                    v20_args, tgt, s3=s3_v20,
                    node=lambda a: {"ok": True, "id": rid_v20, "bankEntries": 1, "bankCards": 1, "catalogCards": 1, "sessions": "ok"},
                    log=lambda _: None, get=lambda *a, **k: dual_get(*a, **k, live_doc=live_v20_cfg),
                    runtimes=v20_runtimes,
                    verify_live=lambda *a, **k: (seen_sp.append(k.get("spatial")), 0)[1],
                ) == 0
            finally:
                verify = real_verify
            v20_keys = [p[0] for p in s3_v20.puts]
            assert v20_keys.index(f"{RELEASES_PREFIX}{rid_v20}/spatial.bin") < v20_keys.index(f"{RELEASES_PREFIX}{rid_v20}/spatial.json")
            assert v20_keys.index(f"{RELEASES_PREFIX}{rid_v20}/spatial.json") < v20_keys.index(f"{RELEASES_PREFIX}{rid_v20}/release.json")
            assert v20_keys.index(f"{RELEASES_PREFIX}{rid_v20}/release.json") < v20_keys.index(CONFIG_KEY)
            written_v20 = json.loads(cfg_v20_file.read_text())
            assert written_v20["release"] == ptr, "singular release kept intact"
            assert len(written_v20["releases"]) == 2 and written_v20["releases"][0] == ptr2
            t1_ptr = written_v20["releases"][1]
            assert t1_ptr["id"] == rid_v20 and t1_ptr["requiresWebGpu"] is True
            assert t1_ptr["spatial"] == {
                "path": f"{RELEASES_PREFIX}{rid_v20}/spatial.json",
                "sha256": hashlib.sha256(sp_settings_bytes).hexdigest(),
                "indexSha256": sp_bin_sha,
            }
            assert seen_sp == [t1_ptr["spatial"]]

            # verify_release_live checks bank.bin (binary), spatial.json, and HTTP 206 Range + CVSPAT on spatial.bin
            v20_served = {k: (data, ctype) for k, (data, _m, ctype, _c) in s3_v20.objects.items()}
            def v20_get(url, origin=None, method="GET", headers=None, range_status=206, range_cors=True, bad_magic=False):
                path = url.split("cdn.example.org/", 1)[1].split("?")[0]
                if path not in v20_served:
                    return 404, {}, b""
                data, ctype = v20_served[path]
                h = {"content-type": ctype, "cache-control": RELEASE_CACHE, "content-length": str(len(data))}
                if origin:
                    h["access-control-allow-origin"] = origin
                if headers and "Range" in headers:
                    if not range_cors:
                        h.pop("access-control-allow-origin", None)
                    chunk = (b"XXXXXX" + data[6:64]) if bad_magic else data[:64]
                    if range_status == 206:
                        h["content-range"] = f"bytes 0-63/{len(data)}"
                        return 206, h, chunk
                    return range_status, h, data
                if headers and ctype == "application/json":
                    h["content-encoding"] = "zstd"
                return 200, h, b"" if method == "HEAD" else data
            v20_node = lambda a: {"ok": True, "id": rid_v20, "bankEntries": 1, "bankCards": 1, "catalogCards": 1, "sessions": "ok"}
            vl_v20 = lambda **k: verify_release_live(
                "https://cdn.example.org", candidate=rid_v20, expect_sha=t1_ptr["sha256"],
                node=v20_node, extension_ids=["e" * 32], spatial=t1_ptr["spatial"], **k,
            )
            assert vl_v20(get=v20_get) == 0, "v0.20.0 spatial + bank.bin verifies live"
            assert vl_v20(get=lambda *a, **k: v20_get(*a, **k, range_status=200)) > 0, "HTTP 200 instead of 206 Range fails"
            assert vl_v20(get=lambda *a, **k: v20_get(*a, **k, range_cors=False)) > 0, "missing CORS on 206 Range fails"
            assert vl_v20(get=lambda *a, **k: v20_get(*a, **k, bad_magic=True)) > 0, "bad CVSPAT magic fails"

            # live_models refuses unreadable/failed live config or release documents instead of silently falling back
            assert len(live_models("https://cdn.example.org", same_models, "0.3.0", None,
                                   get=lambda u, **k: (404, {}, b""))) == 1, "404 live config falls back to bundled models"
            for bad_cfg_get, why in (
                (lambda u, **k: (0, {"x-error": "URLError: timed out"}, b""), "network error reading live config"),
                (lambda u, **k: (503, {}, b""), "HTTP 503 reading live config"),
                (lambda u, **k: (200, {}, b"{not json"), "invalid JSON live config"),
                (lambda u, **k: (200, {}, b"[]"), "non-object live config"),
                (lambda u, **k: (200, {}, json.dumps({**cfg, "release": "bad"}).encode()), "malformed release pointer"),
                (lambda u, **k: (200, {}, json.dumps({**cfg, "releases": "bad"}).encode()), "malformed releases field"),
                (lambda u, **k: (200, {}, json.dumps({**cfg, "release": {**ptr, "sha256": "nope"}}).encode()), "invalid live pointer"),
            ):
                assert refused(lambda g=bad_cfg_get: live_models("https://cdn.example.org", same_models, "0.3.0", None, get=g)), why
            # Live config has a pointer, but fetching its release document fails or is malformed
            for bad_rel_res, why in (
                ((0, {"x-error": "TimeoutError: read timed out"}, b""), "network error reading live release"),
                ((500, {}, b""), "HTTP 500 reading live release"),
                ((200, {}, b"{not json"), "invalid JSON live release"),
                ((200, {}, json.dumps({"detector": {}}).encode()), "missing sha256 in live release"),
            ):
                bad_rel_get = lambda u, r=bad_rel_res, **k: (200, {}, json.dumps(both_doc).encode()) if u.split("?")[0].endswith(CONFIG_KEY) else r
                assert refused(lambda g=bad_rel_get: live_models("https://cdn.example.org", same_models, "0.3.0", None, get=g)), why
            # publish_release refuses without --sessions when live_models fails, and proceeds with --sessions
            net_err_get = lambda u, **k: (0, {"x-error": "URLError: connection reset"}, b"")
            assert refused(lambda: publish_release(sp_no_cfg, tgt, s3=FakeS3(), node=node_ok, log=lambda _: None,
                                                   get=net_err_get, runtimes=same_models)), "network error blocks publish without --sessions"
            assert publish_release(SimpleNamespace(**{**vars(sp_no_cfg), "sessions": True}), tgt, s3=FakeS3(), node=node_ok,
                                   log=lambda _: None, get=net_err_get, runtimes=same_models) == 0, "--sessions bypasses live_models"

            # CORS HEAD probe reports network errors and HTTP failures distinctly from missing CORS headers
            def head_err_get(url, origin=None, method="GET", headers=None, err_res=(0, {"x-error": "TimeoutError: timed out"}, b"")):
                if method == "HEAD" and origin:
                    return err_res
                return fake_get(url, origin=origin, method=method, headers=headers)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert verify_release_live("https://cdn.example.org", get=head_err_get, node=node_ok, extension_ids=["e" * 32]) > 0
            out_txt = buf.getvalue()
            assert "CORS probe for chrome-extension://" in out_txt and "TimeoutError: timed out" in out_txt and "no CORS header" not in out_txt, out_txt

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert verify_release_live("https://cdn.example.org",
                                           get=lambda *a, **k: head_err_get(*a, **k, err_res=(503, {}, b"")),
                                           node=node_ok, extension_ids=["e" * 32]) > 0
            out_txt = buf.getvalue()
            assert "CORS probe for chrome-extension://" in out_txt and "returned HTTP 503" in out_txt and "no CORS header" not in out_txt, out_txt

            # Spatial index HEAD CORS probe reports network error distinctly from missing CORS header
            def sp_cors_err_get(url, origin=None, method="GET", headers=None):
                path = url.split("cdn.example.org/", 1)[1].split("?")[0]
                if method == "HEAD" and path.endswith("spatial.bin") and origin == f"chrome-extension://{'f' * 32}":
                    return 0, {"x-error": "OSError: connection reset"}, b""
                return v20_get(url, origin=origin, method=method, headers=headers)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert verify_release_live(
                    "https://cdn.example.org", candidate=rid_v20, expect_sha=t1_ptr["sha256"],
                    get=sp_cors_err_get, node=v20_node, extension_ids=["e" * 32, "f" * 32], spatial=t1_ptr["spatial"],
                ) > 0
            out_txt = buf.getvalue()
            assert "CORS probe for chrome-extension://" in out_txt and "OSError: connection reset" in out_txt and "no CORS header" not in out_txt, out_txt


if __name__ == "__main__":
    sys.exit(main())
