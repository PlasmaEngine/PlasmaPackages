#!/usr/bin/env python3
"""Report whether the rendered site/ differs from what GitHub Pages is serving.

    python tools/site_changed.py            # prints changed=true|false

The render workflow runs every 15 minutes, and redeploying an identical site each time
would churn Pages and CDN caches for nothing. This compares each file under site/ with
the deployed copy at pagesBase (registry.config.json) and writes changed=true|false to
$GITHUB_OUTPUT when that is set.

  *.plPackageIndex   compared without its Generated stamp line, which changes every run
  *.sig, media/*     only checked for existence: a signature changes only when its file
                     does (or the key does, which changes registry.pub), and media files
                     are named by their hash
  everything else    compared byte for byte

Anything that cannot be compared (network error, missing file) counts as changed, so
the worst case is an unnecessary deploy, never a skipped one.
"""

import argparse, io, json, os, re, sys, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

DEFAULT_PAGES_BASE = "https://plasmaengine.github.io/PlasmaPackages"
GENERATED_RE = re.compile(rb"^\s*string %Generated\{.*\}\s*$", re.M)


def pages_base():
    with io.open(os.path.join(ROOT, "registry.config.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    return (cfg.get("pagesBase") or DEFAULT_PAGES_BASE).rstrip("/")


def fetch(url, method="GET"):
    """(status, body); status 0 means the request itself failed."""
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "PlasmaPackages-site-check",
                                                              "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, (r.read() if method == "GET" else b"")
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:
        return 0, b""


TEXT_EXTENSIONS = (".plPackageIndex", ".html", ".json", ".pub", ".css", ".js", ".txt")


def normalise(rel, data):
    # A Windows checkout has CRLF text files where CI and Pages have LF.
    if rel.endswith(TEXT_EXTENSIONS):
        data = data.replace(b"\r\n", b"\n")
    if rel.endswith(".plPackageIndex"):
        data = GENERATED_RE.sub(b"", data)
    return data


def changed_files(site, base):
    out = []
    for folder, _, names in os.walk(site):
        for name in sorted(names):
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, site).replace(os.sep, "/")
            url = "%s/%s" % (base, rel)
            if rel.endswith(".sig") or rel.startswith("media/"):
                status, _ = fetch(url, "HEAD")
                if status != 200:
                    out.append((rel, "not deployed" if status == 404 else "could not check (%s)" % status))
                continue
            status, remote = fetch(url)
            if status != 200:
                out.append((rel, "not deployed" if status == 404 else "could not check (%s)" % status))
                continue
            with io.open(path, "rb") as fh:
                local = fh.read()
            if normalise(rel, local) != normalise(rel, remote):
                out.append((rel, "differs"))
    return out


def main():
    ap = argparse.ArgumentParser(description="Compare site/ with the deployed Pages site.")
    ap.add_argument("--site", default=os.path.join(ROOT, "site"))
    ap.add_argument("--base", help="deployed site URL (default: pagesBase from registry.config.json)")
    args = ap.parse_args()

    changes = changed_files(args.site, (args.base or pages_base()).rstrip("/"))
    for rel, why in changes:
        print("  %-40s %s" % (rel, why))
    changed = "true" if changes else "false"
    print("changed=%s (%d file(s))" % (changed, len(changes)))

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with io.open(out, "a", encoding="utf-8") as fh:
            fh.write("changed=%s\n" % changed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
