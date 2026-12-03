#!/usr/bin/env python3
"""Generate novaya-deploy/sitemap.xml with `lastmod` DERIVED from git.

WHY THIS EXISTS. The sitemap was hand-maintained, and a hand-typed date
silently becomes a lie. Measured on the live site 2026-09-03:

    sitemap said  /  last changed  2026-07-19
    the rebrand landed             2026-08-13
    index.html had actually changed on 2026-09-03

So the sitemap told Google the homepage had not changed since four weeks
BEFORE AgentOS became Novaya. `lastmod` is a primary re-crawl scheduling
hint, and a stale one does not merely fail to help — it actively suppresses
re-crawling, because Google has been told there is nothing new to fetch. The
pre-rebrand snippet then survives every deploy, which is exactly the symptom
that was mistaken for a browser cache: the site was clean, and Google was
being instructed not to look.

Four URLs were lying by ~6 weeks across the rebrand: /, /nexus, /acms and
/why — all four served by an index.html that had changed many times since.

THE FIX IS TO REMOVE THE HUMAN FROM THE DATE. Nobody forgets to update a
field that is computed. A route's lastmod is the last commit date of the
file that SERVES it, which for every SPA route is index.html — /docs is not
older than / just because its section of the page was edited less recently;
they are the same 375KB file, and Google is being told when that file
changed.

GIT DATE, NOT FILE MTIME. mtime is rewritten by every checkout and clone, so
a fresh CI clone would stamp today onto every URL and cry wolf on the whole
sitemap. The commit date is the same everywhere and is what actually
describes the deployed bytes.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SITE = REPO / "novaya-deploy"
OUT = SITE / "sitemap.xml"
BASE = "https://trynovaya.com"

# route → (file that serves it, changefreq, priority)
#
# Every SPA route resolves to index.html; only the two legal pages are their
# own documents. That mapping is the whole reason this can be generated: the
# question "when did this URL last change" has a mechanical answer.
SPA = "index.html"
ROUTES: list[tuple[str, str, str, str]] = [
    ("/",                              SPA,            "weekly",  "1.0"),
    ("/nexus",                         SPA,            "weekly",  "0.9"),
    ("/docs",                          SPA,            "weekly",  "0.9"),
    ("/acms",                          SPA,            "weekly",  "0.9"),
    ("/why",                           SPA,            "weekly",  "0.9"),
    ("/blog",                          SPA,            "weekly",  "0.8"),
    ("/blog/context-api-field-test",   SPA,            "monthly", "0.6"),
    ("/blog/what-a-context-call-saves", SPA,           "monthly", "0.6"),
    ("/privacy.html",                  "privacy.html", "yearly",  "0.3"),
    ("/terms.html",                    "terms.html",   "yearly",  "0.3"),
]

# The homepage carries the share card. Kept because an <image:image> entry is
# how the card gets discovered independently of the og: tags.
HOME_IMAGE = (f"{BASE}/share-card.png",
              "Novaya — context infrastructure for AI agents | Nexus and Codewiki")


def _last_commit_date(rel: str) -> str:
    """YYYY-MM-DD of the last commit touching this file."""
    out = subprocess.run(
        ["git", "log", "-1", "--format=%ad", "--date=short", "--", f"novaya-deploy/{rel}"],
        cwd=REPO, capture_output=True, text=True)
    date = out.stdout.strip()
    if not date:
        # A file git has never seen is a bug in ROUTES, not a date to invent.
        # Guessing one here would reintroduce exactly the failure this script
        # exists to remove.
        raise SystemExit(f"no commit found for novaya-deploy/{rel} — "
                         f"is it committed, and is the path right?")
    return date


def render() -> str:
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"',
             '        xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">']
    for path, serves, freq, prio in ROUTES:
        lines += ["  <url>",
                  f"    <loc>{BASE}{path}</loc>",
                  f"    <lastmod>{_last_commit_date(serves)}</lastmod>",
                  f"    <changefreq>{freq}</changefreq>",
                  f"    <priority>{prio}</priority>"]
        if path == "/":
            lines += ["    <image:image>",
                      f"      <image:loc>{HOME_IMAGE[0]}</image:loc>",
                      f"      <image:title>{HOME_IMAGE[1]}</image:title>",
                      "    </image:image>"]
        lines.append("  </url>")
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


def main() -> int:
    fresh = render()
    if "--check" in sys.argv:
        # Same contract as the other packaging checks: drift is a test
        # failure, not something noticed later on a live site.
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != fresh:
            print(f"{OUT} is stale — regenerate with packaging/build_sitemap.py")
            return 1
        print(f"{OUT} is current.")
        return 0
    OUT.write_text(fresh, encoding="utf-8")
    print(f"wrote {OUT} — {len(ROUTES)} urls")
    for path, serves, _, _ in ROUTES:
        print(f"  {_last_commit_date(serves)}  {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
