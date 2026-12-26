<!-- SPDX-License-Identifier: Apache-2.0 -->

Updated the card recognition runtime to cardvision 0.20.0, adding support for WebGPU-targeted model updates, smaller byte-range spatial verification on hover, and automatic fallback after repeated model load failures. Also added a 15-second timeout when loading localized card lists so cards fall back cleanly to their usual pictures, and deduplicated overlapping settings refreshes.
