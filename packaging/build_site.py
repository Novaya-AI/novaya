#!/usr/bin/env python3
"""site/index.src.html -> novaya-deploy/index.html, without the comments.

The marketing page ships as source (JSX compiled in the browser), so every
design note, infrastructure name and internal argument written in it was
public: 55KB of comments, some naming render.yaml and gateway/. The source
keeps them; the published copy does not.

DELIBERATELY CONSERVATIVE. Removed: HTML comments, CSS comments, and JS/JSX
comments that START a line (`// ...`, `/* ... */`, `{/* ... */}`). Left: any
comment sharing a line with code, because telling `/*` in JSX text (a docs
page quoting `/setup/*`) from a real comment needs a parser this file does not
have. Correctness is proven, not assumed: tests/test_site_build.py renders
every route from both files and requires identical visible text.

    python packaging/build_site.py           write novaya-deploy/index.html
    python packaging/build_site.py --check   exit 1 if it is stale
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SOURCE = REPO / "site" / "index.src.html"
OUT = REPO / "novaya-deploy" / "index.html"

_SEGMENT = re.compile(r"(<style[^>]*>)(.*?)(</style>)|(<script[^>]*>)(.*?)(</script>)",
                      re.S | re.I)
_HTML_COMMENT = re.compile(r"<!--(?!\[if).*?-->", re.S)


def _strip_css(css: str) -> str:
    out, i, quote = [], 0, ""
    while i < len(css):
        ch = css[i]
        if quote:
            out.append(ch)
            if ch == "\\":
                out.append(css[i + 1:i + 2]); i += 2; continue
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch; out.append(ch)
        elif css.startswith("/*", i):
            end = css.find("*/", i + 2)
            if end < 0:
                out.append(css[i:]); break
            i = end + 2; continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _strip_js(js: str) -> str:
    """Comments that begin their own line; nothing else."""
    # A template literal is CONTENT: a line inside one that starts with // or
    # /* would be read as a comment and deleted from the page. Refuse instead.
    for literal in re.findall(r"`[^`]*`", js):
        for line in literal.split("\n")[1:]:
            if line.lstrip().startswith(("//", "/*", "{/*")):
                raise ValueError("a template literal has a line starting like a "
                                 "comment; stripping would change the page: "
                                 + line.strip()[:80])
    lines, out, i = js.split("\n"), [], 0
    while i < len(lines):
        s = lines[i].lstrip()
        opener = "{/*" if s.startswith("{/*") else "/*" if s.startswith("/*") else ""
        if opener:
            closer = "*/}" if opener == "{/*" else "*/"
            j = i
            while j < len(lines) and closer not in lines[j][(lines[j].find(opener) + len(opener)) if j == i else 0:]:
                j += 1
            if j < len(lines):
                tail = lines[j].split(closer, 1)[1]
                if not tail.strip():
                    i = j + 1          # the whole comment, and nothing after it
                    continue
        if s.startswith("//"):
            i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def render(src: str) -> str:
    parts, last = [], 0
    for m in _SEGMENT.finditer(src):
        parts.append(_HTML_COMMENT.sub("", src[last:m.start()]))
        if m.group(1):
            parts.append(m.group(1) + _strip_css(m.group(2)) + m.group(3))
        else:
            open_tag, body = m.group(4), m.group(5)
            if "ld+json" in open_tag or not body.strip():
                parts.append(open_tag + body + m.group(6))
            else:
                parts.append(open_tag + _strip_js(body) + m.group(6))
        last = m.end()
    parts.append(_HTML_COMMENT.sub("", src[last:]))
    return "".join(parts)


def main() -> int:
    built = render(SOURCE.read_text(encoding="utf-8"))
    if "--check" in sys.argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != built:
            print(f"{OUT} is stale -- run python packaging/build_site.py")
            return 1
        return 0
    OUT.write_text(built, encoding="utf-8", newline="\n")
    src_len = SOURCE.stat().st_size
    print(f"wrote {OUT} ({len(built.encode()) // 1024}KB, "
          f"{(src_len - len(built.encode())) // 1024}KB of comments removed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
