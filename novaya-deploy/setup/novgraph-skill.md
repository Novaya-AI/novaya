---
name: novgraph
description: "Use hosted Novayagraph for repository architecture, recorded design reasoning, dependencies and change impact before substantive edits, or to investigate regressions. Record reasoning after meaningful commits. Skip trivial edits."
---

# Novayagraph

Novayagraph serves indexed repository structure and recorded design reasoning.

HOW TO CALL IT
GET /v1/tools at https://api.trynovaya.com returns instructions, Chat Completions
function schemas in tools, and the call URL template. Authenticate with
Authorization: Bearer <NOVGRAPH_API_KEY> from the process environment.
POST https://api.trynovaya.com/v1/tools/<tool> with Content-Type: application/json
and the function's argument object. Both novgraph_why and why names work.
Read text on success; on HTTP 401 report message and stop. Report other HTTP
errors; a text field alone does not prove an indexed repository is ready.

If your client has already registered these as native tools, use them directly.
Otherwise use the CLI's shell/HTTP tool. Fetching schemas does not register tools
in a running coding agent. A custom model loop must supply the returned tools
to Chat Completions, execute each returned function name with its parsed JSON
arguments at the call URL, then return text as a tool message with the matching
tool_call_id, preserving the assistant's tool-call message. Responses API uses
flattened function definitions (set strict: false to retain optional arguments)
and function_call_output with call_id; adapt the envelope to your model API.

THE TOOLS
- novgraph_codebases: list repositories with where each was indexed FROM;
  select the checkout explicitly, by name or by its remote URL.
- novgraph_summary / novgraph_overview: project purpose / computed architecture.
- novgraph_search(query): locate code by concept, or an identifier by exact name.
- novgraph_why(target, limit, precision): intent; precision is precise|medium|general.
- novgraph_connections(target): imports, callers and historical co-change.
- novgraph_impact(target): rank affected code before a substantive edit.
- novgraph_recent(limit): recent indexed changes and reasoning for regressions.
- novgraph_ask(question, budget_tokens): a task briefing within a token budget.
- novgraph_record_why(why, intent, reasoning, commit): record actual decisions
  after a meaningful commit, using its real SHA. Do not write test reasoning
  into a production repository merely to verify setup.
- novgraph_savings(days): what this agent session saved, query by query.
All repository calls accept codebase. Use the exact selected name, particularly
when the key reaches several repositories. Consult GET /v1/tools for arguments.

CALL IT FIRST
Query Novayagraph before grepping or reading files for where code lives, what uses
it, why it exists, or what a change breaks; grep confirms exact current text.

VISIBLE PROGRESS
When calling Novayagraph, show "Novayagraph thinking: <current operation>" to
the user, describing the actual query and target, for example "tracing callers
of gateway/runner.py". Keep this cue synchronized with each call, not a generic
task description. Preserve a server/client-provided cue without duplicating it;
if shell HTTP calls provide none, show it immediately before sending the call.
This signals Novayagraph use, not completion; report failures as failures.

Use why and connections before substantive edits; skip trivial work. The graph
is a cross-check, not your working tree: uncommitted edits and newer commits are
invisible until indexed. Confirm current code locally, especially under STALE
or graph-age warnings. An 'unchanged since' answer reuses earlier session content;
an absent target or no reasoning is a limitation, not proof of no dependencies.

Never run local Novayagraph index, push or context commands. Connect missing or
stale repositories at https://app.trynovaya.com; indexing runs in the hosted
GitHub/GitLab runner. Wait for the matching repository job to reach done; report
failed jobs. GET /health checks the service; GET /v1/health checks the account.


Use `NOVGRAPH_API_KEY` from the environment inherited by the agent's shell.
First run the repository's recorded credential loader, if configured, even if an
inherited key is present. Otherwise use the verified launcher environment.
For denied HTTP or credential reads, use the client's normal approval mechanism
to request only the needed access and continue if granted. Report a denial.
If absent, load it from the user's credential store into each shell invocation;
do not print it or write it into skills, instruction files, or source control.

POSIX shell (catalog):
```sh
curl --fail-with-body -sS --max-time 30 https://api.trynovaya.com/v1/tools -H "Authorization: Bearer $NOVGRAPH_API_KEY"
```

PowerShell (catalog):
```powershell
$ngHeaders = @{ Authorization = "Bearer $env:NOVGRAPH_API_KEY" }
Invoke-RestMethod -Uri 'https://api.trynovaya.com/v1/tools' -Headers $ngHeaders -TimeoutSec 30
```

POST a selected function with its JSON arguments. Replace `REPO` with the
verified codebase and `FILE` with an actual repository-relative path.

```sh
curl --fail-with-body -sS --max-time 30 https://api.trynovaya.com/v1/tools/novgraph_connections -H "Authorization: Bearer $NOVGRAPH_API_KEY" -H "Content-Type: application/json" -d '{"codebase":"REPO","target":"FILE"}'
```

```powershell
$ngHeaders = @{ Authorization = "Bearer $env:NOVGRAPH_API_KEY" }
$ngBody = @{ codebase = 'REPO'; target = 'FILE' } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri 'https://api.trynovaya.com/v1/tools/novgraph_connections' -Headers $ngHeaders -ContentType 'application/json' -Body $ngBody -TimeoutSec 30
```
