---
name: token-usage
description: >-
  Displays the total number of tokens consumed (uncached input, cache read,
  optional cache write, output, grand total, cache hit rate, and latest context
  window size) and every model used by the current Antigravity conversation,
  including spawned subagents. Use when the user invokes /token-usage or asks
  how many tokens or which models the current conversation has consumed.
---

# Token Usage

Report exact token consumption and every model consumed by the current
Antigravity conversation from its `transcript.jsonl` log (plus any accessible
subagent transcripts).

## Steps

1. **Preferred — MCP tool**: Call `get_conversation_token_usage` (from the
   `token-usage-mcp` server), passing:
   - `conversation_id`: the current conversation ID from `<user_information>`
   - `app_data_dir`: the App Data Directory Path from `<user_information>`
   - `include_subagents`: `true` (unless the user explicitly asks to exclude subagents)
   - `format`: `"markdown"` (or `"json"` / `"text"` if requested)

2. **Fallback — CLI script**: If the MCP tool is unavailable, run
   [token_usage.py](../../scripts/token_usage.py) directly:
   ```bash
   python3 <path-to-token-usage-plugin>/scripts/token_usage.py
   ```
   The script automatically reads `ANTIGRAVITY_APP_DATA_DIR` and
   `ANTIGRAVITY_CONVERSATION_ID` from the environment. Pass
   `--conversation-id`, `--app-data-dir`, `--transcript-path`, `--no-subagents`,
   or `--format {markdown,text,json,statusline}` as needed.

3. **Display results verbatim**: Present the returned summary and per-model
   table directly to the user without modifying counts or model identifiers.
   Keep the note that the currently in-flight assistant response is recorded
   once the turn completes.
