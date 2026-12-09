# Card-art CDN (`cdn/`)

Serves One Piece Card Game images for the Kenbunshoku extension from the project's own
Cloudflare account and domain (`cdn.kenbunshoku.com`), plus the small settings file
(`config.json`, contract in [SETTINGS.md](SETTINGS.md)) that tells the extension where images
come from.

- **Why a separate account and domain:** a complaint from a rights holder reaches only this
  project's service, and the whole thing can be handed to a maintainer (account, domain,
  settings file).
- **What this folder never holds:** images. They stay on the maintainer's machine, in the card
  mirror, and go from there straight to R2. No repository carries them.

## Layout on the CDN

| Key | What | Cache-Control |
|---|---|---|
| `art/<art path>` | the image, original bytes, path = the catalog's `art` value (e.g. `OP01-001.png`, `jp/…png`) | `public, max-age=86400` |
| `art/index.json` | every uploaded path with sha256 and size: the tool's record of what is live | `no-cache` |
| `art/webp<N>/<art path>.webp` | a WebP copy of each image, generation N (below) | `public, max-age=31536000, immutable` |
| `art/webp<N>/index.json` | each copy's sha256 and size, and the original it was made from | `no-cache` |
| `config.json` | the extension's settings ([SETTINGS.md](SETTINGS.md)) | `public, max-age=300` |
| `vision/geo/<source-16>/` | the geometric stage's packed card-feature index (below) | `public, max-age=31536000, immutable` |
| `vision/releases/<id>/` | a card-recognition release installs may run instead of their bundled one (below) | `public, max-age=31536000, immutable` |
| `vision/releases/index.json` | the tool's record of published releases | `no-cache` |
| `l10n/<lang>/` | card pictures in another language and their card list (below) | `public, max-age=31536000, immutable` |

Uploads are additive: the tool never deletes. Order is images → `art/index.json` →
`config.json` (only with `--config`, and only if every image landed).

## One-time setup (maintainer, about 30 minutes)

1. **A new Cloudflare account** under an email you would be willing to hand over, not linked to
   any other project's account.
2. **A domain, bought in that account** (Cloudflare Registrar, about $10 a year), neutral: not
   not "One Piece". The images will be served from `cdn.<domain>`.
3. **R2** (Dashboard → R2; Cloudflare asks for a payment method even on the free tier): create a
   bucket (any name, e.g. `card-art`), location Automatic. Leave the `r2.dev` public URL **disabled**.
   Bucket → Settings → Custom Domains → connect `cdn.<domain>`.
4. **CORS** (bucket → Settings → CORS policy), so the extension and YouTube/Twitch pages can
   read `config.json`:
   ```json
   [{ "AllowedOrigins": ["*"], "AllowedMethods": ["GET", "HEAD"], "AllowedHeaders": ["*"], "MaxAgeSeconds": 3600 }]
   ```
5. **An R2 API token** (R2 → Manage R2 API Tokens → Create): permission *Object Read & Write*,
   **scoped to that one bucket**. Copy the Access Key ID, the Secret Access Key and the account
   ID shown on the R2 page.
6. **On your machine**, `cdn/.env` (gitignored; never paste the values into a chat or an issue):
   ```
   OPCDN_R2_ACCOUNT_ID=…
   OPCDN_R2_ACCESS_KEY_ID=…
   OPCDN_R2_SECRET_ACCESS_KEY=…
   OPCDN_BUCKET=<bucket name>
   OPCDN_PUBLIC_BASE=https://cdn.kenbunshoku.com
   ```
7. **Domain:** `kenbunshoku.com`; images and `config.json` are served from
   `cdn.kenbunshoku.com`. The live settings are `config.json` in this folder.
8. **Network Error Logging off.** Turn off Network Error Logging for the zone (or strip NEL/Report-To
   with a response header transform rule); verify checks it. Otherwise every viewer's browser
   sends error reports to a Cloudflare host the extension does not otherwise contact.

Handing over later: the maintainer becomes an administrator of the Cloudflare account and you
leave it; the domain transfers with the account. Whoever owns the domain owns `config.json`,
which is where images come from.

## Usage

```bash
cd cdn
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
CATALOG=<the card mirror's catalog JSON>   # entries with an id and an `art` path
IMAGES=<the card mirror's image folder>    # the `art` paths are relative to it

# 1. Offline check: every art path exists, is a real jpg/png, nothing escapes the folder
.venv/bin/python opcdn.py plan --offline --catalog $CATALOG --images $IMAGES

# 2. Against the live bucket, upload nothing
.venv/bin/python opcdn.py publish --env-file .env --catalog $CATALOG --images $IMAGES --dry-run

# 3. Publish (images, then the index)
.venv/bin/python opcdn.py publish --env-file .env --catalog $CATALOG --images $IMAGES

# 4. Check what is served: config contract, headers, CORS, sampled images by sha256
.venv/bin/python opcdn.py verify --env-file .env
```

- **A new set:** once the card mirror has added the images and the catalog, re-run steps 2–4.
  Only new or changed files are uploaded. Then the set's index and release (below); the whole
  routine is in [MAINTAINING.md](../MAINTAINING.md).
