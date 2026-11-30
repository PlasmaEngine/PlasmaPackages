#!/usr/bin/env python3
"""Render the launcher catalogue: engine releases, launcher releases and samples.

    python tools/render_launcher_catalogue.py              # writes site/engines.json, launcher.json, samples.json
    python tools/render_launcher_catalogue.py --dry-run    # print what would be written, change nothing

Reads the Registry's launcher export (GET {REGISTRY_URL}/api/v1/export/launcher with the
REGISTRY_TOKEN read token), copies every image it references into site/media/<sha256>.<ext>,
and rewrites each image object as {"sha256", "url"} pointing at the GitHub Pages copy, so the
launcher never talks to the Registry itself. The files are signed by tools/sign_index.py like
the package index.

Every image is verified against its sha256 before it is written; a mismatch fails the run.

The output is deterministic: keys are sorted, lists keep the Registry's order (newest first),
and there is no timestamp unless --stamp is passed, so an unchanged catalogue renders
byte-identical and the workflow can skip the deploy.
"""

import argparse, hashlib, io, json, os, re, sys, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

DEFAULT_PAGES_BASE = "https://plasmaengine.github.io/PlasmaPackages"
SCHEMA = 1

# Export section -> output file, and the fields in each entry that hold an image object.
SECTIONS = (
    ("engines", "engines.json", ("icon",)),
    ("launcher", "launcher.json", ()),
    ("samples", "samples.json", ("iconSmall", "featuredIcon")),
)

MIME_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp"}
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
MEDIA_RE = re.compile(r"^([0-9a-f]{64})\.(png|jpg|webp)$")


class CatalogueError(Exception):
    pass


