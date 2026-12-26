// SPDX-License-Identifier: Apache-2.0
// The settings publish script's checks: which fields change, where the update notice points, and
// when its GitHub release is not ready for zip installs.

import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

// @ts-expect-error plain JavaScript build scripts
import { changedFields, fetchText, noticeRelease, releaseProblem, releaseProblems } from "../scripts/publish-settings.mjs";

const config = JSON.parse(readFileSync(new URL("../cdn/config.json", import.meta.url), "utf-8")) as Record<string, unknown>;

describe("changedFields", () => {
  it("names the top-level fields that differ", () => {
    const live = { ...config, update: { latest: "0.6.1", url: "https://github.com/ryangswe/kenbunshoku/releases/tag/v0.6.1" } };
    expect(changedFields(live, config)).toEqual(["update"]);
  });

  it("names a field that only one side has", () => {
    expect(changedFields({ a: 1 }, { a: 1, b: 2 })).toEqual(["b"]);
  });

  it("is empty for the same content", () => {
    expect(changedFields(config, JSON.parse(JSON.stringify(config)))).toEqual([]);
  });
});

describe("releaseProblem", () => {
  it("is null when both name the same release", () => {
    expect(releaseProblem(config, JSON.parse(JSON.stringify(config)))).toBeNull();
  });

  it("is null when only other fields differ", () => {
    const live = { ...config, update: { latest: "0.0.1", url: "https://github.com/ryangswe/kenbunshoku/releases/tag/v0.0.1" } };
    expect(releaseProblem(live, config)).toBeNull();
  });

  it("names both releases when main's copy is behind the live pointer", () => {
    const live = { ...config, release: { ...(config.release as object), id: "ffffffffffffffff" } };
    const problem = releaseProblem(live, config);
    expect(problem).toContain("names release " + (config.release as { id: string }).id);
    expect(problem).toContain("the live settings file names ffffffffffffffff");
  });

  it("says a different release block when both name the same release", () => {
    const live = { ...config, release: { ...(config.release as object), sha256: "0".repeat(64) } };
    expect(releaseProblem(live, config)).toContain("differs from the live one (both name release");
  });

  it("stops a copy that has no release block when the live file has one, and the reverse", () => {
    const { release: _release, ...bare } = config;
    expect(releaseProblem(config, bare)).toContain("names release none");
    expect(releaseProblem(bare, config)).toContain("the live settings file names none");
  });

  it("stops when the live file carries releases[] and local drops, adds, or alters it", () => {
    const ptr = {
      id: "0123456789abcdef",
      path: "vision/releases/0123456789abcdef/release.json",
      sha256: "a".repeat(64),
      minimumExtensionVersion: "0.9.0",
    };
    const other = {
      id: "fedcba9876543210",
      path: "vision/releases/fedcba9876543210/release.json",
      sha256: "b".repeat(64),
      minimumExtensionVersion: "0.9.0",
    };
    const withReleases = { ...config, releases: [ptr] };
    expect(releaseProblem(withReleases, JSON.parse(JSON.stringify(withReleases)))).toBeNull();
    expect(releaseProblem({ ...withReleases, update: { latest: "0.0.1", url: "https://github.com/ryangswe/kenbunshoku/releases/tag/v0.0.1" } }, withReleases)).toBeNull();
    expect(releaseProblem(withReleases, config)).toContain("releases block is none, but the live settings file has [0123456789abcdef]");
    expect(releaseProblem(config, withReleases)).toContain("releases block is [0123456789abcdef], but the live settings file has none");
    expect(releaseProblem(withReleases, { ...config, releases: [other] })).toContain("[fedcba9876543210], but the live settings file has [0123456789abcdef]");
    expect(releaseProblem(withReleases, { ...config, releases: [{ ...ptr, sha256: "0".repeat(64) }] })).toContain(
      "releases block differs from the live one (both name [0123456789abcdef])",
    );
    expect(releaseProblem(withReleases, { ...config, releases: [] })).toContain("releases block is [], but the live settings file has [0123456789abcdef]");
    const bothDiff = releaseProblem(
      { ...config, release: { ...(config.release as object), id: "1111111111111111" }, releases: [ptr] },
      config,
    );
    expect(bothDiff).toContain("the live settings file names 1111111111111111");
    expect(bothDiff).toContain("releases block is none, but the live settings file has [0123456789abcdef]");
  });

  it("does not compare with a live file that is not JSON", () => {
    expect(releaseProblem(null, config)).toBeNull();
  });
});

