#!/usr/bin/env python3
"""Serve the marketing SPA's routes as real files, for routes the host does not
rewrite.

WHY THIS EXISTS. novaya-deploy/ is a single-page app: index.html reads
window.location.pathname and renders /docs, /nexus, /blog/<slug> and the rest
client-side. That only works if the SERVER hands index.html back for those
paths, which render.yaml declares with `rewrite` rules.

Those rules are declared correctly and are NOT in effect on the live service —
Render applies a Blueprint's routes only when the Blueprint is synced, and this
one has not been since /docs was added. Measured on the live site:

    /docs                            404
    /blog/what-a-context-call-saves  404

Both are listed in sitemap.xml, so Google is being handed 404s from the site's
own sitemap — which suppresses crawl rate on exactly the site whose stale
pre-rebrand snippet we want re-crawled. That is the cost, and it is why this
workaround is worth its ugliness.

A real file needs no rewrite. index.html copied to docs/index.html is served
for /docs by any static host, and the router sees the same pathname it would
have seen through a rewrite — identical rendering, no server config involved.
Verified locally before shipping: /docs and /docs/ both 200 and render the docs
page.

DELIBERATELY NOT EVERY ROUTE. Generating all eight SPA routes would make the
site independent of Blueprint rewrites permanently, which is tempting — but
index.html is 375KB and changes often, so every marketing edit would write
eight copies of a 375KB diff into git history forever. The routes here are the
ones actually returning 404. Adding one is a line in ROUTES.

SAFE AFTER A SYNC, not just before. Once the Blueprint is synced the rewrite
and the file both resolve to the same bytes, so whichever the host prefers, the
result is identical. This does not have to be removed; it just stops mattering.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SITE = REPO / "novaya-deploy"
SOURCE = SITE / "index.html"

# SPA paths the live host does not rewrite. Each becomes <path>/index.html.
ROUTES = [
    # GitHub Pages has no rewrites, so every SPA route is a real file.
    "acms",
    "nexus",
    "why",
    "docs",
    "blog/what-a-context-call-saves",
    # NOT because /blog is broken — it works today through the rewrite. It is
    # here because generating the slug above CREATES novaya-deploy/blog/ as a
    # real directory, and a real directory with no index.html is exactly the
    # thing a static host may serve (or refuse) INSTEAD of consulting a
    # rewrite. Found by walking every sitemap route locally after the first
    # build: /blog stopped rendering the app and started serving a directory
    # listing. Generating a nested route obliges you to generate its parent.
    "blog",
]


def targets() -> list[Path]:
    return [SITE / r / "index.html" for r in ROUTES]


def build() -> list[Path]:
    if not SOURCE.exists():
        raise SystemExit(f"missing {SOURCE}")
    written = []
    for dst in targets():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE, dst)
        written.append(dst)
    return written


def stale() -> list[Path]:
    """Copies that are missing or no longer match index.html."""
    src = SOURCE.read_bytes()
    out = []
    for dst in targets():
        if not dst.exists() or dst.read_bytes() != src:
            out.append(dst)
    return out


def main(argv: list[str]) -> int:
    if "--check" in argv:
        bad = stale()
        if bad:
            for p in bad:
                print(f"STALE {p.relative_to(REPO)}")
            print("\nregenerate with: python packaging/build_site_routes.py")
            return 1
        print(f"all {len(ROUTES)} route copies match index.html")
        return 0
    for p in build():
        print(f"wrote {p.relative_to(REPO)}")
    print(f"\n{len(ROUTES)} route(s) now served as real files — no rewrite needed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
