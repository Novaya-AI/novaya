# When setup does not finish

`novgraph install` prints a PASS/WARN/FAIL line per check and exits non-zero if
any FAILED. `novgraph doctor` re-runs the same checks any time.

| line | what to do |
| --- | --- |
| `credential` FAIL | hosted mode with no key. Unset `NOVGRAPH_MODE=hosted` to use the local engine, or `novgraph install <KEY>` for a hosted service |
| `credential persists` FAIL | the credential store refused. `novgraph doctor --json` names the backend; a 0600 file is used as a fallback |
| `credential persists` WARN | the key came from the environment. Run `novgraph install <KEY>` to store it |
| `api …` FAIL, 401 | the key is expired, revoked or unknown. A new key is the only fix -- retrying is not |
| `api …` FAIL, other | network, proxy or TLS. The message is the server's own |
| `codebase` FAIL/WARN | this checkout matches no indexed repository. Run `novgraph index` here, then re-run. Or pass `--codebase <name>` |
| `graph content` FAIL | the repository is indexed but empty -- the job may still be running, or it failed |
| `client … (pointer)` FAIL | re-run `novgraph install` in the repository root |
| `client … (mcp)` WARN | the client's config could not be read or written; the message says which. Shell verbs still work |
| `mcp server` FAIL | `novgraph` is not launchable. Run `uv tool update-shell`, open a new terminal, re-run |

Nothing here needs a sandbox disabled or a permission widened. If a check
cannot pass, report the line rather than working around it.
