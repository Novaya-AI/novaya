# Releases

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
