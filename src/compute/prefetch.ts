// SPDX-License-Identifier: Apache-2.0
// Picture prefetch: the compute frame asks for the pictures of the cards it recognizes in the
// video, so that the tooltip shows a card's picture at once when the pointer reaches it.
//
// After each new analysis (not a reused one), the cards of its hover layer that have a picture are
// queued, and a newer analysis replaces the queue, so a card no longer recognized is dropped from
// it. Each picture is requested once in this frame's life, two at a time, at most
// PREFETCH_PAGE_LIMIT in all. The count lives in this frame, so it starts again whenever the
// frame is made again (card hovers starting again, a "Keep the card" change, each embedded
// player), as PRIVACY.md says. The
// address is the one the tooltip tries first (images/chain.ts `firstPictureUrl`: the picture in
// the viewer's language when the settings offer one for the card, else the primary), and the
// request is the tooltip's own (`PICTURE_REQUEST`). Both frames are extension pages in the same
// tab, so they share the browser's HTTP cache, and the tooltip's request is answered from it. The
// body is read and dropped: nothing is kept here.
//
// Nothing is requested with `namesOnly` on, before the settings are known, or after
// PREFETCH_FAILURE_LIMIT failures in a row, until fresh settings arrive. Analyses run only around
// the viewer's pointer activity over the video (PRIVACY.md), so prefetch does too.
//
// The bundled `{sourceFile}` maps are deliberately not loaded here. A source that needs them
// (optcgapi.com today) is never asked ahead of time: it is the tooltip's fallback, used only when
// the card server fails, and PRIVACY.md says so. When such a source comes before every other one
// that can be filled for a card, as in an emergency settings file with no primary, nothing is
// prefetched for that card, since the tooltip may try that source first.

import { IMAGE_TIMEOUT_MS, PREFETCH_CONCURRENCY, PREFETCH_FAILURE_LIMIT, PREFETCH_PAGE_LIMIT } from "../constants.js";
import { firstPictureUrl, PICTURE_REQUEST } from "../images/chain.js";
import type { LocalizedPictures } from "../l10n/list.js";
import type { Settings } from "../settings/schema.js";
import type { CardRef } from "../settings/templates.js";

/** The part of an analysis read here (the toolkit's FrameAnalysis). */
export interface PrefetchAnalysis {
  hover: { cards: ReadonlyArray<{ cardId: string | null }> };
  reused?: true;
}

export interface PrefetchDeps {
  fetch: typeof fetch;
  /** The card for an id under the release in effect; null when it is not known (yet). */
  cardFor(cardId: string): CardRef | null;
  timeoutMs?: number;
}

export interface Prefetcher {
  /** Hand to the hover host's `observe.onAnalysis` (compute.ts). */
  onAnalysis(analysis: PrefetchAnalysis): void;
  /** The settings and the viewer's language's pictures in effect (every read, changed or not).
   *  Clears the queue and the failure count; addresses already asked for are not asked again. */
  setPictures(settings: Settings, localized: LocalizedPictures | null): void;
  /** For dev builds: how many pictures were asked for, and how many failed. */
  stats(): { requested: number; failed: number; queued: number };
}

export function createPrefetcher(deps: PrefetchDeps): Prefetcher {
  const timeoutMs = deps.timeoutMs ?? IMAGE_TIMEOUT_MS;
  let settings: Settings | null = null;
  let localized: LocalizedPictures | null = null;
  /** Addresses asked for in this page, whatever the outcome. */
  const asked = new Set<string>();
  let queue: string[] = [];
  let running = 0;
  let failuresInRow = 0;
  let failed = 0;

  const blocked = (): boolean =>
    settings === null || settings.namesOnly || failuresInRow >= PREFETCH_FAILURE_LIMIT || asked.size >= PREFETCH_PAGE_LIMIT;

  const request = async (url: string): Promise<void> => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await deps.fetch(url, { ...PICTURE_REQUEST, signal: controller.signal });
      // The body must be read in full for the browser to keep it in its cache.
      await response.arrayBuffer();
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      failuresInRow = 0;
    } catch {
      failuresInRow += 1;
      failed += 1;
    } finally {
      clearTimeout(timer);
    }
  };

  const pump = (): void => {
    while (running < PREFETCH_CONCURRENCY && queue.length > 0 && !blocked()) {
      const url = queue.shift()!;
      if (asked.has(url)) continue;
      asked.add(url);
      running += 1;
      void request(url).finally(() => {
        running -= 1;
        pump();
      });
    }
  };

  return {
    onAnalysis(analysis) {
      if (analysis.reused || blocked()) return;
      const next: string[] = [];
      for (const { cardId } of analysis.hover.cards) {
        if (cardId === null) continue;
        const card = deps.cardFor(cardId);
        if (!card?.art) continue;
        const url = firstPictureUrl(card, settings!, {}, localized, true);
        if (url !== null && !asked.has(url) && !next.includes(url)) next.push(url);
      }
      queue = next;
      pump();
    },
    setPictures(nextSettings, nextLocalized) {
      settings = nextSettings;
      localized = nextLocalized;
      queue = [];
      failuresInRow = 0;
    },
    stats: () => ({ requested: asked.size, failed, queued: queue.length }),
  };
}
