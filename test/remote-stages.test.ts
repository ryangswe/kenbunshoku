// SPDX-License-Identifier: Apache-2.0
// Dual-tier WebGPU `releases[]` selection, WebGPU capability probing, and remote spatial stage
// resolution for Kenbunshoku on cardvision-browser 0.20.0.

import { createHash } from "node:crypto";
import { describe, expect, it } from "vitest";

import {
  checkRemoteSpatial,
  chosenBeforeFetch,
  clearRuntimeFailure,
  parseSpatialPointer,
  rankPointers,
  readFailures,
  readSkips,
  recordRuntimeFailure,
  spatialFallbackRequest,
} from "../vendor/cardvision-browser/remote-release.js";
import { hasWebGpuPointer, probeWebGpuAvailable, rawPointerFor } from "../src/compute/remote-stages.js";

const sha = (body: string) => createHash("sha256").update(body).digest("hex");

describe("probeWebGpuAvailable", () => {
  it("returns true only when requestAdapter resolves to a non-null adapter", async () => {
    expect(await probeWebGpuAvailable(undefined)).toBe(false);
    expect(await probeWebGpuAvailable({})).toBe(false);
    expect(await probeWebGpuAvailable({ gpu: { requestAdapter: async () => null } })).toBe(false);
    expect(await probeWebGpuAvailable({ gpu: { requestAdapter: async () => Promise.reject(new Error("boom")) } })).toBe(false);
    expect(await probeWebGpuAvailable({ gpu: { requestAdapter: async () => ({ name: "metal" }) } })).toBe(true);
  });

  it("times out cleanly to false when requestAdapter hangs and fails closed on throwing getters", async () => {
    const hung = await probeWebGpuAvailable({ gpu: { requestAdapter: () => new Promise(() => undefined) } }, 20);
    expect(hung).toBe(false);
    const throwingNav = Object.defineProperty({}, "gpu", {
      get() {
        throw new Error("SecurityError: blocked");
      },
    });
    expect(await probeWebGpuAvailable(throwingNav as never)).toBe(false);
    expect(await probeWebGpuAvailable({ gpu: { requestAdapter: () => { throw new Error("sync"); } } })).toBe(false);
  });

  it("detects whether settings declare any requiresWebGpu pointer", () => {
    expect(hasWebGpuPointer({ release: null })).toBe(false);
    expect(hasWebGpuPointer({ release: { requiresWebGpu: true } })).toBe(true);
    expect(hasWebGpuPointer({ releases: [{ id: "a" }, { id: "b", requiresWebGpu: true }] })).toBe(true);
    expect(hasWebGpuPointer({ releases: [{ id: "a", requiresWebGpu: false }] })).toBe(false);
  });
});

