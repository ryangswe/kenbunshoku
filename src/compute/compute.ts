// SPDX-License-Identifier: Apache-2.0
// The compute frame: an extension page inside the video page, hidden. It hosts the runtime's
// worker (on the extension's origin, under the extension's policy, which allows WebAssembly)
// and the session that decides when a picture is analyzed. The toolkit's shared hover host starts
// it (vendored host-compute.js, startHostCompute; its contract is the toolkit's
// docs/extension-session.md and hover spec): it checks that the embedding page is one this build
// serves, reads "Keep the card I'm pointing at" for the hold, passes the standard session options
// (pointer mode, turned outlines, measured pacing, the 10-minute idle unload) with the geometric
// stage's two (it checks only the card under the pointer, and loads at the viewer's first pointer
// over the picture), and owns the driver tick and the stop at page hide. What stays here: the
// release choice and its geometric stage, the card facts for the tooltip frame (facts.ts), the
// decision lines and the dev hook.
//
// This frame is made when the page's main video plays, or on the first pointer move over a
// video where playing does not make it (the host's page policy), so the release loads then and
// never at install. The geometric stage's card-feature index (about 60 MB, from the image host,
// kept in the browser's cache) loads at the viewer's first pointer over the picture.
// Which release: the bundled one, or the one the settings file names (the vendored
// remote-release.js, cdn/SETTINGS.md "release"), read once per page; for a remote release the
// stage follows the pointer's own index.

import { CONFIG } from "../config.js";
import { RELEASE_PATH, SETTINGS_URL, WORKER_PATH } from "../constants.js";
import { settingsSchema } from "../settings/schema.js";
import { FACTS_CHANNEL, parseFactsRequest } from "../shared/messages.js";
import { productConfig } from "../shared/product.js";
import {
  buildCardTable,
  checkRemoteGeometric,
  checkRemoteSpatial,
  chooseRelease,
  chosenBeforeFetch,
  clearRuntimeFailure,
  decisionLine,
  fallbackRequest,
  geometricLine,
  parseGeometricPointer,
  parseSpatialPointer,
  recordRuntimeFailure,
  recordSkip,
  spatialFallbackRequest,
  spatialLine,
  type ReleaseDecision,
  type RemoteReleaseChoice,
} from "../../vendor/cardvision-browser/remote-release.js";
import { createSettingsCore, type HostCompute, startHostCompute, type WorkerLike } from "../../vendor/cardvision-browser/host-compute.js";
import type { FrameAnalysis } from "../../vendor/cardvision-browser/cardvision.js";
import { createShownFacts } from "./facts.js";
import { createPrefetcher } from "./prefetch.js";
import { loadLocalizedPictures } from "../l10n/list.js";
import { localizedChoice } from "../l10n/language.js";
import { AUTOMATIC, CARD_LANGUAGE_KEY, readCardLanguage } from "../shared/card-language.js";
import { type CardTable, knownCard } from "../tooltip/card-data.js";
import { LAST_GOOD_KEY } from "../../vendor/cardvision-browser/host-settings.js";
import { buildLoadRequest, type GeometricOption, type LoadRequest, stageForPage } from "./load-request.js";
import { hasWebGpuPointer, probeWebGpuAvailable, rawPointerFor } from "./remote-stages.js";

declare const __DEV__: boolean;
/** Dev builds only: a shorter idle unload (`npm run build -- --dev --idle-unload-ms N`); null otherwise. */
declare const __IDLE_UNLOAD_MS__: number | null;

// Dev builds only: per-frame figures for the smoke check.
const frames: Array<Record<string, number | null>> = [];
let geometricBytes: number | null = null;
let geometricReason: string | null = null;
let spatialBytes: number | null = null;
let spatialReason: string | null = null;
// In dev builds, these record when this page finished loading and when the first message from the
// embedding page (the content script's hello) arrived, in epoch ms. The hover browser test reports
// the difference.
let loadedAt: number | null = null;
let helloAt: number | null = null;
if (__DEV__) {
  const epochNow = (): number => performance.timeOrigin + performance.now();
  window.addEventListener("load", () => (loadedAt ??= epochNow()));
  window.addEventListener(
    "message",
    (event) => {
      if (helloAt === null && event.source === window.parent) helloAt = epochNow();
    },
    true,
  );
}

