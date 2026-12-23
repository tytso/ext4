---
name: token-usage
description: >-
  Displays the total number of tokens consumed (uncached input, cache read,
  optional cache write, output, grand total, cache hit rate, current context
  window size, and current model maximum context size), every model used by the
  current Antigravity conversation (including spawned subagents), and the
  remaining 5-hour and weekly rolling quota. Use when the user invokes
  /token-usage or asks how many tokens, which models, or how much quota remains
  for the current conversation.
---

# Token Usage

Report exact token consumption, every model consumed by the current Antigravity
conversation from its `transcript.jsonl` log (plus accessible subagent
transcripts), and remaining 5-hour / weekly rolling quota from
`agy usage --json`.

In the **Antigravity App**, calling `get_conversation_token_usage` opens (or
updates) the interactive **Token Usage** side panel (`aux_pane`). On
**`antigravity.google.com` Remote Control + headless `agy`** (and any surface
with an Artifacts pane), writing the `artifact` dashboard to
`<Artifact Directory Path>/token_usage.md` puts a pinned, refreshable report in
the **Artifacts** side pane.

## Steps

1. **Fetch data**:
   - **Preferred — MCP tool**: Call `get_conversation_token_usage` (from the
     `token-usage-mcp` server), passing:
     - `conversation_id`: the current conversation ID from `<user_information>`
     - `app_data_dir`: the App Data Directory Path from `<user_information>`
     - `include_subagents`: `true` (unless the user explicitly asks to exclude subagents)
     - `include_quota`: `true` (default; cached for 30s — set `force_refresh_quota: true` only when the user asks for a fresh quota check)
     - `format`: `"artifact"` when `<user_information>` includes an `Artifact Directory Path` (and the user did not ask for inline-only output); otherwise `"markdown"` (or `"json"` / `"text"` if requested).
   - **Fallback**: If the MCP tool is unavailable (or an older running server
     process rejects `format: "artifact"` before restart), either retry the MCP
     tool with `format: "markdown"` or run
     [token_usage.py](../../scripts/token_usage.py) directly:
     ```bash
     python3 <path-to-token-usage-plugin>/scripts/token_usage.py --format artifact
     ```
     Pass `--no-quota` if running in a restricted sandbox or offline
     environment, and `--conversation-id`, `--app-data-dir`,
     `--transcript-path`, or `--no-subagents` as needed.

2. **Open/update the Artifacts side panel**: When `<user_information>` provides
   an `Artifact Directory Path` (and the user did not ask for inline-only
   output), write the returned dashboard Markdown verbatim to
   `<Artifact Directory Path>/token_usage.md` using `write_file` with:
   - `Overwrite`: `true`
   - `ArtifactMetadata`:
     ```json
     {
       "UserFacing": true,
       "RequestFeedback": false,
       "Summary": "Live token usage, models consumed, and 5-hour/weekly rolling quota for this conversation."
     }
     ```
   Never write `token_usage.md` directly via shell redirection, since
   `write_file` with `ArtifactMetadata` is what registers it in the
   **Artifacts** side pane.

3. **Chat response**:
   - **If `token_usage.md` was written**: Reply concisely with a 1-line
     headline containing the exact grand total tokens, models consumed,
     current context window size (and model maximum context size / `% used`
     when available, e.g. `Context: 174,929 / 1,048,576 (16.7%)`), and primary
     5-hour / weekly quota remaining, plus a clickable link
     `[token_usage.md](file://<Artifact Directory Path>/token_usage.md)` rather
     than duplicating the full tables in chat.
   - **If no `Artifact Directory Path` is available (or inline-only was
     requested)**: Present the returned Markdown report verbatim without
     modifying counts, percentages, reset times, or model identifiers, keeping
     the note that the currently in-flight assistant response is recorded once
     the turn completes.