def load_config():
    """registry.config.json, then registry.local.json, then the environment."""
    with io.open(os.path.join(ROOT, "registry.config.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    local = os.path.join(ROOT, "registry.local.json")
    if os.path.isfile(local):
        with io.open(local, encoding="utf-8") as fh:
            data = json.load(fh)
        for key in ("registryUrl", "pagesBase"):
            if data.get(key):
                cfg[key] = data[key]
    env = os.environ.get("REGISTRY_URL", "").strip()
    if env:
        cfg["registryUrl"] = env
    return {
        "registry_url": (cfg.get("registryUrl") or "").strip().rstrip("/"),
        "pages_base": (cfg.get("pagesBase") or DEFAULT_PAGES_BASE).strip().rstrip("/"),
    }


def http_get(url, headers=None, timeout=60):
    req = urllib.request.Request(url, headers=dict(headers or {}, **{"User-Agent": "PlasmaPackages-catalogue"}))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with io.open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ export
def fetch_export(registry_url, token):
    url = registry_url + "/api/v1/export/launcher"
    try:
        body = http_get(url, {"Authorization": "Bearer %s" % token, "Accept": "application/json"})
    except urllib.error.HTTPError as e:
        raise CatalogueError("Registry export failed: HTTP %d from %s" % (e.code, url))
    try:
        export = json.loads(body.decode("utf-8"))
    except ValueError as e:
        raise CatalogueError("Registry export is not valid JSON: %s" % e)
    if not isinstance(export, dict):
        raise CatalogueError("Registry export is not a JSON object")
    for section, _, _ in SECTIONS:
        if not isinstance(export.get(section), list):
            raise CatalogueError("Registry export has no '%s' list" % section)
    return export


def image_ref(section, index, field, image):
    """(sha256, ext) for an image object, or None for null."""
    if image is None:
        return None
    where = "%s[%d].%s" % (section, index, field)
    if not isinstance(image, dict):
        raise CatalogueError("%s is not an image object" % where)
    sha = str(image.get("sha256") or "").strip().lower()
    if not SHA_RE.match(sha):
        raise CatalogueError("%s has an invalid sha256 %r" % (where, image.get("sha256")))
    mime = str(image.get("mime") or "").split(";")[0].strip().lower()
    if mime not in MIME_EXT:
        raise CatalogueError("%s has unsupported mime %r (png, jpeg or webp only)" % (where, image.get("mime")))
    return sha, MIME_EXT[mime]


def image_refs(export):
    """Every image the export references, as {sha256: ext}."""
    refs = {}
    for section, _, fields in SECTIONS:
        for i, entry in enumerate(export[section]):
            for field in fields:
                ref = image_ref(section, i, field, entry.get(field))
                if not ref:
                    continue
                sha, ext = ref
                if refs.setdefault(sha, ext) != ext:
                    raise CatalogueError("image %s is listed as both %s and %s" % (sha, refs[sha], ext))
    return refs


def media_url(pages_base, sha, ext):
    return "%s/media/%s.%s" % (pages_base, sha, ext)


def check_release(section, index, entry):
    where = "%s[%d]" % (section, index)
    for key in ("version", "download"):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            raise CatalogueError("%s has no %s" % (where, key))
    # Releases imported from the old catalogue have no hash yet; the launcher warns on those.
    sha = str(entry.get("sha256") or "").strip().lower()
    if sha and not SHA_RE.match(sha):
        raise CatalogueError("%s has an invalid sha256 %r" % (where, entry.get("sha256")))
    entry["sha256"] = sha
    try:
        entry["bytes"] = int(entry.get("bytes") or 0)
    except (TypeError, ValueError):
        raise CatalogueError("%s has a non-numeric bytes %r" % (where, entry.get("bytes")))


def transform(export, pages_base, stamp=None):
    """{file name: document} with image objects rewritten to Pages URLs."""
    docs = {}
    for section, filename, fields in SECTIONS:
        entries = []
        for i, raw in enumerate(export[section]):
            if not isinstance(raw, dict):
                raise CatalogueError("%s[%d] is not an object" % (section, i))
            entry = dict(raw)
            if section == "samples":
                if not isinstance(entry.get("name"), str) or not entry["name"].strip():
                    raise CatalogueError("samples[%d] has no name" % i)
            else:
                check_release(section, i, entry)
            for field in fields:
                ref = image_ref(section, i, field, entry.get(field))
                entry[field] = {"sha256": ref[0], "url": media_url(pages_base, *ref)} if ref else None
            entries.append(entry)
        doc = {"schema": SCHEMA, section: entries}
        if stamp:
            doc["generated"] = stamp
        docs[filename] = doc
    return docs


def serialise(doc):
    return json.dumps(doc, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


# ------------------------------------------------------------------ media
def write_atomic(path, data):
    tmp = path + ".tmp"
    with io.open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def fetch_image(sha, ext, registry_url, pages_base):
    """The image bytes, verified against sha. Fails loudly on a Registry mismatch."""
    # A copy already on Pages is the same bytes once its hash checks out, and reusing it keeps
    # the frequent scheduled runs off the Registry's media endpoint.
    try:
        cached = http_get(media_url(pages_base, sha, ext), timeout=30)
        if sha256_bytes(cached) == sha:
            return cached, "pages"
    except Exception:
        pass
    url = "%s/api/v1/media/%s" % (registry_url, sha)
    try:
        data = http_get(url)
    except urllib.error.HTTPError as e:
        raise CatalogueError("media %s: HTTP %d from %s" % (sha, e.code, url))
    got = sha256_bytes(data)
    if got != sha:
        raise CatalogueError("hash mismatch for media %s: the %d bytes from %s hash to %s"
                             % (sha, len(data), url, got))
    return data, "registry"


def sync_media(media_dir, refs, registry_url, pages_base, dry_run):
    """Download missing images and drop ones nothing references any more."""
    stats = {"kept": 0, "downloaded": 0, "removed": 0}
    if not dry_run:
        os.makedirs(media_dir, exist_ok=True)
    for sha, ext in sorted(refs.items()):
        path = os.path.join(media_dir, "%s.%s" % (sha, ext))
        if os.path.isfile(path) and sha256_file(path) == sha:
            stats["kept"] += 1
            continue
        if dry_run:
            print("would download media/%s.%s" % (sha, ext))
            stats["downloaded"] += 1
            continue
        data, source = fetch_image(sha, ext, registry_url, pages_base)
        write_atomic(path, data)
        print("media    %s.%s (%d bytes, from %s)" % (sha, ext, len(data), source))
        stats["downloaded"] += 1

    if os.path.isdir(media_dir):
        for name in sorted(os.listdir(media_dir)):
            m = MEDIA_RE.match(name)
            if m and refs.get(m.group(1)) != m.group(2):
                if dry_run:
                    print("would remove media/%s" % name)
                else:
                    os.remove(os.path.join(media_dir, name))
                stats["removed"] += 1
    return stats


# ------------------------------------------------------------------ keep existing
def keep_deployed(out_dir, pages_base, dry_run):
    """Copy the catalogue currently on Pages into out_dir, so a redeploy does not drop it."""
    kept = 0
    for section, filename, fields in SECTIONS:
        try:
            body = http_get("%s/%s" % (pages_base, filename), timeout=30)
            sig = http_get("%s/%s.sig" % (pages_base, filename), timeout=30)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise CatalogueError("could not fetch the deployed %s: HTTP %d" % (filename, e.code))
        doc = json.loads(body.decode("utf-8"))
        kept += 1
        if dry_run:
            print("would keep the deployed %s" % filename)
            continue
        os.makedirs(os.path.join(out_dir, "media"), exist_ok=True)
        write_atomic(os.path.join(out_dir, filename), body)
        write_atomic(os.path.join(out_dir, filename + ".sig"), sig)
        for entry in doc.get(section, []):
            for field in fields:
                image = entry.get(field)
                if not image:
                    continue
                m = MEDIA_RE.match(image["url"].rsplit("/", 1)[-1])
                if not m or m.group(1) != image["sha256"]:
                    raise CatalogueError("deployed %s has an unexpected image url %r" % (filename, image["url"]))
                path = os.path.join(out_dir, "media", m.group(0))
                if os.path.isfile(path) and sha256_file(path) == m.group(1):
                    continue
                data = http_get(image["url"], timeout=30)
                if sha256_bytes(data) != m.group(1):
                    raise CatalogueError("hash mismatch for deployed media %s" % m.group(0))
                write_atomic(path, data)
    return kept


# ------------------------------------------------------------------ main
def render(out_dir, cfg, token, dry_run=False, stamp=None, allow_empty=False, keep_existing=False):
    export = fetch_export(cfg["registry_url"], token)
    counts = {section: len(export[section]) for section, _, _ in SECTIONS}
    print("export   " + ", ".join("%s=%d" % kv for kv in sorted(counts.items())))

    if not any(counts.values()) and not allow_empty:
        if keep_existing:
            print("the export is empty - keeping the deployed catalogue")
            keep_deployed(out_dir, cfg["pages_base"], dry_run)
            return 0
        raise CatalogueError("refusing to publish an empty catalogue: the export lists no engines, "
                             "launcher releases or samples. Pass --allow-empty if that is intended.")

    refs = image_refs(export)
    docs = transform(export, cfg["pages_base"], stamp)
    stats = sync_media(os.path.join(out_dir, "media"), refs, cfg["registry_url"], cfg["pages_base"], dry_run)
    print("media    %d referenced: %d kept, %d %sdownloaded, %d %sremoved"
          % (len(refs), stats["kept"], stats["downloaded"], "to be " if dry_run else "",
             stats["removed"], "to be " if dry_run else ""))

    for _, filename, _ in SECTIONS:
        text = serialise(docs[filename])
        path = os.path.join(out_dir, filename)
        if dry_run:
            print("\n--- would write %s (%d bytes) ---" % (path, len(text.encode("utf-8"))))
            sys.stdout.write(text)
            continue
        old = None
        if os.path.isfile(path):
            with io.open(path, encoding="utf-8") as fh:
                old = fh.read()
        if old == text:
            print("unchanged %s" % path)
            continue
        with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        print("wrote    %s (%d bytes)" % (path, len(text.encode("utf-8"))))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Render the launcher catalogue from the Registry export.")
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "site"), help="where the JSON and media/ go")
    ap.add_argument("--dry-run", action="store_true", help="print what would be written, change nothing")
    ap.add_argument("--stamp", metavar="ISO8601",
                    help="embed a generated timestamp; omit to keep output byte-stable")
    ap.add_argument("--allow-empty", action="store_true",
                    help="permit a catalogue with nothing in it (normally a misconfiguration)")
    ap.add_argument("--keep-existing", action="store_true",
                    help="if the Registry is not configured or the export is empty, copy the catalogue "
                         "already on Pages into --out-dir and succeed, so a redeploy keeps it")
    args = ap.parse_args(argv)

    cfg = load_config()
    token = os.environ.get("REGISTRY_TOKEN", "").strip()
    try:
        if not cfg["registry_url"] or not token:
            why = "REGISTRY_URL is not set" if not cfg["registry_url"] else "REGISTRY_TOKEN is not set"
            if not args.keep_existing:
                raise CatalogueError(why)
            kept = keep_deployed(args.out_dir, cfg["pages_base"], args.dry_run)
            print("%s - kept %d deployed catalogue file(s)" % (why, kept))
            return 0
        return render(args.out_dir, cfg, token, args.dry_run, args.stamp, args.allow_empty, args.keep_existing)
    except CatalogueError as e:
        sys.stderr.write("error: %s\n" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
