// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";

import { createPrefetcher, type PrefetchAnalysis } from "../src/compute/prefetch.js";
import { PREFETCH_CONCURRENCY, PREFETCH_FAILURE_LIMIT, PREFETCH_PAGE_LIMIT } from "../src/constants.js";
import { firstPictureUrl, PICTURE_REQUEST, resolveCardImage, SourceHealth } from "../src/images/chain.js";
import type { LocalizedPictures } from "../src/l10n/list.js";
import type { Settings } from "../src/settings/schema.js";
import type { CardRef } from "../src/settings/templates.js";

const settings = (over: Partial<Settings> = {}): Settings => ({
  schemaVersion: 1,
  updatedAt: "2026-12-07T00:00:00Z",
  namesOnly: false,
  primary: { id: "cdn", template: "https://cdn.example/art/webp1/{art}.webp" },
  fallbacks: [{ id: "cdn-original", template: "https://cdn.example/art/{art}" }],
  update: null,
  geometric: true,
  ...over,
});

const french: LocalizedPictures = {
  lang: "fr",
  listSha256: "0".repeat(64),
  source: { id: "l10n-fr", template: "https://cdn.example/l10n/fr/{sourceFile}" },
  files: { "OP01-001": "OP01-001.abcd1234.png" },
};

const card = (id: string): CardRef => ({ id, art: `${id}.png` });
const analysis = (...ids: Array<string | null>): PrefetchAnalysis => ({ hover: { cards: ids.map((cardId) => ({ cardId })) } });

/** A fetch that answers when told to, and records each request. */
function controlledFetch() {
  const calls: Array<{ url: string; init: RequestInit | undefined; response?: Response; answer: (status?: number) => void; fail: () => void }> = [];
  const fn = ((input: RequestInfo | URL, init?: RequestInit) =>
    new Promise<Response>((resolve, reject) => {
      const call: (typeof calls)[number] = {
        url: String(input),
        init,
        answer: (status = 200) => {
          call.response = new Response("x", { status });
          resolve(call.response);
        },
        fail: () => reject(new TypeError("Failed to fetch")),
      };
      init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      calls.push(call);
    })) as typeof fetch;
  return { fn, calls };
}

const settle = () => new Promise((r) => setTimeout(r, 0));

function setup(opts: { known?: (id: string) => CardRef | null; timeoutMs?: number } = {}) {
  const f = controlledFetch();
  const p = createPrefetcher({ fetch: f.fn, cardFor: opts.known ?? card, ...(opts.timeoutMs !== undefined ? { timeoutMs: opts.timeoutMs } : {}) });
  return { p, calls: f.calls };
}

