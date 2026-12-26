// SPDX-License-Identifier: Apache-2.0
// The background worker's settings refresh coalescing: concurrent refresh requests (restored tabs,
// multiple tooltip frames, or startup alongside settings:refresh) must share one in-flight fetch
// rather than racing past settings.lastAttemptAt and issuing duplicate fetches/writes.

import { afterEach, describe, expect, it, vi } from "vitest";

import DEFAULT_CONFIG from "../cdn/config.json";
import { createRefresher } from "../src/background/index.js";
import { SETTINGS_URL } from "../src/constants.js";
import { LAST_ATTEMPT_KEY, LAST_GOOD_KEY, type RefreshOutcome, SETTINGS_REFRESH_MS } from "../vendor/cardvision-browser/host-settings.js";

const origChrome = (globalThis as { chrome?: unknown }).chrome;
const origFetch = globalThis.fetch;

afterEach(() => {
  vi.useRealTimers();
  vi.resetModules();
  if (origChrome === undefined) delete (globalThis as { chrome?: unknown }).chrome;
  else (globalThis as { chrome?: unknown }).chrome = origChrome;
  globalThis.fetch = origFetch;
});

/** Deferred promise for deterministic overlap across async storage and network hops. */
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

/** Load src/background/index.ts with mocked chrome listeners, async storage and controlled fetch. */
async function bootBackground(options: {
  initialStorage?: Record<string, unknown>;
  fetchImpl: typeof fetch;
}) {
  const data: Record<string, unknown> = structuredClone(options.initialStorage ?? {});
  const writes: Array<Record<string, unknown>> = [];
  const onInstalled: Array<() => void> = [];
  const onStartup: Array<() => void> = [];
  const onMessage: Array<
    (message: unknown, sender: { id?: string }, sendResponse: (response: unknown) => void) => boolean | undefined
  > = [];

  const storageLocal = {
    async get(keys: string | string[]) {
      // Yield a tick so overlapping callers actually race on async chrome.storage.local.get.
      await new Promise((r) => setTimeout(r, 0));
      const out: Record<string, unknown> = {};
      for (const k of Array.isArray(keys) ? keys : [keys]) if (k in data) out[k] = structuredClone(data[k]);
      return out;
    },
    async set(items: Record<string, unknown>) {
      await new Promise((r) => setTimeout(r, 0));
      writes.push(structuredClone(items));
      Object.assign(data, structuredClone(items));
    },
    async remove(keys: string | string[]) {
      for (const k of Array.isArray(keys) ? keys : [keys]) delete data[k];
    },
  };

  (globalThis as { chrome?: unknown }).chrome = {
    runtime: {
      id: "test-extension-id",
      onInstalled: { addListener: (fn: () => void) => onInstalled.push(fn) },
      onStartup: { addListener: (fn: () => void) => onStartup.push(fn) },
      onMessage: { addListener: (fn: (m: unknown, s: { id?: string }, r: (v: unknown) => void) => boolean | undefined) => onMessage.push(fn) },
    },
    storage: { local: storageLocal },
  };
  globalThis.fetch = options.fetchImpl;

  vi.resetModules();
  await import("../src/background/index.js");

  const sendRefresh = (senderId = "test-extension-id", message: unknown = { kind: "settings:refresh" }) => {
    let handled = false;
    const response = new Promise<unknown>((resolve) => {
      for (const fn of onMessage) {
        const ret = fn(message, { id: senderId }, resolve);
        if (ret === true) handled = true;
      }
      if (!handled) resolve(null);
    });
    return { handled, response };
  };

  return { data, writes, onInstalled, onStartup, sendRefresh };
}

