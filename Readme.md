# PlasmaPackages

The package registry for PlasmaEngine plugins.

This repository holds **artifacts and the index generator** — no plugin source. Plugin code lives in its own
repository; this is where the built packages land.

- **Index:** <https://plasmaengine.github.io/PlasmaPackages/index.plPackageIndex>
- **Launcher catalogue:** `engines.json`, `launcher.json` and `samples.json` beside the index, each with a `.sig`
- **Blobs:** release assets in this repo, sharded by hash

---

## Using the registry

Add it as a source in the editor's Plugin Manager, or by hand:

```
Source
{
	string %Name{"plasma-official"}
	string %Index{"https://plasmaengine.github.io/PlasmaPackages/index.plPackageIndex"}
}
```

The editor fetches the index, resolves what a project needs, and downloads only the components its platform
and role require. Everything is verified against the hashes in the index before it is installed.

---

## How artifacts are stored

Blobs are **not** committed. They are release assets named by SHA-256 and filed into a release tagged
`blobs-<first two hex characters of the hash>`:

```
https://github.com/PlasmaEngine/PlasmaPackages/releases/download/blobs-c5/c56232e3….plpkg
```

The shard falls out of the hash, so a download URL is computable from the hash alone with no lookup, and
nothing has to record where a blob was filed. 256 shards × 1000 assets is 256,000 blobs of headroom.

A package is split into components — editor binaries, runtime binaries per platform, assets, localization,
artwork — so a client fetches only what it needs. Content addressing means an unchanged component is stored
once and shared by every version that uses it.

---

## Layout

```
registry.config.json     registry name, blob base URL, catalogue table ids, Pages base URL
seed/                    package JSON used to render the index before the catalogue is populated
site/                    what GitHub Pages serves
  index.plPackageIndex   generated
  engines.json           generated: engine releases for the launcher
  launcher.json          generated: launcher releases (self-update)
  samples.json           generated: the launcher's sample catalogue
  media/                 generated: images the catalogue references, named <sha256>.<ext>
  *.sig                  generated: detached Ed25519 signature of each file above
  registry.pub           public half of the signing key
  index.html             landing page
tools/
  check_schema.py        verify the catalogue schema before publishing
  render_index.py        catalogue (or seed) -> index
  render_launcher_catalogue.py  Registry export -> engines/launcher/samples JSON + media
  publish_package.py     upload blobs, record the release
  sign_index.py          Ed25519 detached signatures
  site_changed.py        does site/ differ from what Pages serves?
.github/workflows/
  render-index.yml       webhook + every 15 minutes + nightly + manual -> render, sign, deploy Pages if changed
```

---

## Publishing

Packages are built and staged in the engine repository, then published from here:

```bash
# see exactly what would happen, without changing anything
python tools/publish_package.py seed/<package>@<version>.json --dry-run

# upload the blobs and record the release
python tools/publish_package.py seed/<package>@<version>.json
```

The publisher refuses to run on a package that failed validation, skips blobs already present (identical hash
means identical bytes), and always records a new release as **Pending**. Approval is a human action in the
catalogue — no token used by the tooling is permitted to change a release's status.

Republishing an existing `id@version` is a hard error. Overwriting a published version would break every lock
file that already trusts it; fix forward with a new patch version instead.

---

## Regenerating the index

```bash
python tools/render_index.py                   # catalogue if configured, else seed
python tools/render_index.py --source seed     # force seed
python tools/render_index.py --source baserow  # force catalogue, fail if unavailable
```

Output is deterministic — sorted throughout, with no timestamp unless `--stamp` is passed — so an unchanged
catalogue renders byte-identical and CDN caches stay warm.

### Launcher catalogue

The launcher reads engine releases, its own updates and the sample catalogue from signed files on Pages, never
from the Registry directly. They are rendered from the Registry's launcher export:

```bash
export REGISTRY_URL=https://<registry host>  REGISTRY_TOKEN=<read token>
python tools/render_launcher_catalogue.py --dry-run   # print what would be written
python tools/render_launcher_catalogue.py             # write site/*.json and site/media/
python -m unittest discover -s tools -p "test_*.py"   # offline tests
```

Only approved entries are exported, newest first, and that order is kept. Every image is copied into
`site/media/<sha256>.<ext>` and verified against its hash (a mismatch fails the run), and each image object
becomes `{"sha256", "url"}` with `url` under `pagesBase`. Images nothing references any more are removed.
Releases imported from the old catalogue may have an empty `sha256`; the launcher installs those with a warning
and verifies every other download against its hash.

---

## Maintainer setup

### 1. Pages

Settings → Pages → Source: **GitHub Actions**. Run *Render index* manually once; with no catalogue configured
it renders from `seed/`, which is enough to prove the deploy works.

### 2. Catalogue

The catalogue is Plasma Registry, which serves the same table read API the tooling has always used, plus a
launcher export. Set the repository variables and secrets below. Table ids can be read from the URL when a
table is open.

| Name | Kind | Used by | Needs |
|---|---|---|---|
| `BASEROW_URL` | variable | `render-index.yml` | Base URL of the Registry (its table read API) |
| `BASEROW_TOKEN` | secret | `render-index.yml` | **read** on all four package tables — nothing more |
| `REGISTRY_URL` | variable | `render-index.yml` | Base URL of the Registry, for `/api/v1/export/launcher` and `/api/v1/media/` |
| `REGISTRY_TOKEN` | secret | `render-index.yml` | Registry **read** token for the launcher export — nothing more |
| `REGISTRY_SIGNING_KEY` | secret | `render-index.yml` | Ed25519 private key, PEM. Keep it in a protected Environment |

`pagesBase` in `registry.config.json` is where Pages serves `site/`; catalogue image URLs point there. Until
`REGISTRY_URL` is set the workflow carries forward whatever catalogue is already deployed.

The workflow runs every 15 minutes (plus nightly, on the webhook and by hand), and deploys only when the
rendered site differs from what Pages serves; a manual run always deploys.

The publishing token is separate and narrower: create + read on the release tables only. Neither token should
ever be granted update on a release's status, so that no automation can approve its own publish.

Then verify the schema matches what the tooling writes, **before** publishing anything:

```bash
python tools/check_schema.py
```

It reports every missing field, wrong type and missing select option across all four tables in one pass.
Names and select values are matched exactly, so a `Catagory` typo, a `Publishers` where the tooling expects
`Publisher`, or a `Stable` option where it writes `stable` all mean a failed publish. Cheaper to see them
together than one rejected request at a time.

### 3. Signing keypair

```bash
python tools/sign_index.py --generate
```

Private half → the `REGISTRY_SIGNING_KEY` secret. Public half → `site/registry.pub`, committed, and embedded
in the engine and the launcher. Until this exists the index deploys unsigned; once it exists, an unsigned index
should be a build failure rather than a warning — blob hashes only protect you if the hashes themselves are
trustworthy.

The launcher catalogue is never published unsigned: the launcher refuses a file whose `.sig` does not verify,
so the workflow fails if the catalogue exists and the key does not. It also fails if the key no longer matches
the committed `registry.pub`. Each `.sig` is the raw 64-byte Ed25519 signature of the file's exact bytes.

### 4. Catalogue webhook

Add a webhook on the releases table, firing on row updates:

```
POST https://api.github.com/repos/PlasmaEngine/PlasmaPackages/dispatches
Accept:        application/vnd.github+json
Authorization: Bearer <token with contents:write on this repo>

{ "event_type": "registry-changed" }
```

Keep the nightly schedule regardless — a missed webhook should delay the index by hours, not indefinitely.
