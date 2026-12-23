# Token Usage Plugin for Antigravity

Displays the total number of tokens consumed and every model used in the current
Antigravity conversation, including spawned subagents.

## Features

- **Per-model breakdown**: Lists every model identifier invoked in the
  conversation along with call count, uncached input tokens, cache read tokens,
  optional cache write tokens, output tokens, total tokens, and cache hit rate.
- **Exact Antigravity token accounting**: Treats `input_tokens` (uncached) and
  `cache_read_tokens` as disjoint counts (`total = input + cache_read + cache_write + output`),
  with optional `thinking_tokens` shown for reference without double-counting.
- **Latest context window size**: Reports the total context + output size of the
  most recent recorded model step.
- **Subagent aggregation**: Discovers `invoke_subagent` / `run_workflow` child
  conversations (including truncated log fallback via `transcript_full.jsonl`)
  and rolls them into combined totals while showing a main-vs-subagent table.
- **Zero dependencies**: Pure Python 3 standard library (Python 3.9+).

## Usage

### 1. Slash command / Skill

Invoke `/token-usage` in chat, or ask naturally:

> Show the total tokens and models consumed by this conversation.

### 2. MCP Tool (`token-usage-mcp`)

The plugin registers a read-only stdio MCP server exposing:

- `get_conversation_token_usage`
  - `conversation_id` *(string, optional)*: Target conversation UUID.
  - `transcript_path` *(string, optional)*: Explicit `transcript.jsonl` path.
  - `app_data_dir` *(string, optional)*: Override Antigravity app data root.
  - `include_subagents` *(boolean, default `true`)*: Aggregate subagent usage.
  - `format` *(`"markdown"` | `"json"` | `"text"`, default `"markdown"`)*: Output format.

### 3. Standalone CLI

```bash
# Auto-detects ANTIGRAVITY_CONVERSATION_ID / ANTIGRAVITY_APP_DATA_DIR
python3 scripts/token_usage.py

# Plain text, JSON, or single-line status format
python3 scripts/token_usage.py --format text
python3 scripts/token_usage.py --format json
python3 scripts/token_usage.py --format statusline

# Inspect a specific conversation without subagents
python3 scripts/token_usage.py --conversation-id <uuid> --no-subagents
```

### 4. Optional `agy` CLI Live Status Line

Display live token and model usage in the `agy` terminal status bar:

```text
/statusline python3 /path/to/token-usage/scripts/statusline.py
```

Example output:

```text
Tokens: 547.9k (in 102.6k | cache 436.7k | out 8.7k) | Models: gemini-pro-orchestrator-neon
```

## Installation & Validation

Workspace discovery is already enabled inside this repository via
`.agents/plugins.json`. To install globally across all workspaces:

```bash
agy plugin install /path/to/token-usage
```

To validate the plugin manifest and layout:

```bash
agy plugin validate --strict /path/to/token-usage
```

## Notes

- Counts reflect completed steps written to `transcript.jsonl`; the currently
  in-flight assistant response is recorded after the turn finishes.
- Inaccessible subagent transcripts (e.g., restricted by sandbox permissions)
  are listed under **Inaccessible Subagents** without failing the report.