describe("noticeRelease", () => {
  it("reads the repository, tag and zip from this repository's settings file", () => {
    const want = noticeRelease(config, "kenbunshoku");
    const latest = (config.update as { latest: string }).latest;
    expect(want).toEqual({ repo: "ryangswe/kenbunshoku", tag: `v${latest}`, zip: `kenbunshoku-${latest}.zip` });
  });

  it("is null without a notice, or for an address that is not a GitHub release", () => {
    expect(noticeRelease({}, "kenbunshoku")).toBeNull();
    expect(noticeRelease({ update: { latest: "1.0.0", url: "https://example.org/v1.0.0" } }, "kenbunshoku")).toBeNull();
  });
});

describe("releaseProblems", () => {
  const want = { repo: "ryangswe/kenbunshoku", tag: "v1.0.0", zip: "kenbunshoku-1.0.0.zip" };

  it("passes a published release that has the zip", () => {
    expect(releaseProblems(200, { draft: false, assets: [{ name: "SHA256SUMS" }, { name: "kenbunshoku-1.0.0.zip" }] }, want)).toEqual([]);
  });

  it("stops for a release that does not exist yet", () => {
    expect(releaseProblems(404, null, want)[0]).toMatch(/no GitHub release for v1\.0\.0/);
  });

  it("stops for a draft, and for a release whose zip is not attached yet", () => {
    const found = releaseProblems(200, { draft: true, assets: [{ name: "SHA256SUMS" }] }, want);
    expect(found).toHaveLength(2);
    expect(found[0]).toMatch(/draft/);
    expect(found[1]).toMatch(/no kenbunshoku-1\.0\.0\.zip/);
  });

  it("stops when the API cannot be read", () => {
    expect(releaseProblems(403, null, want)[0]).toMatch(/answered 403/);
  });
});

describe("fetchText", () => {
  // A fake fetch whose answer (or body) never comes; like the real one, it gives up when the signal aborts.
  const never = (signal: AbortSignal) =>
    new Promise<never>((_, reject) => signal.addEventListener("abort", () => reject(signal.reason)));

  it("reads the status and the whole body", async () => {
    const fake = async () => ({ status: 200, ok: true, text: async () => "{}" });
    await expect(fetchText("https://example.org", {}, fake as unknown as typeof fetch)).resolves.toEqual({ status: 200, ok: true, text: "{}" });
  });

  it("gives up when no answer comes in time", async () => {
    const fake = (_url: string, init: RequestInit) => never(init.signal!);
    await expect(fetchText("https://example.org", {}, fake as unknown as typeof fetch, 20)).rejects.toThrow("no answer within 0.02 s");
  });

  it("gives up when the body stalls after the answer", async () => {
    const fake = async (_url: string, init: RequestInit) => ({ status: 200, ok: true, text: () => never(init.signal!) });
    await expect(fetchText("https://example.org", {}, fake as unknown as typeof fetch, 20)).rejects.toThrow("no answer within 0.02 s");
  });

  it("names a network failure by its code", async () => {
    const fake = async () => {
      throw Object.assign(new TypeError("fetch failed"), { cause: { code: "ENOTFOUND" } });
    };
    await expect(fetchText("https://example.org", {}, fake as unknown as typeof fetch)).rejects.toThrow("ENOTFOUND");
  });
});