describe("picture prefetch", () => {
  it("asks for the recognized cards' first pictures with the tooltip's own request, two at a time", async () => {
    const { p, calls } = setup();
    p.setPictures(settings(), null);
    p.onAnalysis(analysis("OP01-001", "OP01-002", "OP01-003"));
    expect(calls.map((c) => c.url)).toEqual(["https://cdn.example/art/webp1/OP01-001.png.webp", "https://cdn.example/art/webp1/OP01-002.png.webp"]);
    expect(calls.length).toBe(PREFETCH_CONCURRENCY);
    for (const key of Object.keys(PICTURE_REQUEST) as Array<keyof RequestInit>) expect(calls[0]!.init?.[key]).toEqual(PICTURE_REQUEST[key]);
    expect(calls[0]!.init?.signal).toBeInstanceOf(AbortSignal);
    calls[0]!.answer();
    await settle();
    // The body is read in full, so that the browser keeps the picture in its cache.
    expect(calls[0]!.response?.bodyUsed).toBe(true);
    expect(calls.map((c) => c.url)[2]).toBe("https://cdn.example/art/webp1/OP01-003.png.webp");
  });

  it("asks for each picture once per page", async () => {
    const { p, calls } = setup();
    p.setPictures(settings(), null);
    p.onAnalysis(analysis("OP01-001", "OP01-001"));
    calls[0]!.answer();
    await settle();
    p.onAnalysis(analysis("OP01-001"));
    p.setPictures(settings({ updatedAt: "2026-12-08T00:00:00Z" }), null);
    p.onAnalysis(analysis("OP01-001"));
    await settle();
    expect(calls.length).toBe(1);
  });

  it("keeps only the newest analysis's cards waiting", async () => {
    const { p, calls } = setup();
    p.setPictures(settings(), null);
    p.onAnalysis(analysis("A", "B", "C", "D"));
    p.onAnalysis(analysis("E"));
    calls[0]!.answer();
    calls[1]!.answer();
    await settle();
    expect(calls.map((c) => c.url)).toEqual(["A", "B", "E"].map((id) => `https://cdn.example/art/webp1/${id}.png.webp`));
    expect(p.stats().queued).toBe(0);
  });

  it("prefers the picture in the viewer's language when the list has the card", () => {
    const { p, calls } = setup();
    p.setPictures(settings(), french);
    p.onAnalysis(analysis("OP01-001", "OP01-002"));
    expect(calls.map((c) => c.url)).toEqual(["https://cdn.example/l10n/fr/OP01-001.abcd1234.png", "https://cdn.example/art/webp1/OP01-002.png.webp"]);
  });

  it("asks for nothing before the settings are known or with names only", () => {
    const before = setup();
    before.p.onAnalysis(analysis("OP01-001"));
    expect(before.calls).toEqual([]);
    const namesOnly = setup();
    namesOnly.p.setPictures(settings({ namesOnly: true }), french);
    namesOnly.p.onAnalysis(analysis("OP01-001"));
    expect(namesOnly.calls).toEqual([]);
  });

  it("asks for nothing ahead of time when a source that needs the bundled {sourceFile} map comes first", () => {
    const { p, calls } = setup();
    p.setPictures(settings({ primary: null, fallbacks: [{ id: "optcgapi", template: "https://optcgapi.example/{sourceFile}" }, { id: "cdn-original", template: "https://cdn.example/art/{art}" }] }), null);
    p.onAnalysis(analysis("OP01-001"));
    expect(calls).toEqual([]);
  });

  it("still asks for the primary when the {sourceFile} source is only a later fallback", () => {
    const { p, calls } = setup();
    p.setPictures(settings({ fallbacks: [{ id: "optcgapi", template: "https://optcgapi.example/{sourceFile}" }] }), french);
    p.onAnalysis(analysis("OP01-001", "OP01-002"));
    expect(calls.map((c) => c.url)).toEqual(["https://cdn.example/l10n/fr/OP01-001.abcd1234.png", "https://cdn.example/art/webp1/OP01-002.png.webp"]);
  });

  it("clears the waiting cards when the settings are read again", async () => {
    const { p, calls } = setup();
    p.setPictures(settings(), null);
    p.onAnalysis(analysis("A", "B", "C"));
    p.setPictures(settings(), null);
    calls[0]!.answer();
    calls[1]!.answer();
    await settle();
    expect(calls.length).toBe(2);
  });

  it("starts the failure count again after a success", async () => {
    const { p, calls } = setup();
    p.setPictures(settings(), null);
    const step = async (id: string, ok: boolean) => {
      p.onAnalysis(analysis(id));
      const call = calls[calls.length - 1]!;
      if (ok) call.answer();
      else call.fail();
      await settle();
    };
    for (let i = 0; i < PREFETCH_FAILURE_LIMIT - 1; i++) await step(`F${i}`, false);
    await step("ok", true);
    for (let i = 0; i < PREFETCH_FAILURE_LIMIT - 1; i++) await step(`G${i}`, false);
    p.onAnalysis(analysis("still"));
    expect(calls[calls.length - 1]!.url).toBe("https://cdn.example/art/webp1/still.png.webp");
  });

  it("skips reused analyses, unrecognized boxes, unknown cards and cards without art", () => {
    const { p, calls } = setup({ known: (id) => (id === "known" ? card(id) : id === "no-art" ? { id, art: null } : null) });
    p.setPictures(settings(), null);
    p.onAnalysis({ ...analysis("known"), reused: true });
    expect(calls).toEqual([]);
    p.onAnalysis(analysis(null, "unknown", "no-art", "known"));
    expect(calls.map((c) => c.url)).toEqual(["https://cdn.example/art/webp1/known.png.webp"]);
  });

  it(`stops after ${PREFETCH_FAILURE_LIMIT} failures in a row until fresh settings arrive`, async () => {
    const { p, calls } = setup();
    p.setPictures(settings(), null);
    for (let i = 0; i < PREFETCH_FAILURE_LIMIT; i++) {
      p.onAnalysis(analysis(`F${i}`));
      if (i % 2 === 0) calls[i]!.fail();
      else calls[i]!.answer(404);
      await settle();
    }
    p.onAnalysis(analysis("next"));
    expect(calls.length).toBe(PREFETCH_FAILURE_LIMIT);
    expect(p.stats().failed).toBe(PREFETCH_FAILURE_LIMIT);
    p.setPictures(settings(), null);
    p.onAnalysis(analysis("next"));
    expect(calls.length).toBe(PREFETCH_FAILURE_LIMIT + 1);
  });

  it(`asks for at most ${PREFETCH_PAGE_LIMIT} pictures per page`, async () => {
    const { p, calls } = setup();
    p.setPictures(settings(), null);
    for (let i = 0; i < PREFETCH_PAGE_LIMIT + 10; i++) {
      p.onAnalysis(analysis(`C${i}`));
      calls[calls.length - 1]?.answer();
      await settle();
    }
    expect(calls.length).toBe(PREFETCH_PAGE_LIMIT);
    expect(p.stats().requested).toBe(PREFETCH_PAGE_LIMIT);
  });

  it("gives up on a picture that does not arrive in time, counts it as a failure and frees its place", async () => {
    const { p, calls } = setup({ timeoutMs: 5 });
    p.setPictures(settings(), null);
    p.onAnalysis(analysis("slow1", "slow2", "next"));
    expect(calls.length).toBe(PREFETCH_CONCURRENCY);
    await new Promise((r) => setTimeout(r, 30));
    // Both slow pictures were given up on, which let the third start; it timed out as well.
    expect(calls.map((c) => c.url)).toEqual(["slow1", "slow2", "next"].map((id) => `https://cdn.example/art/webp1/${id}.png.webp`));
    expect(calls.every((c) => c.init?.signal?.aborted)).toBe(true);
    expect(p.stats().failed).toBe(3);
  });
});

