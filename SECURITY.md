# Security

novgraph edits coding agents' configuration files, reads repositories and runs
an MCP server, so we take reports seriously.

**Please don't open a public issue for a vulnerability.** Email
shourya@trynovaya.com with what you found and how to reproduce it. We'll
reply within three working days.

In scope: the engine (`core/`) and the client (`novaya/`) — config edits, the
MCP bridge, anything that could run code from an indexed repository, write
outside the paths it documents, or leak a key when a hosted service is used.
