# Novayagraph setup for GitHub Copilot

```sh
uv tool install git+https://github.com/Novaya-AI/novaya
novgraph install
```

That is the whole setup. **These are shell commands — run them in a terminal,
not in your agent's chat.** The second command goes inside the repository you
want indexed. There is no account and no key: the graph is built and queried on
this machine, and your code never leaves it.

`novgraph install` indexes this checkout, writes the instruction files, wires
every supported client it finds, and then **verifies each step** -- it exits
non-zero if any of them failed. Re-run it whenever you like; it rewrites
nothing that has not changed.

## What it touches

- `.github/copilot-instructions.md` -- a short delimited block pointing at `.novgraph/rules.md`.
  Your own instructions outside the markers are never modified.
- `mcp.json in your VS Code user profile` -- registers the `novgraph` MCP server, so its tools appear natively
- `.github/prompts/novgraph.prompt.md` -- the `/novgraph` command: review, brief, impact, debug, record, onboard
- `.novgraph/rules.md`, `.novgraph/skills.md`, `.novgraph/blueprint.md` -- how to use
  the graph, what the server serves, and this repository's codebase name.

## Checking it

```sh
novgraph doctor        every check, with an exit code for CI
novgraph adapters      which clients this knows how to wire
novgraph uninstall     remove everything it wrote
```

## If `uv` is not installed

```sh
pipx install git+https://github.com/Novaya-AI/novaya
python -m pip install --user git+https://github.com/Novaya-AI/novaya
```

Install uv itself from [astral.sh/uv](https://docs.astral.sh/uv/getting-started/installation/).
If `novgraph` is not found after installing, run `uv tool update-shell` and open a
new terminal.

## If the repository is not indexed

Run `novgraph index` in the repository, then `novgraph install` again. The graph
follows git after that: each query catches up with new commits on its own.