describe.runIf(SETTINGS_URL !== null)("background settings:refresh coalescing", () => {
  it("coalesces concurrent settings:refresh messages into a single fetch and storage write", async () => {
    const gate = deferred<Response>();
    let fetches = 0;
    const bg = await bootBackground({
      fetchImpl: (async () => {
        fetches += 1;
        return gate.promise;
      }) as typeof fetch,
    });

    const calls = Array.from({ length: 5 }, () => bg.sendRefresh());
    expect(calls.every((c) => c.handled)).toBe(true);

    // Let all async storage.get calls run before resolving the single fetch.
    await new Promise((r) => setTimeout(r, 20));
    expect(fetches).toBe(1);

    gate.resolve(new Response(JSON.stringify(DEFAULT_CONFIG), { status: 200 }));
    const responses = await Promise.all(calls.map((c) => c.response));
    expect(responses).toEqual(Array(5).fill({ ok: true }));
    expect(fetches).toBe(1);
    expect(bg.writes.filter((w) => LAST_GOOD_KEY in w)).toHaveLength(1);
    expect(bg.writes.filter((w) => LAST_ATTEMPT_KEY in w)).toHaveLength(1);

    // A follow-up refresh within the hour does not fetch again.
    const next = bg.sendRefresh();
    await expect(next.response).resolves.toEqual({ ok: true });
    expect(fetches).toBe(1);
  });

  it("coalesces overlapping onStartup, onInstalled and settings:refresh into one fetch", async () => {
    const gate = deferred<Response>();
    let fetches = 0;
    const bg = await bootBackground({
      fetchImpl: (async () => {
        fetches += 1;
        return gate.promise;
      }) as typeof fetch,
    });

    bg.onInstalled.forEach((fn) => fn());
    bg.onStartup.forEach((fn) => fn());
    const msg = bg.sendRefresh();

    await new Promise((r) => setTimeout(r, 20));
    expect(fetches).toBe(1);

    gate.resolve(new Response(JSON.stringify(DEFAULT_CONFIG), { status: 200 }));
    await expect(msg.response).resolves.toEqual({ ok: true });
    expect(fetches).toBe(1);
    expect(bg.writes.filter((w) => LAST_GOOD_KEY in w)).toHaveLength(1);
  });

  it("still runs a forced startup refresh if an overlapping unforced refresh is rate-limited", async () => {
    let fetches = 0;
    const now = Date.now();
    const bg = await bootBackground({
      initialStorage: { [LAST_ATTEMPT_KEY]: now - 1000 },
      fetchImpl: (async () => {
        fetches += 1;
        return new Response(JSON.stringify(DEFAULT_CONFIG), { status: 200 });
      }) as typeof fetch,
    });

    // Unforced refresh starts first (will read LAST_ATTEMPT_KEY and skip); startup arrives concurrently.
    const msg = bg.sendRefresh();
    bg.onStartup.forEach((fn) => fn());

    await expect(msg.response).resolves.toEqual({ ok: true });
    // Wait for the follow-up forced startup refresh to finish.
    await new Promise((r) => setTimeout(r, 30));
    expect(fetches).toBe(1);
    expect(bg.writes.filter((w) => LAST_GOOD_KEY in w)).toHaveLength(1);
  });

  it("fetches again once an hour has elapsed after a completed refresh", async () => {
    let fetches = 0;
    const bg = await bootBackground({
      fetchImpl: (async () => {
        fetches += 1;
        return new Response(JSON.stringify(DEFAULT_CONFIG), { status: 200 });
      }) as typeof fetch,
    });

    await expect(bg.sendRefresh().response).resolves.toEqual({ ok: true });
    expect(fetches).toBe(1);

    // Simulate an hour having passed since lastAttemptAt.
    bg.data[LAST_ATTEMPT_KEY] = Date.now() - SETTINGS_REFRESH_MS - 1;
    await expect(bg.sendRefresh().response).resolves.toEqual({ ok: true });
    expect(fetches).toBe(2);
  });

  it("ignores messages from other senders or with unknown kinds", async () => {
    let fetches = 0;
    const bg = await bootBackground({
      fetchImpl: (async () => {
        fetches += 1;
        return new Response(JSON.stringify(DEFAULT_CONFIG), { status: 200 });
      }) as typeof fetch,
    });

    expect(bg.sendRefresh("other-extension-id").handled).toBe(false);
    expect(bg.sendRefresh("test-extension-id", { kind: "other" }).handled).toBe(false);
    expect(bg.sendRefresh("test-extension-id", null).handled).toBe(false);
    await new Promise((r) => setTimeout(r, 10));
    expect(fetches).toBe(0);
  });
});

describe("createRefresher", () => {
  it("coalesces overlapping unforced calls and clears in-flight state once settled", async () => {
    const first = deferred<RefreshOutcome>();
    const second = deferred<RefreshOutcome>();
    const calls: boolean[] = [];
    const refresh = createRefresher((force) => {
      calls.push(force);
      return calls.length === 1 ? first.promise : second.promise;
    });

    const p1 = refresh(false);
    const p2 = refresh(false);
    const p3 = refresh(false);
    expect(calls).toEqual([false]);

    first.resolve({ kind: "updated", problems: [] });
    await Promise.all([p1, p2, p3]);

    const p4 = refresh(false);
    expect(calls).toEqual([false, false]);
    second.resolve({ kind: "skipped" });
    await p4;
  });

  it("runs a single forced follow-up when multiple forced calls overlap a skipped unforced call", async () => {
    const unforced = deferred<RefreshOutcome>();
    const forced = deferred<RefreshOutcome>();
    const calls: boolean[] = [];
    const refresh = createRefresher((force) => {
      calls.push(force);
      return force ? forced.promise : unforced.promise;
    });

    const p1 = refresh(false);
    const p2 = refresh(true);
    const p3 = refresh(true);
    expect(calls).toEqual([false]);

    unforced.resolve({ kind: "skipped" });
    await p1;
    await Promise.resolve();
    expect(calls).toEqual([false, true]);

    forced.resolve({ kind: "updated", problems: [] });
    await Promise.all([p2, p3]);
    expect(calls).toEqual([false, true]);
  });

  it("does not double-fetch when a forced call overlaps an unforced call that actually fetched", async () => {
    const gate = deferred<RefreshOutcome>();
    const calls: boolean[] = [];
    const refresh = createRefresher((force) => {
      calls.push(force);
      return gate.promise;
    });

    const p1 = refresh(false);
    const p2 = refresh(true);
    gate.resolve({ kind: "updated", problems: [] });
    await Promise.all([p1, p2]);
    expect(calls).toEqual([false]);
  });

  it("recovers cleanly from rejected promises and synchronous throws", async () => {
    let n = 0;
    const refresh = createRefresher(() => {
      n += 1;
      if (n === 1) return Promise.reject(new Error("storage failed"));
      if (n === 2) throw new Error("sync boom");
      return Promise.resolve({ kind: "updated", problems: [] });
    });

    await expect(refresh(false)).resolves.toBeUndefined();
    await expect(refresh(false)).resolves.toBeUndefined();
    await expect(refresh(false)).resolves.toBeUndefined();
    expect(n).toBe(3);
  });
});
