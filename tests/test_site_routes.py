"""SPA routes served as real files must not drift from index.html.

These copies exist because render.yaml's rewrites are declared but not applied
on the live service — /docs and /blog/what-a-context-call-saves returned 404
while both were listed in sitemap.xml, handing Google 404s from the site's own
sitemap. See packaging/build_site_routes.py for the full reasoning.

A stale copy is worse than the 404 it replaced: the URL would return 200 and
render an OLD version of the whole site, which nothing would report. Same
freshness contract as the npm payload and the installer, for the same reason.
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "packaging"))

import build_site_routes as bsr                              # noqa: E402


def test_every_route_copy_exists_and_matches_index():
    stale = bsr.stale()
    assert not stale, (
        "route copies drifted from novaya-deploy/index.html: "
        + ", ".join(str(p.relative_to(ROOT)) for p in stale)
        + " — regenerate with `python packaging/build_site_routes.py`"
    )


def test_the_check_flag_agrees():
    """The script's own --check is what a human or CI would run; it must reach
    the same verdict as the test, or one of them is decorative."""
    r = subprocess.run([sys.executable, str(ROOT / "packaging" / "build_site_routes.py"),
                        "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_routes_are_listed_in_the_sitemap():
    """These exist to stop the sitemap advertising 404s. A route copy for a URL
    the sitemap never mentions is dead weight; a sitemap URL with no rewrite and
    no copy is the bug this file was written for."""
    sitemap = (ROOT / "novaya-deploy" / "sitemap.xml").read_text(encoding="utf-8")
    for route in bsr.ROUTES:
        assert f"/{route}<" in sitemap or f"/{route}</loc>" in sitemap, \
            f"/{route} is generated but not in sitemap.xml"


def test_copies_are_not_empty_or_truncated():
    src = bsr.SOURCE.read_bytes()
    assert len(src) > 100_000, "index.html looks truncated; refusing to trust the copies"
    for dst in bsr.targets():
        assert dst.read_bytes() == src
