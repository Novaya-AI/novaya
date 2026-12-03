# Novayagraph setup for Grok Build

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

- **nothing client-specific yet** -- no adapter ships for Grok Build, so neither `AGENTS.md` nor its MCP
  configuration is touched. See below for the two things to place by hand.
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

## Grok Build has no adapter yet

`novgraph install` always writes `.novgraph/`, and the shell verbs work everywhere.
What it will NOT do for Grok Build is write the pointer block into
`AGENTS.md` or register the MCP server — no adapter ships for this
client yet. Two things to place by hand.

**1. Put this in `AGENTS.md`.** It is an address, not the rules —
those live in `.novgraph/rules.md`, which the API serves and keeps current.

```markdown
<!-- novgraph:start -->
## Novayagraph

Architecture, recorded intent and blast radius for this repository come
from Novayagraph, reached with the `novgraph` command. **Read `.novgraph/rules.md`
before non-trivial work here** -- it governs when and how to use it, and
`.novgraph/skills.md` lists what can be asked.

Managed by `novgraph install`. Edits between these markers are overwritten;
put your own instructions outside them.
<!-- novgraph:end -->
```

**2. Register the MCP server** in `~/.grok/config.toml`:

```toml
[mcp_servers.novgraph]
command = "novgraph"
args = ["mcp"]
```

Grok also loads `~/.claude.json`, so on a machine where `novgraph install` wired Claude Code it already has the server -- check with `grok inspect`. If the agent cannot find `novgraph`, use the full path `novgraph adapters` prints. Restart the agent afterwards.

The shell verbs work either way, and `novgraph doctor` still checks everything
else. [Grok Build documentation](https://docs.x.ai/build/features/skills-plugins-marketplaces)
