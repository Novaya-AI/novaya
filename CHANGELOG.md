# Releases

## 0.2.0

- **Open source, local by default.** The Novayagraph engine is now Apache-2.0
  and ships inside the client. `novgraph install` indexes the checkout on your
  machine; there is no account, no key and no server. The graph follows git
  HEAD on every query.
- `novgraph index [path]` builds or refreshes a local graph without wiring
  agents.
- Language extraction for JS/TS, Go, Rust, Java, C/C++ and Ruby via tree-sitter,
  now a dependency (Python needs none).
- No codebase limit.
- Sovereign mode and `novgraph pair` are removed: the bundled local engine
  replaces the separate private runtime they depended on.
- A hosted service still works when a key is configured; set
  `NOVGRAPH_MODE=hosted` to require it, or `NOVGRAPH_MODE=local` to ignore a
  stored key.
- Repository moved from `Novaya-AI/novgraph` to `Novaya-AI/novaya`. Install with
  `uv tool install git+https://github.com/Novaya-AI/novaya`.

## 0.1.8

- Use `novgraph install sovereign` for local setup and `novgraph install <KEY>`
  for Hosted. Sovereign reuses the saved account key or prompts with hidden input.
- Share the same CLI, MCP tools and eight agent workflows between execution modes.
- Add `novgraph pair` for direct access from the hosted Sovereign graph dashboard
  to the authenticated local runtime. Graph requests never fall back to Hosted.
- Preserve mode selections from the private preview and explicit mode flags in
  registered MCP launchers. Hosted catalogue updates preserve Sovereign guidance.

The public package is still the client only. A matching private runtime must
already be available; automatic runtime delivery is pending. Earlier preview
ZIP bundles do not support the paired dashboard. This release does not provide
the complete two-command installation on a fresh device.
