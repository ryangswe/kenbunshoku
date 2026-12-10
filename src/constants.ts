// SPDX-License-Identifier: Apache-2.0
// Every address and switch the extension is built with, in one place.

import { CONFIG } from "./config.js";

/** The project's own page (the popup's first link). From kenbunshoku.config.json. */
export const PROJECT_URL = CONFIG.projectUrl;

/** The models this extension ships (README). */
export const MODEL_URL = CONFIG.modelUrl;

/** The open-source recognition runtime and training code (the popup's second link). */
export const RUNTIME_URL = CONFIG.runtimeUrl;

/** The only place the settings file's `update.url` may point; null: the line is never shown. */
export const UPDATE_URL_PREFIX = CONFIG.updateUrlPrefix;

/** Who to contact about maintaining the project (README). */
export const MAINTAINER_CONTACT_URL = CONFIG.maintainerContactUrl;

/** The settings file (SETTINGS.md, schema version 1), or null: the bundled copy only, no fetch. */
export const SETTINGS_URL = CONFIG.settingsUrl;

/**
 * The only hosts the extension may request card images from. They are the image hosts in the
 * manifest's host permissions; a settings source on any other host is dropped (an extension
 * release adds a host).
 */
export const IMAGE_HOSTS: readonly string[] = CONFIG.imageHosts;

/** The video sites the extension runs on. */
export const VIDEO_SITES = CONFIG.videoSites;

/** The outline around the hovered card (kenbunshoku.config.json `outlineColor` and
 *  `outlineGlowColor`): a solid edge in a card-back navy, fading out in a brighter blue glow. */
export const DEFAULT_OUTLINE_COLOR = "#1b2f6b";
export const DEFAULT_OUTLINE_GLOW_COLOR = "rgba(61, 111, 224, 0.6)";
export const OUTLINE_COLOR = CONFIG.outlineColor ?? DEFAULT_OUTLINE_COLOR;
export const OUTLINE_GLOW_COLOR = CONFIG.outlineGlowColor ?? DEFAULT_OUTLINE_GLOW_COLOR;

/** One image attempt (request, body and decode) is given up on after this long. */
export const IMAGE_TIMEOUT_MS = 5_000;

/** A language's card list (request and body) is given up on after this long; the cards then
 *  show their usual pictures until the next sync. */
export const LIST_TIMEOUT_MS = 15_000;

/** A source that failed this many times in a row is skipped until fresh settings are read. */
export const SOURCE_FAILURE_LIMIT = 3;

/** The picture prefetch (compute/prefetch.ts) asks for at most this many pictures each time a
 *  compute frame is made, two at a time. It stops after this many failures in a row, until
 *  fresh settings are read. */
export const PREFETCH_PAGE_LIMIT = 150;
export const PREFETCH_CONCURRENCY = 2;
export const PREFETCH_FAILURE_LIMIT = 3;

/**
 * The runtime's geometric stage (extra accuracy, WebGPU only), or null when the config turns it
 * off. Its settings file is copied into the built extension at GEOMETRIC_SETTINGS_PATH; it names
 * the packed card-feature index (about 60 MB) on an image host. The worker downloads the index
 * once, when the viewer first points at the picture after the release has loaded (the toolkit's
 * hover host passes geometricLoad "pointer" for a product with the geometric stage), not when the
 * video plays and never at install. The settings file's `geometric: false` turns the stage off
 * without a release.
 */
export const GEOMETRIC = CONFIG.geometric;
export const GEOMETRIC_SETTINGS_PATH = "data/geometric.json";
/** The SHA-256 of the index's manifest.json: the manifest, and through it every shard, is
 *  pinned. Always passed with the settings file. */
export const GEOMETRIC_MANIFEST_SHA256 = CONFIG.geometric?.manifestSha256 ?? null;

/** Where the release (models, bank, catalog) sits inside the built extension. */
export const RELEASE_PATH = "release/release.json";
/** The vendored runtime's worker inside the built extension; ONNX Runtime's files sit beside it. */
export const WORKER_PATH = "runtime/worker.js";
