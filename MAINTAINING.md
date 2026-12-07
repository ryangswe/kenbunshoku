<!-- SPDX-License-Identifier: Apache-2.0 -->
# Maintaining Kenbunshoku

Light upkeep: new sets, and a refresh when the cardvision models improve. Everything Kenbunshoku
depends on sits in accounts of its own, so a new maintainer can take it over.

## New sets

New sets reach installed copies (0.2.0 and later) through the settings file's release pointer
([cdn/SETTINGS.md](cdn/SETTINGS.md), "The release pointer"), with no store update. A set is added
from Bandai's official English card list: its images byte for byte (the SAMPLE overprint included),
its English names, and nothing else. It may go out earlier, once the complete English set appears as
Bandai's own sample pictures and names in a public card database. When Bandai's official list shows
it, every picture and name is compared with the list. A correction (a picture that shows something
else, or another name; differing bytes alone are not one) is a card update of its own that changes
only those entries, which steps 2 and 3 don't allow on their own, so it needs the owner's approval.
Partial reveals and fan translations are never used, and a printing that neither source shows is
not added.

1. **Official images.** Save the set's printings from the official English card list, or from the
   complete early copy for a set that goes out early, into the card mirror, on the maintainer's
   machine. Images never go into this repository or any other.
2. **Catalog.** Append the new printings to the live release's catalog: official ids, the official
   English name for a new card, the catalog's own name for a new printing of a card it has. Existing
   entries stay byte-identical; an entry whose art already matches a listed printing is not added
   twice.
3. **Bank rows for the new cards.** With the live release's recognizer, embed the new art and append
   rows to the bank (`cardvision build-bank --base`, then `cardvision check-refresh`: every existing
   row byte-identical, identity groups only grown, and `cardvision check-bank-art`), then
   `cardvision build-release` into a folder named after the new release id. Look at a handful of the
   new cards' images before going on.
4. **The geometric index.** Build the card-feature index from the new bank (`cardvision
   build-features --pin`, then `cardvision pack-features`) and write the release's geometric settings
   file, whose `index.path` names that index on `cdn.kenbunshoku.com`. Today's index is a flat folder
   written once (`manifest.json`); an index that grows by appending (a series folder,
   `manifest-<16 hex>.json`) starts in a folder of its own, never in a flat one.
5. **The regression check.** Run the maintainer's pre-registered replay against the live release:
   on the real development frames none of the cards named right may be lost (generated scenes
   allow a small fixed number of changes), and the new cards must be recognized about as well as
   cards the models never trained on. A release that fails is not
   published. Its rules are fixed in advance and are not changed after seeing a result.
6. **Legal files.** Update `release-legal/` for the new release id (the opening line of `NOTICE`
   names it; `PROVENANCE.md` says what was added). They are published beside the release's files.
7. **Publish**, art first and the pointer last:
   - the new art: `cdn/opcdn.py publish --catalog <release folder>/catalog.json --images <card mirror>`;
   - its WebP copies, when `config.json`'s primary names a generation (`art/webp<N>/`): `cdn/opcdn.py
     publish-webp` with the same catalog and images and that `--generation`;
   - the index: `cdn/opcdn.py publish-geo --dir <packed folder> --expect-sha256 <manifest sha256>`;
   - the release, with a fresh copy of the live settings file (`curl -s
     https://cdn.kenbunshoku.com/config.json -o live.json`, outside the checkout, just before):
     `cdn/opcdn.py publish-release --release <folder> --min-version 0.2.0 --geometric
     <geometric settings file> --geo-manifest-sha256 <manifest sha256> --config live.json
     --set-pointer`, tried with `--dry-run` first. It uploads the release folder, verifies it live, and
     moves the pointer in that file last. Main's `cdn/config.json` isn't changed: it catches up
     with the live file in the next release pull request ([RELEASING.md](RELEASING.md)). Until then,
     `npm run publish:settings` and `opcdn.py publish --config` refuse a copy whose release pointer
     differs from the live one, that drops or changes a live language, that undoes a live
     `namesOnly: true` or `geometric: false`, or that moves the pictures back from the live WebP
     copies.

   Publishing needs the CDN account's token: it is the owner's step, or the maintainer's under a
   standing permission the owner gave for updates that add cards and nothing else, which applies
   once the owner has published the opening two pointer moves.
8. **Confirm** after about an hour (`cdn/opcdn.py verify-release-live`; a hover on a new card).
   Rolling back is publishing the previous `release` block, or removing it, with `cdn/opcdn.py
   publish --config <file> --replace-live`.