describe("firstPictureUrl", () => {
  it("is the address the picture chain tries first", async () => {
    const cases: Array<[CardRef, Settings, LocalizedPictures | null]> = [
      [card("OP01-001"), settings(), null],
      [card("OP01-001"), settings(), french],
      [card("OP01-002"), settings(), french],
      [card("OP01-002"), settings({ primary: null }), null],
      [{ id: "X", art: null }, settings(), null],
      [card("OP01-002"), settings({ primary: null, fallbacks: [{ id: "optcgapi", template: "https://optcgapi.example/{sourceFile}" }] }), null],
    ];
    const maps = { optcgapi: { "OP01-002": "OP01-002.png" } };
    for (const [c, s, l] of cases) {
      for (const m of [{}, maps]) {
        const tried: string[] = [];
        await resolveCardImage(c, s, m, new SourceHealth(), async (url) => {
          tried.push(url);
          throw new Error("no");
        }, l);
        expect(firstPictureUrl(c, s, m, l)).toBe(tried[0] ?? null);
      }
    }
    expect(firstPictureUrl(card("OP01-001"), settings({ namesOnly: true }), {}, french)).toBeNull();
    // Told to stop at a source whose map it lacks, it gives null there, and the map's holder agrees
    // on every address it does give.
    const mapFirst = settings({ primary: null, fallbacks: [{ id: "optcgapi", template: "https://optcgapi.example/{sourceFile}" }, { id: "cdn-original", template: "https://cdn.example/art/{art}" }] });
    expect(firstPictureUrl(card("OP01-002"), mapFirst, {}, null, true)).toBeNull();
    expect(firstPictureUrl(card("OP01-002"), mapFirst, {}, null)).toBe("https://cdn.example/art/OP01-002.png");
    for (const [c, s, l] of cases) {
      const stopped = firstPictureUrl(c, s, {}, l, true);
      if (stopped !== null) expect(firstPictureUrl(c, s, maps, l)).toBe(stopped);
    }
  });
});
