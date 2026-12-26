// SPDX-License-Identifier: Apache-2.0
// The background: it fetches the settings file at start-up, and again when a page of the
// extension asks and the last attempt is an hour old or more (settings/core.ts, the toolkit's
// settings core). It makes no other request, and none at all when the build has no settings
// address (kenbunshoku.config.json settingsUrl null). When the extension is installed or updated,
// it removes the stored entries of features that are gone (src/shared/retired.ts).

import type { RefreshOutcome } from "../../vendor/cardvision-browser/host-settings.js";
import { settingsCore } from "../settings/core.js";
import { removeRetired } from "../shared/retired.js";

/** Coalesce overlapping refreshes onto one in-flight call so concurrent triggers (e.g. restored
 *  tabs, multiple tooltip frames, or startup alongside `settings:refresh`) cannot race past
 *  `settings.lastAttemptAt` and fetch or write `settings.lastGood` more than once. A forced call
 *  that overlaps an unforced call follows up only if the unforced call was rate-limited (`skipped`). */
export function createRefresher(run: (force: boolean) => Promise<RefreshOutcome>): (force: boolean) => Promise<void> {
  let inFlight: { promise: Promise<RefreshOutcome | undefined>; force: boolean } | null = null;
  const refresh = (force: boolean): Promise<void> => {
    if (inFlight) {
      const current = inFlight;
      if (!force || current.force) return current.promise.then(() => undefined);
      return current.promise.then((outcome) => (outcome?.kind === "skipped" ? refresh(true) : undefined));
    }
    let pending: Promise<RefreshOutcome | undefined>;
    try {
      pending = run(force);
    } catch {
      pending = Promise.resolve(undefined);
    }
    const promise: Promise<RefreshOutcome | undefined> = pending
      .catch(() => undefined)
      .finally(() => {
        if (inFlight?.promise === promise) inFlight = null;
      });
    inFlight = { promise, force };
    return promise.then(() => undefined);
  };
  return refresh;
}

if (typeof chrome !== "undefined" && chrome.runtime && chrome.storage?.local) {
  const settings = settingsCore(chrome.storage.local);
  const refresh = createRefresher((force) => settings.refresh({ fetch: (...args) => fetch(...args), now: () => Date.now(), force }));

  chrome.runtime.onInstalled.addListener(() => {
    void removeRetired(chrome.storage.local as never).catch(() => undefined);
    void refresh(true);
  });
  chrome.runtime.onStartup.addListener(() => void refresh(true));

  chrome.runtime.onMessage.addListener((message: unknown, sender, sendResponse) => {
    // Only the extension's own pages and frames ask.
    if (sender.id !== chrome.runtime.id) return false;
    if (typeof message !== "object" || message === null || (message as { kind?: unknown }).kind !== "settings:refresh") return false;
    void refresh(false).then(() => sendResponse({ ok: true }));
    return true;
  });
}