const sha256Hex = async (bytes: ArrayBuffer): Promise<string> => {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
};

void (async () => {
  const settings = createSettingsCore(settingsSchema(), chrome.storage.local);
  const workerUrl = chrome.runtime.getURL(WORKER_PATH);
  // Filled once the host has checked the embedding page (`loadRequest` below), before the frame
  // starts: the stage for this page, the request, the bundled release's id and the facts channel.
  const page: { geometric: GeometricOption | null; request: LoadRequest | null; bundledId: string; facts: BroadcastChannel | null } = {
    geometric: null,
    request: null,
    bundledId: "-",
    facts: null,
  };
  let lastDecision: ReleaseDecision | null = null;
  let host: HostCompute | null = null;
  const settingsUrl = SETTINGS_URL;
  // `factsFor` reads the release in effect; it is asked only once the frame exists (below).
  const shownFacts = createShownFacts(
    (message) => page.facts?.postMessage(message),
    () => host!.frame.release,
  );
  // The picture prefetch (prefetch.ts) takes its cards from the release in effect, as the tooltip
  // does. That is a remote release's own table, or else the bundled one (data/cards.json, a file
  // inside the extension).
  let bundledTable: CardTable | null = null;
  const prefetch = createPrefetcher({
    fetch: (...args) => fetch(...args),
    cardFor: (cardId) => {
      const release = host?.frame.release;
      const table = release?.source === "remote" ? release.table : release?.source === "bundled" ? bundledTable : null;
      return table ? knownCard(table, cardId) : null;
    },
  });
  host = await startHostCompute({
    config: productConfig(__DEV__),
    win: window,
    storage: chrome.storage.local,
    createWorker: () => new Worker(workerUrl, { type: "module" }) as unknown as WorkerLike,
    // Called once, after the host checked that a page this build serves embeds the frame.
    loadRequest: async () => {
      // The settings file can switch the stage off without a release (`geometric: false`).
      const stage = await stageForPage(
        async () => (await settings.read()).settings,
        (path) => chrome.runtime.getURL(path),
      );
      page.geometric = stage.option;
      // The bundled release's id, for the log line (a file inside the extension: nothing is fetched).
      page.bundledId = await fetch(chrome.runtime.getURL(RELEASE_PATH))
        .then((r) => r.json() as Promise<{ id?: string }>)
        .then((doc) => doc.id ?? "-")
        .catch(() => "-");
      page.facts = new BroadcastChannel(FACTS_CHANNEL);
      page.request = buildLoadRequest(chrome.runtime.getURL(RELEASE_PATH), new URL("./", workerUrl).href, page.geometric);
      return page.request;
    },
    release: {
      // A build with no settings address never fetches anything: the bundled release only.
      ...(settingsUrl !== null
        ? {
            chooseRelease: async (hooks: { onDownloading(): void }): Promise<RemoteReleaseChoice> => {
              const bundled = page.request!;
              const running = chrome.runtime.getManifest().version;
              // The `release`/`releases[]` fields as read once for this page: the release and its stage follow them.
              let releaseField: unknown = null;
              let releasesField: unknown = null;
              let spatialEnabled = true;
              let webGpuAvailable = false;
              let choice: RemoteReleaseChoice;
              try {
                const s = (await settings.read()).settings;
                releaseField = s.release ?? null;
                releasesField = s.releases ?? null;
                spatialEnabled = s.spatial !== false;
                webGpuAvailable = hasWebGpuPointer({ release: releaseField, releases: releasesField })
                  ? await probeWebGpuAvailable()
                  : false;
                choice = await chooseRelease(
                  {
                    storage: chrome.storage.local,
                    readReleaseField: async () => releaseField,
                    readReleasesField: async () => releasesField,
                    webGpuAvailable,
                    running,
                    now: () => performance.now(),
                    bundled,
                    buildCardTable: (catalog) => buildCardTable(catalog, { printed: CONFIG.printedNumber === "catalog" }),
                    fetch: (...args) => fetch(...args),
                    sha256Hex,
                    settingsUrl,
                    extensionUrl: (path) => chrome.runtime.getURL(path),
                  },
                  hooks,
                );
              } catch (error) {
                // After a pointer was read, anything unexpected is a fallback like rules 6-12: the stage
                // stays off unless the pointer's index is the bundled one (the remote index stays cached).
                const reason = `unexpected:${String(error)}`;
                const selected = rawPointerFor({ release: releaseField, releases: releasesField }, running, webGpuAvailable, null);
                const fb = spatialFallbackRequest(fallbackRequest(bundled, parseGeometricPointer(selected)), parseSpatialPointer(selected));
                return { source: "bundled", reason, pointer: null, downloaded: 0, ms: 0, ...(selected ? { request: fb } : {}) };
              }
              const rawSelected = rawPointerFor(
                { release: releaseField, releases: releasesField },
                running,
                webGpuAvailable,
                choice.pointer,
              );
              const geoField = parseGeometricPointer(rawSelected);
              const spField = parseSpatialPointer(rawSelected);
              const bundledFallback = spatialFallbackRequest(fallbackRequest(bundled, geoField), spField);
              // Chosen before anything was fetched (rules 1-5, including webgpu-required): keep the bundled stage.
              if (choice.source === "bundled") {
                return chosenBeforeFetch(choice.reason) ? choice : { ...choice, request: bundledFallback };
              }
              let request = choice.request;
              const check = await checkRemoteGeometric(geoField, page.geometric !== null, { fetch: (...args) => fetch(...args), sha256Hex, settingsUrl });
              geometricReason = check.ok ? "ok" : check.reason;
              console.info(geometricLine(CONFIG.name, choice.pointer.id, check));
              if (check.ok) {
                request = { ...request, geometricUrl: check.url, geometricManifestSha256: check.manifestSha256 };
              }
              if (spField.kind !== "absent") {
                const spCheck = await checkRemoteSpatial(spField, spatialEnabled, { fetch: (...args) => fetch(...args), sha256Hex, settingsUrl });
                spatialReason = spCheck.ok ? "ok" : spCheck.reason;
                console.info(spatialLine(CONFIG.name, choice.pointer.id, spCheck));
                if (spCheck.ok && spField.kind === "pointer") {
                  request = {
                    ...request,
                    spatialUrl: spCheck.url,
                    spatialSettingsSha256: spField.spatial.sha256,
                    spatialIndexSha256: spCheck.indexSha256,
                    spatialLazy: true,
                  };
                }
              } else {
                spatialReason = "spatial-absent";
              }
              return { ...choice, request, fallback: bundledFallback };
            },
            recordSkip: (pointer, reason) => void recordSkip(chrome.storage.local, pointer, reason).catch(() => undefined),
            recordFailure: (pointer, reason) => void recordRuntimeFailure(chrome.storage.local, pointer, reason).catch(() => undefined),
            onRemoteReady: (pointer) => void clearRuntimeFailure(chrome.storage.local, pointer).catch(() => undefined),
          }
        : {}),
      onDecision: (d) => {
        lastDecision = d;
        // Local only, never sent: no page, channel, video, frame or card.
        console.info(decisionLine(CONFIG.name, d, page.bundledId));
      },
      onGeometricStatus: (status) => {
        if (__DEV__) geometricBytes = status.bytes;
        // G3: the runtime refused the remote release's index; the release runs with the stage off.
        // A restart's own "worker-restarted" is the frame's, not the runtime's: rule 12 logs it.
        if (status.state === "off" && status.reason && status.reason !== "worker-restarted" && lastDecision?.source === "remote") {
          geometricReason = `geo-runtime:${status.reason}`;
          console.info(`[${CONFIG.name}] geometric source=off reason=${geometricReason} pointer=${lastDecision.pointer ?? "-"}`);
        }
      },
      onSpatialStatus: (status) => {
        if (__DEV__) spatialBytes = status.bytes;
        if (status.state === "off" && status.reason && status.reason !== "worker-restarted" && lastDecision?.source === "remote") {
          spatialReason = `spatial-runtime:${status.reason}`;
          console.info(`[${CONFIG.name}] spatial source=off reason=${spatialReason} pointer=${lastDecision.pointer ?? "-"}`);
        }
      },
    },
    observe: {
      // A remote release's card facts go to the tooltip frame before the card itself (facts.ts).
      onShown: (card, release) => shownFacts.onShown(card, release),
      onAnalysis: (analysis: FrameAnalysis) => {
        prefetch.onAnalysis(analysis);
        if (!__DEV__) return;
        // A reused repeat of a still picture (toolkit #89) is the previous analysis again:
        // counting it would count the same faces twice.
        if (analysis.reused) return;
        const faces = analysis.boxes.filter((b) => b.face);
        frames.push({
          analyzeMs: analysis.timings.analyzeMs,
          detectorMs: analysis.timings.detectorMs,
          recognizeMs: analysis.timings.recognizeMs,
          geometricMs: analysis.timings.geometricMs ?? null,
          spatialMs: analysis.timings.spatialMs ?? null,
          faces: faces.length,
          verified: faces.filter((b) => b.face?.geometric).length,
          changed: faces.filter((b) => b.face?.geometric && b.face.geometric.before.topId !== b.face.topId).length,
        });
        if (frames.length > 200) frames.shift();
      },
    },
    // Dev builds only: a shorter idle unload, to check the unload quickly.
    ...(__IDLE_UNLOAD_MS__ !== null ? { devIdleUnloadMs: __IDLE_UNLOAD_MS__ } : {}),
  });
  // Not a page this build serves: nothing was read and nothing runs.
  if (!host) return;
  const frame = host.frame;
  // The prefetch follows the settings and the card language, as the tooltip frame does. A newer
  // sync wins over one still loading.
  let pictureSync = 0;
  const syncPictures = async (): Promise<void> => {
    const mine = ++pictureSync;
    const [effective, choice] = await Promise.all([settings.read(), readCardLanguage(chrome.storage.local).catch(() => AUTOMATIC)]);
    const languages = navigator.languages?.length ? navigator.languages : [navigator.language];
    const pick = localizedChoice(effective.settings, languages, choice);
    const pictures = pick ? await loadLocalizedPictures(pick.lang, pick.art, (...args) => fetch(...args)).catch(() => null) : null;
    if (mine === pictureSync) prefetch.setPictures(effective.settings, pictures);
  };
  void fetch(chrome.runtime.getURL("data/cards.json"))
    .then((r) => (r.ok ? (r.json() as Promise<CardTable>) : null))
    .then((table) => (bundledTable = table))
    .catch(() => undefined);
  void syncPictures().catch(() => undefined);
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === "local" && (LAST_GOOD_KEY in changes || CARD_LANGUAGE_KEY in changes)) void syncPictures().catch(() => undefined);
  });
  window.addEventListener("languagechange", () => void syncPictures().catch(() => undefined));
  if (page.geometric) {
    // Ask the browser to keep the index's cache under storage pressure. Only a page can ask
    // (not the worker that fills the cache), so this frame does.
    void navigator.storage?.persist?.().catch(() => false);
  }
  // A tooltip frame that lacks a card's facts asks for them on the channel (one made again, or a
  // card that arrived before its facts); the frame whose release it is answers.
  const facts = page.facts;
  if (facts) {
    facts.onmessage = (event: MessageEvent) => {
      const want = parseFactsRequest(event.data);
      const answer = want ? shownFacts.factsFor(want.releaseId, want.cardId) : null;
      if (answer) facts.postMessage(answer);
    };
  }
  if (__DEV__) {
    // Dev builds only: what the smoke check and the hover browser test read.
    (window as unknown as { __kenbunshokuDebug: () => unknown }).__kenbunshokuDebug = () => {
      const status = frame.core?.status() ?? null;
      return {
        state: status?.state ?? "loading",
        error: status?.error ?? null,
        backend: status?.backend ?? null,
        analyzed: status?.frames ?? 0,
        lastFrameError: status?.lastFrameError ?? null,
        lastWorkerMs: status?.lastWorkerMs ?? null,
        restarts: frame.restarts,
        stopped: frame.stopped,
        release: { source: frame.release.source, id: frame.release.id, reason: frame.release.reason, decision: lastDecision },
        geometric: status?.geometric ?? null,
        geometricBytes,
        geometricReason,
        spatial: status?.spatial ?? null,
        spatialBytes,
        spatialReason,
        frames,
        prefetch: prefetch.stats(),
        loadedAt,
        helloAt,
      };
    };
  }
})().catch((error: unknown) => console.error("Kenbunshoku compute: the frame could not start.", error));
