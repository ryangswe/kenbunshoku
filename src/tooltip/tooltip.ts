// SPDX-License-Identifier: Apache-2.0
// The tooltip frame: an extension page the content script places beside a card. It shows the
// card's picture alone (from the sources the settings name, in order), or the card's name when
// there is no picture. Nothing in it can be clicked: the pointer passes through to the video.
// Being an extension page, it loads pictures under the extension's host permissions and policy,
// not the video site's. The logic is in controller.ts.

import { loadImage } from "../images/chain.js";
import { loadLocalizedPictures } from "../l10n/list.js";
import { settingsCore } from "../settings/core.js";
import { LAST_GOOD_KEY } from "../../vendor/cardvision-browser/host-settings.js";
import { CARD_LANGUAGE_KEY, parseCardLanguage, readCardLanguage } from "../shared/card-language.js";
import type { Settings } from "../settings/schema.js";
import { type CardTable, parseSourceFileMaps } from "./card-data.js";
import { connectTooltipFrame, TooltipController } from "./controller.js";
import { frameHasShape, type ShapeWindow } from "./frame-shape.js";
import { LocalizedSync } from "./localized-sync.js";
import { readStartInputs, settingsReader } from "./start.js";
import { FACTS_CHANNEL, parseCardFacts, type TooltipOut } from "../shared/messages.js";

declare const __DEV__: boolean;

const $ = <T extends HTMLElement>(id: string): T => document.getElementById(id) as T;

async function fetchJson(path: string): Promise<unknown> {
  const response = await fetch(chrome.runtime.getURL(path));
  return response.ok ? response.json() : null;
}

const decode = async (blob: Blob): Promise<void> => {
  const bitmap = await createImageBitmap(blob);
  bitmap.close();
};

let post: ((message: TooltipOut) => void) | null = null;

/** The browser's languages, most preferred first. */
const browserLanguages = (): readonly string[] => (navigator.languages?.length ? navigator.languages : [navigator.language]);

const settings = settingsCore(chrome.storage.local);

void (async () => {
  const framed = window.parent !== window;
  const parentOrigin = location.ancestorOrigins?.[0] ?? null;
  const factsChannel = new BroadcastChannel(FACTS_CHANNEL);
  // Each read that fails gives its safe value (start.ts): settings that cannot be read show names alone.
  const { cards, files, settings: firstSettings, language } = await readStartInputs({
    cards: () => fetchJson("data/cards.json"),
    files: () => fetchJson("data/source-files.json"),
    settings: () => settings.read(),
    language: () => readCardLanguage(chrome.storage.local),
    report: (what, error) => console.error(`Kenbunshoku tooltip: ${what} could not be read; going on without it.`, error),
  });
  // The settings in use. While they are null, cards show their names alone and no localized
  // pictures are loaded, and a card shown reads the settings again when no read is pending. A
  // storage read that never settled would stop those reads until the next stored copy (an hour or
  // more away); chrome.storage.local answers or fails, so that is accepted.
  let settingsNow: Settings | null = firstSettings;
  // The reader that reads the stored settings again (start.ts). Its reads start from a card shown
  // or from the storage listener, so the controller and the localized pictures below exist by then.
  const reader = settingsReader({
    read: () => settings.read(),
    apply: (next) => {
      settingsNow = next;
      controller.setSettings(next);
      localized.sync(next);
    },
    report: (error) => console.error("Kenbunshoku tooltip: the settings could not be read again; keeping the ones in use.", error),
  });
  const controller = new TooltipController({
    elements: { root: $("card"), art: $("art"), img: $<HTMLImageElement>("img"), placeholder: $("placeholder"), pill: $("pill") },
    table: (cards ?? {}) as CardTable,
    maps: parseSourceFileMaps(files),
    load: (url) => loadImage(url, { fetch: (...args) => fetch(...args), decode }),
    imageSize: async (blob) => {
      const bitmap = await createImageBitmap(blob);
      const size = { width: bitmap.width, height: bitmap.height };
      bitmap.close();
      return size;
    },
    requestRefresh: () => {
      if (!settingsNow && !reader.pending) reader.readAgain();
      void chrome.runtime.sendMessage({ kind: "settings:refresh" }).catch(() => undefined);
    },
    requestFacts: (releaseId, cardId) => factsChannel.postMessage({ want: true, releaseId, cardId }),
    createObjectURL: (blob) => URL.createObjectURL(blob),
    revokeObjectURL: (url) => URL.revokeObjectURL(url),
    onSize: (size) => post?.({ kind: "size", ...size }),
    frameFits: (size) => frameHasShape(size, window as unknown as ShapeWindow),
  });
  if (firstSettings) controller.setSettings(firstSettings);
  // Pictures in the popup's card language, or on Automatic the browser's (localized-sync.ts).
  const localized = new LocalizedSync(
    {
      load: (lang, art) => loadLocalizedPictures(lang, art, (...args) => fetch(...args)),
      apply: (pictures) => controller.setLocalized(pictures),
      languages: browserLanguages,
    },
    language,
  );
  if (firstSettings) localized.sync(firstSettings);
  // Facts of a remote release's cards come from a compute frame over this channel, never through
  // the page (the page can post `card` messages to this frame, not here).
  factsChannel.onmessage = (event: MessageEvent) => {
    const m = parseCardFacts(event.data);
    if (m) controller.addFacts(m.releaseId, { id: m.cardId, ...m.facts });
  };
  post = connectTooltipFrame({ win: window, framed, parentOrigin, dev: __DEV__ }, controller);
  if (!post) return;
  const send = post;
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== "local") return;
    if (CARD_LANGUAGE_KEY in changes) localized.cardLanguage = parseCardLanguage((changes[CARD_LANGUAGE_KEY] as { newValue?: unknown } | undefined)?.newValue);
    if (LAST_GOOD_KEY in changes) {
      reader.readAgain();
    } else if (CARD_LANGUAGE_KEY in changes && settingsNow) {
      localized.sync(settingsNow);
    }
  });
  // The browser's language changed: on Automatic, the pictures follow it.
  window.addEventListener("languagechange", () => {
    if (settingsNow) localized.sync(settingsNow);
  });
  // The pill's size follows its text's layout (fonts can arrive late).
  const pill = $("pill");
  new ResizeObserver(() => {
    const r = pill.getBoundingClientRect();
    if (!pill.hidden && r.width > 0 && r.height > 0 && controller.current) {
      const seq = controller.currentSeq;
      send({ kind: "size", width: Math.ceil(r.width), height: Math.ceil(r.height), shape: "pill", cardId: controller.current, ...(seq !== undefined ? { seq } : {}) });
    }
  }).observe(pill);
  // The background fetches the settings file when it is due (at most once an hour).
  void chrome.runtime.sendMessage({ kind: "settings:refresh" }).catch(() => undefined);
  send({ kind: "ready" });
})().catch((error: unknown) => console.error("Kenbunshoku tooltip: the frame could not start.", error));
