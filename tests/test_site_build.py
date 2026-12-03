"""The published marketing page carries no source comments, and loses no content.

The page ships as source, so its comments -- design notes, infrastructure
names -- were public. site/index.src.html keeps them; packaging/build_site.py
publishes novaya-deploy/index.html without them. Rendering every route from
both and comparing was done when this was introduced (all identical); these
tests keep the build honest between those checks.
"""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))
import build_site  # noqa: E402


def test_the_published_page_is_built_from_the_source():
    assert build_site.OUT.read_text(encoding="utf-8") == build_site.render(
        build_site.SOURCE.read_text(encoding="utf-8")), \
        "novaya-deploy/index.html is stale: edit site/index.src.html, then run " \
        "python packaging/build_site.py"


def test_the_published_page_has_no_comments_and_names_no_infrastructure():
    page = build_site.OUT.read_text(encoding="utf-8")
    assert not re.findall(r"<!--(?!\[if).*?-->", page, re.S)
    assert not re.findall(r"^\s*(//|/\*|\{/\*)", page, re.M)
    for word in ("render.yaml", "gateway/", "hosted_store", "NOVAYA_"):
        assert word not in page, f"the public page names {word!r}"


def test_the_source_is_where_the_comments_live():
    assert len(re.findall(r"/\*", build_site.SOURCE.read_text(encoding="utf-8"))) > 50


def test_source_custody_copy_says_it_runs_locally():
    """Crawler metadata and visible copy must agree with local execution."""
    for path in (build_site.SOURCE, build_site.OUT):
        page = path.read_text(encoding="utf-8")
        assert "temporary checkout" not in page
        assert "your code never leaves it" in page


def test_public_pricing_sells_no_paid_plan():
    """Billing is switched off: the site offers the open-source release only."""
    for path in (build_site.SOURCE, build_site.OUT):
        page = path.read_text(encoding="utf-8")
        assert "Install from GitHub" in page
        assert "?checkout=" not in page
        assert "Choose Plus" not in page and "Choose Pro" not in page


def test_text_that_looks_like_a_comment_survives():
    """A docs page quoting `/setup/*` is content, not a comment."""
    src = ('<script type="text/babel">\n'
           '// gone\n'
           'const a = 1; // kept: shares a line with code\n'
           '  {/* gone */}\n'
           '<p>paths under /setup/* are served as text</p>\n'
           '/* gone\n   across lines */\n'
           'const url = "https://example.com/x";\n'
           '</script>\n<!-- gone --><style>a{color:red}/* gone */ b{content:"/* kept */"}</style>')
    out = build_site.render(src)
    for kept in ("const a = 1; // kept", "/setup/* are served", "https://example.com/x",
                 'content:"/* kept */"'):
        assert kept in out, kept
    assert "gone" not in out


def test_a_template_literal_that_looks_like_a_comment_stops_the_build():
    src = '<script type="text/babel">\nconst code = `first\n// shown to readers\n`;\n</script>'
    with pytest.raises(ValueError):
        build_site.render(src)
