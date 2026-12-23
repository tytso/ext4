#!/usr/bin/env python3
"""Zero-dependency stdio MCP server exposing Antigravity conversation token usage."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Mapping, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import token_usage  # noqa: E402

SERVER_NAME = "token-usage"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
TOOL_NAME = "get_conversation_token_usage"

TOOL_DEFINITION: Dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Return the total number of tokens consumed (uncached input, cache read, "
        "optional cache write, output, grand total, cache hit rate, and latest context size) "
        "and every model used by the current Antigravity conversation, optionally including "
        "spawned subagents. Pass conversation_id and app_data_dir from <user_information> "
        "(or transcript_path) for exact scoping."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "conversation_id": {
                "type": "string",
                "description": (
                    "UUID of the Antigravity conversation to inspect "
                    "(recommended: pass the current conversation ID from <user_information>)."
                ),
            },
            "transcript_path": {
                "type": "string",
                "description": "Explicit path to a conversation transcript.jsonl file.",
            },
            "app_data_dir": {
                "type": "string",
                "description": (
                    "Optional override for the Antigravity app data directory "
                    "(e.g. ~/.gemini/antigravity-cli)."
                ),
            },
            "include_subagents": {
                "type": "boolean",
                "description": "Include spawned subagent conversations in totals (default: true).",
                "default": True,
            },
            "format": {
                "type": "string",
                "enum": ["markdown", "json", "text"],
                "description": "Text presentation format for the tool result (default: markdown).",
                "default": "markdown",
            },
        },
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


def _jsonrpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _tool_error(message: str) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": f"Error: {message}"}],
        "isError": True,
    }


def _handle_tool_call(params: Mapping[str, Any]) -> Dict[str, Any]:
    name = params.get("name")
    if name != TOOL_NAME:
        return _tool_error(f"Unknown tool: {name!r}")

    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        return _tool_error("Tool arguments must be a JSON object.")

    allowed_keys = {
        "conversation_id",
        "transcript_path",
        "app_data_dir",
        "include_subagents",
        "format",
    }
    unknown = sorted(set(arguments.keys()) - allowed_keys)
    if unknown:
        return _tool_error(f"Unknown argument(s): {', '.join(unknown)}")

    conv_id = arguments.get("conversation_id")
    tx_path = arguments.get("transcript_path")
    app_data_dir = arguments.get("app_data_dir")
    include_subagents = arguments.get("include_subagents", True)
    fmt = arguments.get("format", "markdown")

    if conv_id is not None and not isinstance(conv_id, str):
        return _tool_error("conversation_id must be a string.")
    if tx_path is not None and not isinstance(tx_path, str):
        return _tool_error("transcript_path must be a string.")
    if app_data_dir is not None and not isinstance(app_data_dir, str):
        return _tool_error("app_data_dir must be a string.")
    if not isinstance(include_subagents, bool):
        return _tool_error("include_subagents must be a boolean.")
    if fmt not in ("markdown", "json", "text"):
        return _tool_error("format must be one of: markdown, json, text.")

    try:
        report = token_usage.analyze_conversation(
            transcript_path=tx_path or None,
            conversation_id=conv_id or None,
            app_data_dir=app_data_dir or None,
            include_subagents=include_subagents,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        return _tool_error(str(exc))

    if fmt == "json":
        rendered = token_usage.format_json(report)
    elif fmt == "text":
        rendered = token_usage.format_text(report)
    else:
        rendered = token_usage.format_markdown(report)

    return {
        "content": [{"type": "text", "text": rendered}],
        "structuredContent": report,
        "isError": False,
    }


def handle_message(msg: Any) -> Optional[Dict[str, Any]]:
    """Process a single JSON-RPC 2.0 message and return a response dict or None."""
    if not isinstance(msg, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object")

    has_id = "id" in msg
    req_id = msg.get("id")
    method = msg.get("method")

    # Notifications carry no id and must not receive a response.
    if not has_id:
        return None

    if not isinstance(method, str):
        return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method string")

    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        return _jsonrpc_error(req_id, -32602, "Invalid params: expected JSON object")

    if method == "initialize":
        requested_version = params.get("protocolVersion")
        protocol_version = (
            requested_version
            if isinstance(requested_version, str) and requested_version.strip()
            else DEFAULT_PROTOCOL_VERSION
        )
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": protocol_version,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": [TOOL_DEFINITION]})

    if method == "tools/call":
        return _jsonrpc_result(req_id, _handle_tool_call(params))

    if method == "resources/list":
        return _jsonrpc_result(req_id, {"resources": []})

    if method == "prompts/list":
        return _jsonrpc_result(req_id, {"prompts": []})

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def _write_message(response: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            _write_message(_jsonrpc_error(None, -32700, f"Parse error: {exc}"))
            continue
        try:
            response = handle_message(msg)
        except Exception as exc:  # pragma: no cover - defensive loop guard
            print(f"[token-usage mcp] internal error: {exc}", file=sys.stderr)
            req_id = msg.get("id") if isinstance(msg, dict) else None
            if isinstance(msg, dict) and "id" in msg:
                _write_message(_jsonrpc_error(req_id, -32603, f"Internal error: {exc}"))
            continue
        if response is not None:
            _write_message(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
