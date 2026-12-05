# Site storage

The site separates browser-readable media from downloadable archives. GitHub Pages permits a
published site of at most 1 GB. Public repository Pages hosting is available on GitHub Free.
The pipeline warns at 900,000,000 bytes and stops above 1,000,000,000 bytes per published site.

## Immutable download store: `asset_store.py`

Large download-only files are release assets. The current threshold in
`data/reference/asset-store.json` is 1,000,000 bytes; `always` and `keep` provide explicit exceptions.
JSON data files stay on Pages. The configured release is `download-store`.

After the site is built and tested, `python pipeline/asset_store.py --upload` on `main`:

1. Computes the complete SHA-256 and appends it to the asset filename. `names` supplies the readable
   base name, not a mutable final filename.
2. Reuses an existing version only after its complete digest and byte size match. If the API omits
   the digest, the public asset is downloaded and hashed without forwarding credentials.
3. Creates new assets directly under their immutable names. It never deletes or renames an older
   asset, including legacy assets with their original names. A collision or changed source stops
   the run instead of replacing content.
4. Rewrites built-site links to the versioned release URL and records the URL, readable name, byte
   size and complete digest in `dist/data/asset-store.json`.

Running without `--upload` prepares the same link plan without changing GitHub. The downloadable
copy then leaves the temporary `dist/` build, while its repository source and all previously
published release assets remain intact. A retry reuses a verified upload; a failed or conflicting
upload is preserved for review.

GitHub permits up to 1,000 assets per release, each smaller than 2 GiB. Before a release reaches
1,000 assets, configure a new dated release tag. Older releases and their URLs remain available.
GitHub does not publish a total release-size or release-download bandwidth limit.

Browser scripts cannot depend on fetching release URLs across origins. Put map tiles, viewer
manifests and script-fetched CAD in a Pages namespace. Keep bulk GPKG, CAD ZIP, SHP ZIP and raw
snapshots as explicit downloads. Existing `keep` exceptions must remain when a browser-fetched
file grows beyond the size threshold.

## Media shards: `media_shards.py`

`data/reference/storage.json` maps these folders to sibling public Pages sites:

| Repository | Published families |
|---|---|
| `streetdesign-media-1` | LADOT, federal MUTCD, California MUTCD, FHWA SHS and SHS figures |
| `streetdesign-media-2` | Regional sheets, LADOT publications, transit publications and operator pages |

Both use the same `https://streetdesignstudio.github.io` origin as the site. Relative links are rewritten
after the build. The main site publishes only after each shard serves its expected manifest.

`python pipeline/media_shards.py --plan` validates the split layout without credentials. Run it
against a separate copy of `dist/` with `data/reference/storage.json` present in that working
directory. It does not publish or claim that any shard is live. `--plan` and `--deploy` are mutually
exclusive. Keep the real `dist/` unsplit for interim deployment while `MEDIA_TOKEN` is unavailable;
the normal invocation emits a warning and leaves those files and URLs on the main site.

Publishing fetches the current `gh-pages` commit, overlays the new build, and makes a normal
fast-forward commit. No force push, history reset or removal of an older published path occurs.
The final size check includes retained files. If retaining them exceeds the limit, the deployment
stops and requires another shard; it does not prune earlier material. A concurrent writer causes
a normal push rejection, preserving that writer's work. Rerun from fresh staging after review.

Stable media paths may receive updated content, with earlier bytes retained in Git history.
They are not immutable version URLs. Several page viewers construct image filenames within a
directory, so content-addressing those directories requires coordinated viewer-manifest changes.
Download assets already use immutable content-based URLs. New map tiles can also use versioned
dataset namespaces without changing the older viewer families.

`media/` is generated staging. A nonempty staging directory is preserved and causes the next
split to stop; use a fresh build directory. Temporary publishing checkouts are retained for
diagnosis. The manifest excludes Git internals and is stable across repeated calculations.

### One-time setup and recurring access

Operator checklist (GitHub Free, no paid setting required):

1. Sign in with `StreetDesignStudio` organization with repository administration access. Create **public** repositories
   `streetdesign-media-1` and `streetdesign-media-2` at https://github.com/new, initializing each with a README.
2. In each repository, use the branch selector to create `gh-pages` from its initial branch.
3. Open **Settings → Pages** in each repository. Select **Deploy from a branch**, branch
   **gh-pages**, folder **/ (root)**, and save. Preserve the initial README and branch.
4. Open **Settings → Developer settings → Personal access tokens → Fine-grained tokens** on the
   account. Choose owner `StreetDesignStudio`, **Only select repositories**, and select those two repositories.
   Set repository permissions **Contents: Read and write** and **Pages: Read-only**. Choose an
   appropriate expiration and generate the token. Do not put it in a chat or source file.
5. In `StreetDesignStudio/streetdesignstudio.github.io`, open **Settings → Secrets and variables → Actions → New repository
   secret**. Name it **MEDIA_TOKEN** and paste the token directly into the secret-value field.
6. After the reviewed integration is on `main`, run **Actions → Deploy to GitHub Pages → Run
   workflow** on `main`. The job verifies each live storage manifest before publishing the main
   site. A green plan-only artifact is not proof that either sibling site is live.

The configured sibling repositories must exist before publishing. Create them as public
repositories, seed a `gh-pages` branch, and configure Pages to publish that branch's root.
For an already configured site, scope `MEDIA_TOKEN` to those repositories with **Contents: write**
and **Pages: read**. Store the value only as the main repository's Actions secret.

The publisher retains a first-run Pages setup path, but that API requires **Pages: write** and
**Administration: write** in addition to content publishing. Preconfiguring Pages avoids granting
those broader permissions to the recurring publisher. The normal main-repository `GITHUB_TOKEN`
cannot write to sibling repositories. Never put token values in source, URLs, comments or logs.

## Size budget and validation

`site_budget.py` runs last and reports the main site's sections and download store. The shard
publisher separately validates the full retained-plus-new payload before pushing. Its printed
byte count includes retained files; the `media/` staging table alone does not.

Run the focused tests with `python pipeline/test_storage_preservation.py`. They use mocked release
APIs and disposable local Git repositories, exercising version conflicts, full-digest validation,
history retention, racing pushes and retained-size overflow without any GitHub write.

Official limits and permissions:

- https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits
- https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases
- https://docs.github.com/en/rest/pages/pages
- https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/about-authentication-to-github