9. **Pictures in other languages** (optional; the set's cards show English pictures without it):
   when the set is on Bandai's card list in that language, add its pictures with
   `cdn/opcdn.py publish-l10n` and publish the new `localizedArt` entry ([cdn/README.md](cdn/README.md),
   "Card pictures in other languages").

Then update the set line in the "New sets" bullet of [docs/accuracy.md](docs/accuracy.md) when a
store release bundles the set. The next store release bundles the release the pointer names then,
so fresh installs download nothing. Installs older than 0.2.0, and zip installs that never update,
keep the cards of their bundled release until they are updated. A new model (a retrain) is a
core-model refresh, below, not a set update.

## Store releases

[RELEASING.md](RELEASING.md) has the steps: one release pull request, and merging it tags the
version, makes the GitHub release and starts the store upload, which waits for the owner's
approval. What follows is what a release must get right.

- The opening line of `release-legal/NOTICE` must name the bundled release (the build refuses
  otherwise). A store build bundles the release the pointer names when it is built, and its
  geometric pin (`geometric.manifestSha256` in `kenbunshoku.config.json`, and
  `data/geometric.json`) is that release's index.
- A pull request that changes what a viewer can notice adds or updates its entry under
  Unreleased in `CHANGELOG.md`; an entry for a change not merged yet says so. The release pull
  request moves them under the version's dated heading.
- The `cdn/RUNTIMES.json` row tells `publish-release` which versions a pointer reaches.
- The store version, the tag and the GitHub release are the same version, built from the same
  commit. Merging the release, approving the upload, and every declaration in the store's
  dashboard are the owner's.
- Update `store/permissions.json` and `store/lint-baseline.json` when the packages change them.
  While the version in `package.json` is not tagged yet, the store check on pull requests stays
  red until the release file, the runtime row and these match it. Once the version is tagged, a
  pull request that leaves its release file, notes and runtime row alone still fails when the
  packages do not match `store/permissions.json` or `store/lint-baseline.json`, and only warns
  about the runtime row and a permission change since the tag. See "Store packages" in
  `docs/development.md` and the toolkit's `docs/store-uploads.md`.

## A core-model refresh

When the cardvision toolkit publishes a better detector or recognizer, or a new runtime:

1. Build a release folder from the new models (`cardvision build-release`) and verify it. Measure
   it on a fresh held-out set before shipping; a release that was not measured says so in
   [docs/accuracy.md](docs/accuracy.md). A new recognizer means a new bank, so a new geometric
   index too.
2. If the runtime changed, vendor the new commit with the toolkit's vendor tool (see
   [docs/development.md](docs/development.md)). Keep `onnxruntime-web` in `package.json` at the
   version the `ort` entry of `vendor/cardvision-browser/cardvision-vendor.json` names. Run
   `npm run vendor-check` and `npm test`.
3. Update `release-legal/` (license, notice, provenance of the models). A release with new models
   can be published through the pointer like a set update (`publish-release --sessions`, after its
   held-out measurement), or bundled in a store release: one that needs a newer runtime ships
   bundled in a store release, and the pointer moves at least 14 days later, with `--min-version`
   raised to that version.

## Accounts to transfer in a handoff

Each is separate from every other project's, so it can change hands whole:

- **Domain** (`kenbunshoku.com`; the CDN host `cdn.kenbunshoku.com`).
- **Cloudflare account** (R2 bucket, custom domain, CORS policy, the geometric index's cache rule;
  the settings file `config.json` lives there, so whoever owns it controls where images come from
  and which release installs run).
- **GitHub repository** (this code, issues, releases; `updateUrlPrefix` and `projectUrl` in
  `kenbunshoku.config.json` point at it).
- **Hugging Face repositories** (the models and labels).
- **Chrome Web Store listing** (in the publisher's account; a transfer may mean a new listing).
  Its images are in [docs/store/](docs/store/README.md).
  The settings file's `update` field can point installed copies to a new listing or release page.

Changing hands also means a new extension key pair for unpacked installs (the old private key goes
with the old owner), `projectUrl` and `maintainerContactUrl` in the config, and the contact in the
store listing.

## Safe by default

If a complaint arrives, the settings file can turn pictures off at once (`namesOnly: true`), drop
the CDN source (`primary: null`), turn the geometric stage off (`geometric: false`) or point every
install back to its bundled release (remove `release`) without an extension release; installed
copies follow within about an hour. See [cdn/SETTINGS.md](cdn/SETTINGS.md). Switching `namesOnly`
or the geometric stage back on later, or moving the pictures back from the WebP copies, takes
`cdn/opcdn.py publish --config <file> --replace-live`, so that an out-of-date copy of the settings
file can't undo any of these by mistake.
