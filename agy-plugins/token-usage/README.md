# Token Usage Plugin for Antigravity

Displays the total number of tokens consumed, every model used in the current
Antigravity conversation (including spawned subagents), and the remaining
5-hour and weekly rolling account quota — in chat, as an interactive **side
panel** (`aux_pane`) in the Antigravity App, and as a pinned **Artifacts-tab
side-panel dashboard** (`token_usage.md`) on `antigravity.google.com` Remote
Control / headless `agy`.

## Features

- **Interactive side panel (MCP App)**: Serves a self-contained HTML/CSS/JS UI
  (`ui://token-usage/app.html`, `text/html;profile=mcp-app`) from
  `scripts/mcp_server.py` with an `aux_pane` entrypoint. Auto-opens when invoked
  in the Antigravity App, is also openable from the side pane **`+` menu**, and
  includes a **Subagents** toggle and on-demand **Refresh** button (no
  background polling).
- **Artifacts-tab side-panel fallback**: Supports `format: "artifact"` (rich
  GitHub Flavored Markdown with summary table, Unicode quota progress bars, and
  low-quota `[!WARNING]` alerts) written to
  `<Artifact Directory Path>/token_usage.md` so Remote Control
  (`antigravity.google.com`) and headless `agy` users get a persistent side
  panel in the **Artifacts** tab.
- **Per-model breakdown**: Lists every model identifier invoked in the
  conversation along with call count, uncached input tokens, cache read tokens,
  optional cache write tokens, output tokens, total tokens, and cache hit rate.
- **Exact Antigravity token accounting**: Treats `input_tokens` (uncached) and
  `cache_read_tokens` as disjoint counts (`total = input + cache_read + cache_write + output`),
  with optional `thinking_tokens` shown for reference without double-counting.
- **Context window size & model limit**: Reports the latest main-conversation
  context window size alongside the active model's maximum context capacity and
  percentage used (from `--max-context-tokens`, live `statusLine` stdin
  telemetry, `TOKEN_USAGE_MODEL_CONTEXT_LIMITS`, or the built-in model table),
  with a fill bar and `>= 80%` `/compact` warning in the Artifacts dashboard
  and side panel.
- **5-hour & weekly rolling quota**: Queries the official `agy usage --json`
  command (cached in-memory for 30s inside the MCP server) and renders
  remaining percentages, progress bars, and reset countdowns.
- **Subagent aggregation**: Discovers `invoke_subagent` / `run_workflow` child
  conversations (including truncated log fallback via `transcript_full.jsonl`)
  and rolls them into combined totals while showing a main-vs-subagent table.
- **Zero dependencies**: Pure Python 3 standard library (Python 3.9+) and a
  single-file vanilla HTML/CSS/JS MCP App (no `npm` or `pip` packages required).

## Usage

### 1. Slash command / Skill & Side Panel

Invoke `/token-usage` in chat, or ask naturally:

> Show the total tokens, models consumed, and remaining quota for this conversation.

- **Antigravity App**: Opens or updates the **Token Usage** tab in the
  auxiliary side pane (`aux_pane`) and writes/updates `token_usage.md` in the
  **Artifacts** pane.
- **Remote Control (`antigravity.google.com`) & Headless `agy`**: Because
  headless CLI daemons do not mount `ui://` MCP App iframes, `/token-usage`
  writes/updates `<Artifact Directory Path>/token_usage.md` as a user-facing
  artifact in the right-hand **Artifacts** side pane and replies in chat with
  a compact 1-line headline + link to `token_usage.md`. Re-running
  `/token-usage` refreshes the artifact in place.
- **Antigravity CLI (TUI) / IDE extensions**: Non-UI hosts display the Markdown
  report directly in chat when no Artifacts pane is active.

### 2. MCP Tool (`token-usage-mcp`)

The plugin registers a read-only stdio MCP server exposing:

- `get_conversation_token_usage`
  - `conversation_id` *(string, optional)*: Target conversation UUID.
  - `transcript_path` *(string, optional)*: Explicit `transcript.jsonl` path.
  - `app_data_dir` *(string, optional)*: Override Antigravity app data root.
  - `include_subagents` *(boolean, default `true`)*: Aggregate subagent usage.
  - `include_quota` *(boolean, default `true`)*: Query 5-hour/weekly quota via
    `agy usage --json` (cached for 30 seconds).
  - `force_refresh_quota` *(boolean, default `false`)*: Bypass the 30s cache.
  - `format` *(`"markdown"` | `"artifact"` | `"json"` | `"text"`, default `"markdown"`)*:
    Text output format (`"artifact"` renders the dashboard with Unicode quota
    progress bars and alerts for the Artifacts side pane).

And the UI resource:

- `ui://token-usage/app.html` (`text/html;profile=mcp-app`) — set
  `TOKEN_USAGE_APP_HTML` to point at an alternate file during UI development.

### 3. Standalone CLI

```bash
# Auto-detects ANTIGRAVITY_CONVERSATION_ID / ANTIGRAVITY_APP_DATA_DIR and queries quota
python3 scripts/token_usage.py

# Artifacts dashboard, plain text, JSON, or single-line status format
python3 scripts/token_usage.py --format artifact
python3 scripts/token_usage.py --format text
python3 scripts/token_usage.py --format json
python3 scripts/token_usage.py --format statusline

# Skip quota lookup or exclude subagents
python3 scripts/token_usage.py --no-quota --no-subagents

# Override the active model's maximum context window size (tokens)
python3 scripts/token_usage.py --max-context-tokens 256000

# All conversations active in the last 24 hours (default)
python3 scripts/token_usage.py --all

# Custom hour window, or current 5-hour / weekly rolling quota bucket
python3 scripts/token_usage.py --all 48
python3 scripts/token_usage.py --all 5h
python3 scripts/token_usage.py --all weekly
python3 scripts/token_usage.py --all --hours 5h --format text
```

### 4. Optional `agy` CLI Live Status Line

Display live token, context window (`Ctx: <used>/<max> (<pct>%)`), and model
usage in the `agy` terminal status bar (does **not** invoke `agy usage --json`
on status-line refresh ticks; reads `context_window.context_window_size` from
stdin when provided):

```text
/statusline /path/to/token-usage/scripts/statusline.py
```

Or add to `~/.gemini/antigravity-cli/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 /path/to/token-usage/scripts/statusline.py",
    "enabled": true
  }
}
```

## Account-Plan Quota Notes

- **Personal Google AI Pro / Ultra**: Shows both **5-hour** and **weekly**
  rolling quota buckets and reset countdowns per model group.
- **Personal Free / Google AI Plus**: Shows the weekly bucket only.
- **Google Workspace (Team Standard / Premium / PAYG)**: Consumer 5h/weekly
  buckets do not apply; displays the returned quota summary text instead.
- **BYOK (Gemini API key) / GCP PAYG / offline / sandboxed**: Degrades cleanly
  with a short **Quota unavailable** notice while still showing all token and
  model statistics.

## Installation, Reloading & Validation

Workspace discovery is enabled in this repository via `.agents/plugins.json`.
To install or update the global copy across all workspaces (`~/.gemini/config/plugins/token-usage`):

```bash
agy plugin install /path/to/token-usage
```
*(If `agy` reports it is already installed, run `agy plugin uninstall token-usage` first, then `agy plugin install /path/to/token-usage`.)*

If `token-usage_token-usage-mcp` was already running from an earlier version,
restart it from **MCP Servers** settings (or restart Antigravity) so the host
picks up `v1.2.0` (`format: "artifact"`, `resources`, and the `aux_pane`
entrypoint). You can also ask the running language server to restart just this
server:

```bash
curl -sf -H "Content-Type: application/json" \
  -H "x-codeium-csrf-token: ${ANTIGRAVITY_CSRF_TOKEN}" \
  -d '{"serverName": "token-usage_token-usage-mcp"}' \
  "http://${ANTIGRAVITY_LS_ADDRESS:-localhost:5387}/exa.language_server_pb.LanguageServerService/RefreshMcpServers"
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
- Set `TOKEN_USAGE_MODEL_CONTEXT_LIMITS` to a JSON object mapping model IDs or
  prefixes to positive integers (e.g., `{"my-model": 512000}`) to override
  built-in context window limits.
