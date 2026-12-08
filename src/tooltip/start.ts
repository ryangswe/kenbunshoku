// SPDX-License-Identifier: Apache-2.0
// What the tooltip frame reads before it says "ready" (tooltip.ts). Each read that fails gives its
// safe value instead of stopping the start-up, which would leave the frame without a tooltip and
// with nothing in the console:
//
//   - A card table or source-file map that cannot be read gives none (null), as a missing file does.
//   - Settings that cannot be read give null, never the built-in default. The controller shows card
//     names alone until a later read succeeds. tooltip.ts reads them again whenever a new copy is
//     stored, and on a card shown while they are null and no read is pending. The built-in default
//     has pictures on, so falling back to it would ignore the live file's `namesOnly: true` or
//     `primary: null`.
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

export interface SettingsReader {
  /** Read the stored settings again. */
  readAgain(): void;
  /** Whether a read has started and not settled yet. */
  readonly pending: boolean;
}

/** Reads the settings again after start-up. A read's result is used unless a later read's result
 *  has already been used, so an older read that succeeds is not lost when a newer one fails. A read
 *  that fails keeps the settings in use and is reported. */
export function settingsReader(deps: {
  read(): Promise<{ settings: Settings }>;
  apply(settings: Settings): void;
  report(error: unknown): void;
}): SettingsReader {
  let started = 0;
  let applied = 0;
  let settledUpTo = 0;
  return {
    readAgain(): void {
      const n = ++started;
      const settle = (): void => {
        settledUpTo = Math.max(settledUpTo, n);
      };
      let read: Promise<{ settings: Settings }>;
      try {
        read = deps.read();
      } catch (error) {
        read = Promise.reject(error);
      }
      void read.then(
        (e) => {
          settle();
          if (n < applied) return;
          applied = n;
          deps.apply(e.settings);
        },
        (error: unknown) => {
          settle();
          deps.report(error);
        },
      );
    },
    get pending(): boolean {
      return settledUpTo < started;
    },
  };
}