describe("dual-tier releases[] pointer & remote spatial resolution", () => {
  const tier1 = {
    id: "1111222233334444",
    path: "vision/releases/1111222233334444/release.json",
    sha256: "1".repeat(64),
    minimumExtensionVersion: "0.9.0",
    requiresWebGpu: true,
    spatial: {
      path: "vision/releases/1111222233334444/spatial.json",
      sha256: "a".repeat(64),
      indexSha256: "b".repeat(64),
    },
  };
  const tier2 = {
    id: "5555666677778888",
    path: "vision/releases/5555666677778888/release.json",
    sha256: "2".repeat(64),
    minimumExtensionVersion: "0.9.1",
    spatial: {
      path: "vision/releases/5555666677778888/spatial.json",
      sha256: "c".repeat(64),
      indexSha256: "d".repeat(64),
    },
  };
  const settings = { releases: [tier2, tier1] };

  it("ranks requiresWebGpu Tier-1 ahead of higher-version WASM Tier-2 when WebGPU is available, and resolves exact cascaded raw pointer", () => {
    const gpuRanked = rankPointers(settings, "0.9.1", { webGpuAvailable: true });
    expect(gpuRanked.map((r) => r.pointer.id)).toEqual([tier1.id, tier2.id]);
    const wasmRanked = rankPointers(settings, "0.9.1", { webGpuAvailable: false });
    expect(wasmRanked.map((r) => r.pointer.id)).toEqual([tier2.id]);

    // When chooseRelease cascades past Tier 1 and selects Tier 2, rawPointerFor returns Tier 2's spatial pointer.
    const cascadedRaw = rawPointerFor(settings, "0.9.1", true, { id: tier2.id, sha256: tier2.sha256 });
    const spField = parseSpatialPointer(cascadedRaw);
    expect(spField).toEqual({ kind: "pointer", spatial: tier2.spatial });
    // With chosen === null, rawPointerFor returns the top-ranked eligible raw pointer.
    expect(rawPointerFor(settings, "0.9.1", true, null)).toBe(tier1);
    expect(rawPointerFor(settings, "0.9.1", false, null)).toBe(tier2);

    // spatialFallbackRequest keeps matching bundled spatial and strips mismatching bundled spatial
    const bundledWithSp = {
      kind: "load" as const,
      releaseUrl: "chrome-extension://x/release/release.json",
      spatialUrl: "chrome-extension://x/data/spatial.json",
      spatialIndexSha256: tier2.spatial.indexSha256,
      spatialLazy: true,
    };
    expect(spatialFallbackRequest(bundledWithSp, spField)).toBe(bundledWithSp);
    expect(spatialFallbackRequest(bundledWithSp, parseSpatialPointer(tier1))).not.toHaveProperty("spatialUrl");
  });

  it("verifies a remote spatial.json pointing to spatial.bin on the settings origin and respects spatial: false", async () => {
    const body = JSON.stringify({ index: { path: "/vision/releases/1111222233334444/spatial.bin" } });
    const pointer = {
      ...tier1,
      spatial: {
        path: "vision/releases/1111222233334444/spatial.json",
        sha256: sha(body),
        indexSha256: "e".repeat(64),
      },
    };
    const field = parseSpatialPointer(pointer);
    const deps = {
      fetch: (async () => new Response(body, { status: 200 })) as unknown as typeof fetch,
      sha256Hex: async (b: ArrayBuffer) => createHash("sha256").update(Buffer.from(b)).digest("hex"),
      settingsUrl: "https://cdn.kenbunshoku.com/config.json",
    };

    const ok = await checkRemoteSpatial(field, true, deps);
    expect(ok).toEqual({
      ok: true,
      url: "https://cdn.kenbunshoku.com/vision/releases/1111222233334444/spatial.json",
      indexSha256: "e".repeat(64),
    });

    const off = await checkRemoteSpatial(field, false, deps);
    expect(off).toEqual({ ok: false, reason: "spatial-setting" });
  });

  it("treats webgpu-required as chosenBeforeFetch and persists consecutive post-preparing runtime failures", async () => {
    expect(chosenBeforeFetch("webgpu-required")).toBe(true);

    const store = new Map<string, unknown>();
    const storage = {
      get: async (key: string) => (store.has(key) ? { [key]: store.get(key) } : {}),
      set: async (items: Record<string, unknown>) => {
        for (const [k, v] of Object.entries(items)) store.set(k, v);
      },
      remove: async (key: string) => {
        store.delete(key);
      },
    };
    const gpuPtr = {
      id: tier1.id,
      path: tier1.path,
      sha256: tier1.sha256,
      minimumExtensionVersion: tier1.minimumExtensionVersion,
      maximumExtensionVersion: null,
      requiresWebGpu: true,
    };

    const first = await recordRuntimeFailure(storage, gpuPtr, "worker crashed");
    expect(first).toEqual({ count: 1, skipped: false });
    expect(await readFailures(storage, Date.now())).toHaveLength(1);
    expect(await readSkips(storage, Date.now())).toHaveLength(0);

    // A clean load clears the persisted failure counter.
    await clearRuntimeFailure(storage, gpuPtr);
    expect(await readFailures(storage, Date.now())).toHaveLength(0);

    // Two consecutive post-preparing failures on a requiresWebGpu pointer promote it to the skip-list.
    expect(await recordRuntimeFailure(storage, gpuPtr, "worker crashed")).toEqual({ count: 1, skipped: false });
    expect(await recordRuntimeFailure(storage, gpuPtr, "worker crashed")).toEqual({ count: 2, skipped: true });
    expect(await readSkips(storage, Date.now())).toHaveLength(1);
  });
});
