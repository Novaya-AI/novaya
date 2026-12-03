# Novayagraph

**A knowledge graph of your codebase, built on your machine and queried by your coding agents.**

Grep finds text. Novayagraph knows why. It gives Claude Code, Codex, Cursor,
Cline, OpenCode, Gemini CLI, Copilot and Windsurf four things they cannot get
by reading files:

| | What it is |
| --- | --- |
| **Structure** | Files, symbols, imports, calls and inheritance across Python, JS/TS, Go, Rust, Java, C/C++ and Ruby |
| **The why-feed** | The recorded intent behind every commit. Git stores what changed; this stores why, and what was traded away. Agents write it back with `record-why`. |
| **Co-change** | Files that historically change together with no import linking them: coupling an agent cannot discover by reading code |
| **Architecture** | Computed hubs, subsystems, layering and dependency cycles |

Everything runs locally. There is no account, no API key and no server, and your
code never leaves your machine. The graph lives in SQLite under `~/.codewiki/`.

## Install

Python 3.11+ and git.

```sh
uv tool install git+https://github.com/Novaya-AI/novaya    # or: pipx install git+https://github.com/Novaya-AI/novaya
cd your-repo
novgraph install
```

`novgraph install` indexes the repository, detects every supported agent on the
machine, registers the MCP server with each, writes a short pointer into each
agent's instruction file, and verifies the result. `novgraph doctor` re-runs
the checks at any time.

## Use

Agents call the MCP tools on their own. The same tools are shell commands:

```sh
novgraph summary                      # orient: what this codebase is and how it is shaped
novgraph search load_config           # find a name: symbol, file, constant
novgraph why src/auth/session.py      # the recorded reasoning behind a file
novgraph connections src/auth/session.py
novgraph impact src/auth/session.py   # what breaks if you change it, ranked by certainty
novgraph recent                       # what changed lately: start here for regressions
novgraph record-why "Session tokens rotate on refresh: a stolen token now dies in 15 min"
novgraph --help                       # every command
```

The graph follows git. Each query first catches up with any new commits, which
costs nothing when HEAD has not moved, so there is no reindex step to remember.
Uncommitted edits are not in the graph; agents read the working tree for those.

## Sharing a graph with a team

Each developer's graph is built from the same git history, so it is the same
graph, and only the recorded whys are personal. To share those, put the
reasoning in commit messages: the why-feed backfills from them on every machine.

## Repository layout

| Path | What |
| --- | --- |
| `core/novgraph.py` | **The engine.** Standard library only, plus tree-sitter for non-Python languages. Extraction, why-feed, co-change, architecture, search. |
| `core/novgraph_tools.py` | The single declaration of the tool surface. MCP schemas, CLI verbs and docs are generated from it. |
| `core/novgraph_bridge.py` | Implements the tools over the engine. |
| `core/novgraph_summary.py`, `core/novgraph_push.py` | Codebase summaries, and the serialized graph projection. |
| `novaya/` | The `novgraph` command: install, agent adapters, the MCP server and the local backend (`novaya/local.py`). |
| `novaya-deploy/`, `site/` | The website, published to GitHub Pages. |

## Develop

```sh
uv venv && uv pip install -e . pytest
python -m pytest tests
```

CI runs the suite on Linux, macOS and Windows, then installs the built wheel and
indexes this repository with it. To release, bump `novaya/__init__.py` and push
a `vX.Y.Z` tag; `.github/workflows/publish.yml` attaches the wheel to a GitHub
Release.

## Benchmarks, changes, contributing

- [BENCHMARK.md](BENCHMARK.md): compression, latency and accuracy, measured on 0.1.7.
- [CHANGELOG.md](CHANGELOG.md): releases. This repository was `Novaya-AI/novgraph` until 0.2.0.
- [CONTRIBUTING.md](CONTRIBUTING.md): adding an agent, running the tests. [SECURITY.md](SECURITY.md): reporting a vulnerability.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