- **The settings file** goes out on its own, last. The very first one is `publish --env-file .env
  --config config.json`. After that, start from the live file, because card updates change it on
  the CDN and the repository's copy only catches up in the next release pull request:
  `curl -s https://cdn.kenbunshoku.com/config.json -o live.json`, edit that, and publish it.
  `publish --config` refuses a file whose `release` block differs from the live one, that drops or
  changes a live `localizedArt` entry (new languages may be added), that turns off a live
  `namesOnly`, that turns the geometric stage back on after a live `geometric: false`, or that
  moves the pictures back from the live WebP generation to the originals or an earlier generation
  (an emergency `primary: null` or `namesOnly: true` file still goes through), unless
  `--replace-live` is given; `publish-release` checks the same, apart from the
  `release` block it sets. A change made this way reaches the repository's copy in the next release
  pull request.
- **Switching images off or over:** in a copy of the live file, set `namesOnly: true`, or
  `primary: null` to fall back to the community server, then `publish --env-file .env --config
  live.json` (config only) and `verify`. Installed extensions follow within about an hour.
- **A replaced image** (e.g. a better scan) reaches viewers within a day; purge its URL in the
  Cloudflare dashboard (Caching → Configuration → Custom Purge) to make it immediate.
- **Exit codes:** 0 ok; 1 failed uploads or verify failures; 3 refused by a guard (nothing
  uploaded).

## WebP copies (`art/webp<N>/`)

Most originals are PNG (about 310 KB on average; 1.7 GB for 5,489 pictures). A generation folder
holds a WebP copy of each at quality 75: about a third of the bytes, with no difference visible at the
largest card size. Copies never change, so they are served immutable and a browser that has shown a
card once never asks for it again. `config.json` switches to them by its primary template alone,
which every installed version follows:

```json
"primary": { "id": "cdn", "template": "https://cdn.kenbunshoku.com/art/webp1/{art}.webp" },
"fallbacks": [
  { "id": "cdn-original", "template": "https://cdn.kenbunshoku.com/art/{art}" },
  { "id": "optcgapi", "template": "https://optcgapi.com/media/static/Card_Images/{sourceFile}" }
]
```

The originals stay where they are, as the first fallback: installs still on an older `config.json`
(at most an hour) and the default bundled in each version keep loading them.

```bash
# needs Pillow (requirements.txt). What would be encoded, against the live bucket (uploads nothing)
.venv/bin/python opcdn.py publish-webp --env-file .env --catalog $CATALOG --images $IMAGES --generation 1 --dry-run

# Encode and upload the missing copies (8 at a time, each checked), then art/webp1/index.json
.venv/bin/python opcdn.py publish-webp --env-file .env --catalog $CATALOG --images $IMAGES --generation 1

# Read them back over HTTPS: every original covered, sampled copies' bytes, type, caching, CORS
.venv/bin/python opcdn.py verify-webp --env-file .env --generation 1
```

- **A new set:** after `publish`, run `publish-webp` with the same catalog and generation; only the new
  pictures are encoded. `publish --config` and `publish-release --config` refuse a `config.json` whose
  primary names a generation that lacks a copy of any picture in `art/index.json` (a `namesOnly` file
  is never held back), and `verify` checks the generation the live primary names. Once the live
  primary is a generation, a copy of the settings file must keep it (or name a later one), so start
  every `config.json` from a fresh copy of the live file.
- **A replaced original** (a better scan): a generation never changes a copy, so `publish-webp` refuses
  it. Publish every copy into the next generation (`--generation 2`), then point the primary at
  `art/webp2/`. Viewers download each card once more; the old generation can stay.
- A generation has one quality: a run at another `--quality` is refused (start a new generation).
- A copy keeps its original's colour profile and transparency (the card's rounded corners).

## The geometric index (`vision/geo/`)

The extension's extra-accuracy stage downloads a packed card-feature index (`cardvision
pack-features`: `manifest.json` and eight `shard-N.bin`, about 60 MB) from
`https://cdn.kenbunshoku.com/vision/geo/<first 16 hex of the source index's sha256>/`. The
extension pins the manifest's SHA-256 (`geometric.manifestSha256` in `kenbunshoku.config.json`), and
the manifest pins every shard. A folder never changes content: a new index gets a new folder.
The pin in `kenbunshoku.config.json` is the bundled release's index; a release published through
the pointer names its own index (`publish-release --geometric`, below).

```bash
# What would be uploaded, against the live bucket (uploads nothing)
.venv/bin/python opcdn.py publish-geo --env-file .env --dir <packed folder> --expect-sha256 <manifest sha256> --dry-run

# Upload: the shards, each checked by HEAD (size, SHA-256, type, caching), then manifest.json
# only when every shard checks out
.venv/bin/python opcdn.py publish-geo --env-file .env --dir <packed folder> --expect-sha256 <manifest sha256>

# Read it back over HTTPS: bytes, Cache-Control, CORS for an extension origin
.venv/bin/python opcdn.py verify-geo --env-file .env --dir <packed folder> --expect-sha256 <manifest sha256>
```

