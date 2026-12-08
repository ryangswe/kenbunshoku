// SPDX-License-Identifier: Apache-2.0
// What the tooltip frame reads before it says "ready" (tooltip.ts). Each read that fails gives its
// safe value instead of stopping the start-up, which would leave the frame without a tooltip and
// with nothing in the console:
//
//   - A card table or source-file map that cannot be read gives none (null), as a missing file does.
//   - Settings that cannot be read give null, never the built-in default. The controller shows card
//     names alone until a later read succeeds (tooltip.ts reads them again on each card shown while
//     they are null, and whenever a new copy is stored). The built-in default has pictures on, so
//     falling back to it would ignore the live file's `namesOnly: true` or `primary: null`.
//   - A card language that cannot be read gives Automatic.

import type { Settings } from "../settings/schema.js";
import { AUTOMATIC } from "../shared/card-language.js";

export interface StartReads {
  /** data/cards.json, parsed, or null. */
  cards(): Promise<unknown>;
  /** data/source-files.json, parsed, or null. */
  files(): Promise<unknown>;
  /** The settings in effect (settingsCore.read). */
  settings(): Promise<{ settings: Settings }>;
  /** The popup's card language (readCardLanguage). */
  language(): Promise<string>;
  /** Where a failed read is reported (console.error in the frame). */
  report(what: string, error: unknown): void;
}

export interface StartInputs {
  cards: unknown;
  files: unknown;
  /** The settings, or null when they could not be read. With null, cards show their names alone. */
  settings: Settings | null;
  language: string;
}

/** The four reads, at once; each failure gives its safe value and is reported. */
export async function readStartInputs(reads: StartReads): Promise<StartInputs> {
  const safely = async <T>(what: string, read: () => Promise<T>, fallback: T): Promise<T> => {
    try {
      return await read();
    } catch (error) {
      reads.report(what, error);
      return fallback;
    }
  };
  const [cards, files, effective, language] = await Promise.all([
    safely<unknown>("the card table", reads.cards, null),
    safely<unknown>("the source-file map", reads.files, null),
    safely<{ settings: Settings } | null>("the settings", reads.settings, null),
    safely("the card language", reads.language, AUTOMATIC),
  ]);
  return { cards, files, settings: effective?.settings ?? null, language };
}
