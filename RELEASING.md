<!-- SPDX-License-Identifier: Apache-2.0 -->
# Releasing a new version

A new version reaches the Chrome Web Store, addons.mozilla.org and the GitHub release page through
one pull request. Merging it does the rest, except for four steps that need the maintainer: the
merge, the Firefox privacy text when it changed, the approval of the upload, and publishing the
settings file.

## The release pull request

One pull request holds everything a version needs. Its "Store packages and check" must be green
before it is merged: once it merges, the tag and the GitHub release are made and cannot be undone.

Red means do not merge. A pull request check fails only on what that pull request can fix. What
can only happen after the merge is a warning on the pull request, and the tag's build or the upload
enforces it. The one exception is a `before` address other than a file of this repository pinned by
its hash. Such an address stays red until it is live, because merging creates a tag that cannot be
moved.

- `package.json` and `package-lock.json` at the new version.
- In `CHANGELOG.md`, the Unreleased entries moved under a heading for the version with the date
  it is merged, in UTC (`## 1.2.0 (2026-11-20)`), and a line under it that links its GitHub
  release, `[GitHub release](https://github.com/ryangswe/kenbunshoku/releases/tag/v1.2.0)`. This
  section becomes the GitHub release's notes. Correct the date before merging if the merge
  happens on another day.
- `store/releases/<version>.json`, with its Firefox release notes and notes to reviewers.
  addons.mozilla.org accepts at most 3000 characters of notes to reviewers, and the store check
  refuses more.
- A row for the version in `cdn/RUNTIMES.json` (the vendored toolkit commit, ONNX Runtime Web and
  the bundled card release). `store/record-facts.json` names the bundled card release too, and
  moves with it.
- `cdn/config.json` equal to the live settings file apart from the update notice (`curl -s
  https://cdn.kenbunshoku.com/config.json`). Card updates move its release pointer and add languages
  on the CDN only, so main's copy can be behind; `npm run publish:settings` (step 4) refuses one
  that is.
- The update notice in `cdn/config.json`: `update.latest` at the new version and `update.url` at
  its GitHub release, `https://github.com/ryangswe/kenbunshoku/releases/tag/v<version>`.
- If the version changes what PRIVACY.md must say, the new text can be in the release pull request
  itself. The release file's `before` list pins PRIVACY.md on `main` by its SHA-256, and the check
  compares the pull request's own copy with that hash. After the merge, the tag's build and the
  upload wait for GitHub to serve the new text, which usually takes five to six minutes and stops
  after about ten. The release pull request says in its description that the policy changed,
  because addons.mozilla.org keeps its own copy (step 2 below).

## The maintainer's steps

1. **Merge the release pull request.** The "Extension release" workflow then creates the tag
   `v<version>` and the GitHub release, and starts the "Store release" workflow on that tag. Do not
   push the tag yourself.
2. **Paste the privacy policy on addons.mozilla.org, only if it changed.** The release pull
   request says when it did. Paste the new policy into the privacy policy field of Kenbunshoku's
   page there. Do it before step 3, because the upload does not
   change that field. Chrome's listing links PRIVACY.md on GitHub, so it needs nothing.
3. **Approve the upload.** In Actions, open the "Store release" run for `v<version>`, choose
   "Review deployments", tick `store` and approve. The run checks both stores first and uploads
   nothing if either one is not ready. Then it uploads to both and submits them for review. The
   packages, the zip for people who load the extension unpacked, `SHA256SUMS` and the release
   record are attached to the GitHub release by themselves, a few minutes after the merge.
4. **Publish the settings file**, from your checkout on `main`:

   ```bash
   npm run publish:settings
   ```

   It brings the checkout up to date and stops while the GitHub release has no zip yet. Then it
   shows which fields change, runs a dry run, asks before publishing, and checks what the CDN
   serves. Zip installs then show the notice that the new version is out. Add `-- --check`
   to see what it would do without publishing (it still brings `main` up to date).

The stores review the version in hours to days. Nothing more is needed when they publish. The
"Store status" workflow compares both stores with the newest release file every day and fails,
which emails the maintainer, when a store shows a version it should not.

## When something goes wrong

- **The merge released nothing.** The "Extension release" run's summary names what is missing:
  the release file, a dated changelog section, or a version that already has a tag. Fix it in a
  pull request; the next merge to `main` releases the version.
- **The "Extension release" run stopped at "Check the pinned files before the tag".** Another merge
  changed a pinned file, usually PRIVACY.md, after the release pull request's check ran, and the run
  wrote nothing. In a pull request, restore the pinned text or put the new text's hash in the
  release file. A new hash ships the other merge's policy, so that pull request says the policy
  changed (step 2 below). Correct the changelog date if the merge happens on another day. Merging
  that pull request releases the version.
- **One store failed after the other succeeded.** Re-run the failed job of the "Store release"
  run. The store that already has the version is skipped.
- **The store check refused the release.** Its run page says why (notes too long, a permission
  change the release file does not declare, a new Firefox lint warning, an address in `before`
  that is not live). Fix it in a pull request before merging. When an address outside this
  repository is what is missing, publish it and re-run the release pull request's check.
- **The store check says PRIVACY.md does not match its pin.** Put the output of
  `shasum -a 256 PRIVACY.md` in the release file's `before` entry, or correct the text, in the same
  pull request.
- **The tag's build or the upload stopped waiting for PRIVACY.md.** Open the address in the run's
  error. If it serves the text the release file pins, re-run the failed job. If it does not,
  another merge changed the policy after the tag was made. The tag cannot be moved, so the next
  version is the fix.
- **The settings publish stopped.** It says why and changes nothing on the CDN before the dry run
  passes and you answer yes. Run it again once the cause is fixed.

Release tags cannot be deleted or moved. A version that went out wrong is fixed by the next
version.

## What stays manual, and why

- The approval stays because the `store` environment's required reviewer is the only way the
  store credentials are handed to a run.
- The Firefox privacy text stays because the workflows upload packages and notes, and never
  change a store listing.
- The settings file stays because the CDN credentials stay on the maintainer's machine, and no
  workflow names them. See `cdn/README.md` for the CDN tool itself.

The workflows are the cardvision toolkit's templates (`.github/workflows/extension-release.yml`,
`store-release.yml` and `store-status.yml`). The toolkit's `docs/store-uploads.md` describes them
in full.