- The folder name comes from the manifest's `source.sha256`; the run is refused when the
  manifest's own SHA-256 is not `--expect-sha256`, or a shard does not match the manifest.
- Objects: `application/json` (manifest) and `application/octet-stream` (shards),
  `Cache-Control: public, max-age=31536000, immutable`, and the SHA-256 in the object's
  metadata. An object already there with the same bytes and metadata is kept; one with other
  bytes refuses the whole run before anything is uploaded (nothing is ever overwritten). One
  with the same bytes but the wrong Content-Type or Cache-Control is reported and refuses the
  run; `--fix-metadata` then rewrites its metadata in place (a copy onto itself; the bytes never
  change).
- When a shard fails to upload or to check, `manifest.json` is not uploaded: a manifest is never
  live before all its shards are. A re-run uploads what is missing.
- `verify-geo` (and `verify`) fail when the CDN sends `NEL` or `Report-To` headers (step 8).
- The bucket's CORS policy (setup step 4) covers these files too; the extension's worker reads
  them from its own origin.
- **The release B2 index:** folder `vision/geo/cd676903704f456d/`, manifest SHA-256
  `7b9a96f636611e34183b1a845db93846cb92e5d12ad0d273dd14d1e2c60cef19`.

## Releases (`vision/releases/`)

Installs from 0.2.0 run the release the settings file's `release` field names, when it is not the
one bundled in them ([SETTINGS.md](SETTINGS.md), "The release pointer"). A release goes out after
its art and its index, and the pointer moves last:

```bash
# Every check, nothing written: the local seal (the runtime's own loader), the ONNX Runtime of every
# version the pointer reaches (RUNTIMES.json), the index on the CDN bound to the bank, remote state
.venv/bin/python opcdn.py publish-release --env-file .env --release <folder named after its id> \
    --min-version 0.2.0 --geometric <geometric settings file> --geo-manifest-sha256 <manifest sha256> \
    --config live.json --set-pointer --dry-run   # live.json: a fresh copy of the live config.json

# The same without --dry-run: the files, geometric.json, release.json, a live check, then config.json
# Afterwards, at any time: the live pointer, its files' bytes, headers, CORS and index
.venv/bin/python opcdn.py verify-release-live --env-file .env
```

- `OPCDN_EXTENSION_IDS` in `.env`: the store and unpacked extension ids, comma-separated (the
  CORS check asks for each).
- Folders are never overwritten: a changed release is a new id. Another file's bytes under a key
  refuse the whole run before anything is uploaded; `--fix-metadata` rewrites only metadata.
- `--sessions` also starts both ONNX Runtime sessions in Node; it is required when the models
  differ from what installs run.
- `publish --config` refuses a `release` that does not verify live, so a rollback is checked too.
  A rollback passes `--replace-live`, because its `release` block differs from the live one on
  purpose.

## Card pictures in other languages (`l10n/`)

Official pictures from Bandai's card list in another language (French, Japanese and Korean today),
for the cards the extension knows, shown to viewers whose card language it is ([SETTINGS.md](SETTINGS.md),
"Card pictures in the viewer's language"). The maintainer builds a folder with `list.json`
(`{ "<card id>": "<file>" }`) and the pictures it names, each `<official id>.<first 8 hex of its
sha256>.<ext>`. Each catalog printing takes the printing with the same card number when its
artwork is nearly identical, and otherwise the one whose artwork clearly matches best (alternate-art
numbers don't always line up across languages); a printing whose match is uncertain is left off
and keeps its English picture.

```bash
.venv/bin/python opcdn.py publish-l10n --env-file .env --lang fr --dir <folder> --dry-run
.venv/bin/python opcdn.py publish-l10n --env-file .env --lang fr --dir <folder>
```

It uploads the pictures, checks each one, and uploads the list last as `list.<16 hex>.json`; it
never overwrites a file with other bytes. It prints the `localizedArt` entry: put it in a copy of
the live `config.json` and publish that (`publish --config`, which refuses a list that is not live).
Then:

```bash
.venv/bin/python opcdn.py verify-l10n --env-file .env --lang fr
```

A new set adds its pictures the same way: a new list (new name), the new pictures, and the new
`localizedArt` entry. Without that step the set's cards show their English pictures.

## Guards

- Credentials are read only from `OPCDN_*` variables. The run is refused if the account or key
  equals another project's `R2_*` values found in the environment, or if the bucket or public
  base names one of the other projects in the tool's `FORBIDDEN_WORDS` list.
- Every catalog `art` path must be a clean relative path to a jpg/png/webp under `--images`
  (no `..`, no symlink escapes), at most 5 MB, whose bytes match its type, and outside `webp<N>/`
  (the copies' folders).
- `config.json` must pass the SETTINGS.md schema; its `primary` must be on `OPCDN_PUBLIC_BASE`;
  no template may point at those other projects.
- A failed image upload leaves it out of `art/index.json` (a re-run retries it) and blocks
  `config.json`.

`opcdn.py selftest` runs all of this offline with no credentials.
