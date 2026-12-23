#!/usr/bin/env python3
"""Parse Antigravity conversation transcripts and report token/model usage.

Zero-dependency Python 3 (3.9+) module and CLI that computes uncached input,
cache read, optional cache write, output, thinking (informational), and total
tokens consumed per model for an Antigravity conversation, including any
spawned subagents whose transcripts are accessible.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)

SUBAGENT_TOOL_NAMES = frozenset({"invoke_subagent", "run_workflow"})

# Match a UUID near known conversation-ID markers in tool responses.
SUBAGENT_ID_CONTEXT_RE = re.compile(
    r"(?:conversation[_ ]?id|conversation://)[^0-9a-f]{0,24}"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)

# Matches <app_data>/brain/<conversation_id>/.system_generated/logs/transcript.jsonl
TRANSCRIPT_SUBPATH = Path(".system_generated") / "logs" / "transcript.jsonl"
TRANSCRIPT_FULL_SUBPATH = Path(".system_generated") / "logs" / "transcript_full.jsonl"

DEFAULT_APP_DATA_SUBDIRS = (
    "antigravity-cli",
    "antigravity",
    "antigravity-ide",
)

DEFAULT_ALL_HOURS = 24.0
_ALL_DEFAULT_SENTINEL = "__DEFAULT__"
BUCKET_WINDOW_ALIASES: Dict[str, str] = {
    "5h": "5h",
    "5hr": "5h",
    "5-hour": "5h",
    "5hour": "5h",
    "weekly": "weekly",
    "week": "weekly",
}
BUCKET_DURATIONS: Dict[str, timedelta] = {
    "5h": timedelta(hours=5),
    "weekly": timedelta(days=7),
}
PBTXT_TITLE_RE = re.compile(r'(?:^|\s)title\s*:\s*"((?:[^"\\]|\\.)*)"')

CONTEXT_WARNING_PERCENT = 80.0

# Known model maximum context window sizes (tokens), ordered specific-before-general.
MODEL_MAX_CONTEXT_PREFIXES: Tuple[Tuple[str, int], ...] = (
    ("gemini-1.5-pro", 2_097_152),
    ("gemini-4-neon", 1_048_576),
    ("gemini-4-carbon", 1_048_576),
    ("gemini-4-hydrogen", 1_048_576),
    ("gemini-helium", 1_048_576),
    ("gemini-pro-orchestrator", 1_048_576),
    ("gemini-flash-worker", 1_048_576),
    ("gemini-3", 1_048_576),
    ("gemini-2.5", 1_048_576),
    ("gemini-2.0", 1_048_576),
    ("gemini-1.5-flash", 1_048_576),
    ("claude-opus-5-5", 1_000_000),
    ("claude-sonnet-5-5", 1_000_000),
    ("claude-opus-4-6", 1_000_000),
    ("claude-sonnet-4-6", 1_000_000),
    ("claude-opus-4", 200_000),
    ("claude-sonnet-4", 200_000),
    ("claude-haiku-4", 200_000),
    ("claude-3-", 200_000),
    ("gpt-4.1", 1_047_576),
    ("gpt-5", 400_000),
    ("gpt-4o", 128_000),
    ("gpt-oss", 128_000),
    ("o1", 200_000),
    ("o3", 200_000),
    ("o4", 200_000),
)


def _parse_env_model_context_limits(
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, int]:
    """Parse TOKEN_USAGE_MODEL_CONTEXT_LIMITS JSON mapping into {prefix: positive int}."""
    environ = env if env is not None else os.environ
    raw = environ.get("TOKEN_USAGE_MODEL_CONTEXT_LIMITS")
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, Mapping):
        return {}
    limits: Dict[str, int] = {}
    for key, val in parsed.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            continue
        limits[key.strip().lower()] = val
    return limits


def resolve_model_max_context(
    model: Optional[str],
    override_max_tokens: Optional[int] = None,
    runtime_max_tokens: Optional[int] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """Resolve maximum context window tokens and source for the given model."""
    if override_max_tokens is not None:
        if isinstance(override_max_tokens, bool) or not isinstance(override_max_tokens, int) or override_max_tokens <= 0:
            raise ValueError(
                f"max_context_tokens must be a positive integer, got {override_max_tokens!r}"
            )
        return override_max_tokens, "override"

    if (
        runtime_max_tokens is not None
        and not isinstance(runtime_max_tokens, bool)
        and isinstance(runtime_max_tokens, int)
        and runtime_max_tokens > 0
    ):
        return runtime_max_tokens, "runtime"

    model_key = model.strip().lower() if isinstance(model, str) and model.strip() else ""
    if not model_key:
        return None, None

    env_limits = _parse_env_model_context_limits(env)
    if env_limits:
        if model_key in env_limits:
            return env_limits[model_key], "env_override"
        best_prefix: Optional[str] = None
        for prefix in env_limits:
            if model_key.startswith(prefix):
                if best_prefix is None or len(prefix) > len(best_prefix):
                    best_prefix = prefix
        if best_prefix is not None:
            return env_limits[best_prefix], "env_override"

    for prefix, limit in MODEL_MAX_CONTEXT_PREFIXES:
        if model_key.startswith(prefix):
            return limit, "known_model_table"

    return None, None


def build_context_window_info(
    used_tokens: int,
    input_tokens: int,
    model: Optional[str],
    max_tokens: Optional[int] = None,
    source: Optional[str] = None,
    runtime_used_percent: Optional[float] = None,
) -> Dict[str, Any]:
    """Build structured context window utilization metadata."""
    used = max(0, int(used_tokens or 0))
    inp = max(0, int(input_tokens or 0))
    out = max(0, used - inp)
    if max_tokens is not None and max_tokens > 0:
        if used > 0 or runtime_used_percent is None:
            used_percent: Optional[float] = round((used / max_tokens) * 100.0, 1)
        else:
            used_percent = round(float(runtime_used_percent), 1)
        remaining_tokens: Optional[int] = max(0, max_tokens - used)
    else:
        used_percent = (
            round(float(runtime_used_percent), 1)
            if runtime_used_percent is not None
            else None
        )
        remaining_tokens = None
    return {
        "used_tokens": used,
        "input_tokens": inp,
        "output_tokens": out,
        "max_tokens": max_tokens,
        "used_percent": used_percent,
        "remaining_tokens": remaining_tokens,
        "model": model,
        "source": source,
    }


def find_agy_executable(
    agy_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Locate an executable agy CLI binary, or return None if unavailable."""
    environ = env if env is not None else os.environ
    home = Path(environ.get("HOME") or str(Path.home()))
    candidates: List[str] = []

    if agy_bin:
        candidates.append(agy_bin)
    env_agy_bin = environ.get("AGY_BIN")
    if env_agy_bin:
        candidates.append(env_agy_bin)
    env_agentapi = environ.get("ANTIGRAVITY_AGENTAPI_EXE")
    if env_agentapi:
        candidates.append(env_agentapi)

    which_path = shutil.which("agy", path=environ.get("PATH") if env is not None else None)
    if which_path:
        candidates.append(which_path)

    candidates.append(str(home / ".local" / "bin" / "agy"))
    candidates.append("/usr/local/bin/agy")

    seen: Set[str] = set()
    for raw in candidates:
        expanded = str(Path(raw).expanduser())
        norm = os.path.normpath(expanded)
        if norm in seen:
            continue
        seen.add(norm)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    return None


def _utc_now(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_resets_in(delta_seconds: float) -> str:
    if delta_seconds <= 0:
        return "now"
    if delta_seconds < 60:
        return "<1m"
    total_minutes = int(delta_seconds // 60)
    if total_minutes < 60:
        return f"{total_minutes}m"
    hours, mins = divmod(total_minutes, 60)
    if hours < 24:
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    days, rem_hours = divmod(hours, 24)
    return f"{days}d {rem_hours}h" if rem_hours else f"{days}d"


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_timestamp(raw_ts: Any) -> Optional[datetime]:
    if not isinstance(raw_ts, str):
        return None
    text = raw_ts.strip()
    if not text:
        return None
    iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    # Ignore epoch sentinel values emitted for uninitialized buckets.
    if dt.year <= 1971:
        return None
    return dt


def _parse_reset_time(raw_ts: Any, now: datetime) -> Tuple[Optional[str], Optional[str]]:
    dt = _parse_iso_timestamp(raw_ts)
    if dt is None:
        return None, None
    formatted = _format_utc_iso(dt)
    resets_in = _format_resets_in((dt - now).total_seconds())
    return formatted, resets_in


def parse_time_window_spec(raw: Optional[str]) -> Dict[str, Any]:
    """Parse a CLI time window spec (positive hours, '5h', or 'weekly')."""
    if raw is None or raw == _ALL_DEFAULT_SENTINEL:
        return {"mode": "hours", "spec": "24", "hours": DEFAULT_ALL_HOURS}
    if not isinstance(raw, str):
        raise ValueError(
            f"Invalid time window {raw!r}: expected a positive number of hours, '5h', or 'weekly'."
        )
    text = raw.strip()
    if not text:
        raise ValueError(
            f"Invalid time window {raw!r}: expected a positive number of hours, '5h', or 'weekly'."
        )
    lowered = text.lower()
    if lowered in BUCKET_WINDOW_ALIASES:
        canonical = BUCKET_WINDOW_ALIASES[lowered]
        hours = BUCKET_DURATIONS[canonical].total_seconds() / 3600.0
        return {"mode": canonical, "spec": canonical, "hours": hours}
    try:
        val = float(text)
    except ValueError as exc:
        raise ValueError(
            f"Invalid time window {raw!r}: expected a positive number of hours, '5h', or 'weekly'."
        ) from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError(
            f"Invalid time window {raw!r}: expected a positive number of hours, '5h', or 'weekly'."
        )
    return {"mode": "hours", "spec": f"{val:g}", "hours": val}


def resolve_time_window(
    spec: Optional[str],
    quota_data: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
    no_quota: bool = False,
) -> Tuple[Dict[str, Any], datetime, datetime]:
    """Resolve a time window spec into JSON-safe metadata and UTC (since, until) bounds."""
    until_dt = _utc_now(now)
    parsed = parse_time_window_spec(spec)
    mode = parsed["mode"]

    if mode == "hours":
        hours = float(parsed["hours"])
        since_dt = until_dt - timedelta(hours=hours)
        unit = "hour" if hours == 1.0 else "hours"
        label = f"Last {hours:g} {unit}"
        return (
            {
                "spec": parsed["spec"],
                "mode": "hours",
                "label": label,
                "hours": hours,
                "since": _format_utc_iso(since_dt),
                "until": _format_utc_iso(until_dt),
                "reset_time": None,
                "bucket_groups": [],
                "fallback_reason": None,
            },
            since_dt,
            until_dt,
        )

    duration = BUCKET_DURATIONS[mode]
    duration_label = "5 hours" if mode == "5h" else "7 days (168 hours)"
    label = (
        "Current 5-Hour Rolling Bucket"
        if mode == "5h"
        else "Current Weekly Rolling Bucket"
    )

    all_matching: List[Dict[str, Any]] = []
    active_matching: List[Dict[str, Any]] = []
    if quota_data is not None and quota_data.get("available"):
        for group in quota_data.get("groups") or []:
            if not isinstance(group, Mapping):
                continue
            group_name = str(group.get("name") or "Quota").strip() or "Quota"
            for bucket in group.get("buckets") or []:
                if not isinstance(bucket, Mapping):
                    continue
                if str(bucket.get("window") or "").strip().lower() != mode:
                    continue
                reset_dt = _parse_iso_timestamp(bucket.get("reset_time"))
                if reset_dt is None:
                    continue
                start_dt = reset_dt - duration
                raw_frac = bucket.get("remaining_fraction", 1.0)
                if isinstance(raw_frac, bool) or not isinstance(raw_frac, (int, float)):
                    frac = 1.0
                else:
                    frac = max(0.0, min(1.0, float(raw_frac)))
                raw_pct = bucket.get("remaining_percent")
                if isinstance(raw_pct, bool) or not isinstance(raw_pct, (int, float)):
                    rem_pct = round(frac * 100.0, 1)
                else:
                    rem_pct = float(raw_pct)
                entry = {
                    "group": group_name,
                    "window": mode,
                    "remaining_percent": rem_pct,
                    "start_dt": start_dt,
                    "reset_dt": reset_dt,
                    "since": _format_utc_iso(start_dt),
                    "reset_time": _format_utc_iso(reset_dt),
                    "resets_in": _format_resets_in((reset_dt - until_dt).total_seconds()),
                }
                all_matching.append(entry)
                if frac < 1.0 or (start_dt < until_dt - timedelta(seconds=60) and reset_dt >= until_dt):
                    active_matching.append(entry)

    def _public_bucket_groups(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {
                "group": e["group"],
                "window": e["window"],
                "remaining_percent": e["remaining_percent"],
                "since": e["since"],
                "reset_time": e["reset_time"],
                "resets_in": e["resets_in"],
            }
            for e in entries
        ]

    selected = active_matching if active_matching else all_matching
    if selected:
        selected.sort(key=lambda e: (e["start_dt"], e["reset_dt"], e["group"]))
        since_dt = min(selected[0]["start_dt"], until_dt)
        reset_time = selected[0]["reset_time"]
        bucket_groups = _public_bucket_groups(selected)
        fallback_reason: Optional[str] = None
    else:
        since_dt = until_dt - duration
        reset_time = None
        bucket_groups = []
        if no_quota:
            fallback_reason = f"--no-quota specified; using trailing {duration_label}"
        elif quota_data is not None and not quota_data.get("available"):
            err = quota_data.get("error") or "unknown error"
            fallback_reason = f"quota unavailable ({err}); using trailing {duration_label}"
        else:
            fallback_reason = (
                f"no {mode} quota bucket reported by agy usage; using trailing {duration_label}"
            )

    hours = max(0.0, (until_dt - since_dt).total_seconds() / 3600.0)
    return (
        {
            "spec": parsed["spec"],
            "mode": mode,
            "label": label,
            "hours": round(hours, 2),
            "since": _format_utc_iso(since_dt),
            "until": _format_utc_iso(until_dt),
            "reset_time": reset_time,
            "bucket_groups": bucket_groups,
            "fallback_reason": fallback_reason,
        },
        since_dt,
        until_dt,
    )


def _window_sort_key(window: str, idx: int) -> Tuple[int, int]:
    lowered = window.lower()
    if lowered == "5h":
        return (0, idx)
    if lowered == "weekly":
        return (1, idx)
    return (2, idx)


def _window_label(window: str, fallback_name: str) -> str:
    lowered = window.lower()
    if lowered == "5h":
        return "5-Hour"
    if lowered == "weekly":
        return "Weekly"
    return fallback_name or window or "Quota"


def _unavailable_quota(error: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    ts = _utc_now(now)
    return {
        "available": False,
        "source": "agy usage --json",
        "fetched_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "description": None,
        "summary_text": None,
        "groups": [],
        "error": error,
    }


def _clean_subprocess_error(output: str, returncode: int) -> str:
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    for line in lines:
        if line.startswith("Failed to start:"):
            msg = line
            return msg[:177] + "..." if len(msg) > 180 else msg
    for line in reversed(lines):
        if "read-only file system" in line.lower():
            msg = line
            return msg[:177] + "..." if len(msg) > 180 else msg
    if lines:
        msg = lines[-1]
        return msg[:177] + "..." if len(msg) > 180 else msg
    return f"agy usage exited with status {returncode}"


def parse_agy_usage_json(
    payload: Any,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Normalize JSON output from `agy usage --json` into a structured quota dict."""
    ts = _utc_now(now)
    if not isinstance(payload, Mapping):
        return _unavailable_quota("Unexpected non-object quota JSON payload", now=ts)

    status = payload.get("status")
    if isinstance(status, str) and status and status.upper() != "SUCCESS":
        err = payload.get("error") or payload.get("response") or f"status={status}"
        return _unavailable_quota(str(err).strip()[:180], now=ts)

    command = payload.get("command")
    data: Optional[Mapping[str, Any]] = None
    if isinstance(command, Mapping) and isinstance(command.get("data"), Mapping):
        data = command["data"]
    elif isinstance(payload.get("data"), Mapping):
        data = payload["data"]

    data_desc: Optional[str] = None
    raw_groups: List[Any] = []
    if data is not None:
        raw_desc = data.get("description")
        if isinstance(raw_desc, str) and raw_desc.strip():
            data_desc = raw_desc.strip()
        if isinstance(data.get("groups"), list):
            raw_groups = data["groups"]

    normalized_groups: List[Dict[str, Any]] = []
    for group in raw_groups:
        if not isinstance(group, Mapping):
            continue
        group_name = str(group.get("name") or "Quota").strip() or "Quota"
        raw_group_desc = group.get("description")
        group_desc = raw_group_desc.strip() if isinstance(raw_group_desc, str) and raw_group_desc.strip() else None
        raw_buckets = group.get("buckets")
        if not isinstance(raw_buckets, list):
            raw_buckets = []

        indexed_buckets: List[Tuple[Tuple[int, int], Dict[str, Any]]] = []
        for idx, bucket in enumerate(raw_buckets):
            if not isinstance(bucket, Mapping):
                continue
            raw_frac = bucket.get("remaining_fraction")
            if isinstance(raw_frac, bool) or not isinstance(raw_frac, (int, float)):
                continue
            frac = max(0.0, min(1.0, float(raw_frac)))
            remaining_percent = round(frac * 100.0, 1)
            used_percent = round((1.0 - frac) * 100.0, 1)
            window = str(bucket.get("window") or "").strip()
            bucket_name = str(bucket.get("name") or "").strip()
            bucket_id = str(bucket.get("id") or "").strip() or None
            raw_b_desc = bucket.get("description")
            bucket_desc = (
                raw_b_desc.strip()
                if isinstance(raw_b_desc, str) and raw_b_desc.strip()
                else None
            )
            reset_time, resets_in = _parse_reset_time(bucket.get("reset_time"), ts)

            indexed_buckets.append(
                (
                    _window_sort_key(window, idx),
                    {
                        "id": bucket_id,
                        "name": bucket_name or _window_label(window, ""),
                        "description": bucket_desc,
                        "window": window or "other",
                        "window_label": _window_label(window, bucket_name),
                        "remaining_fraction": frac,
                        "remaining_percent": remaining_percent,
                        "used_percent": used_percent,
                        "reset_time": reset_time,
                        "resets_in": resets_in,
                    },
                )
            )

        indexed_buckets.sort(key=lambda item: item[0])
        normalized_groups.append(
            {
                "name": group_name,
                "description": group_desc,
                "buckets": [item[1] for item in indexed_buckets],
            }
        )

    raw_response = payload.get("response")
    summary_text = (
        raw_response.strip()
        if isinstance(raw_response, str) and raw_response.strip()
        else None
    )

    return {
        "available": True,
        "source": "agy usage --json",
        "fetched_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "description": data_desc,
        "summary_text": summary_text,
        "groups": normalized_groups,
        "error": None,
    }


def _extract_json_object(stdout: str) -> Optional[Any]:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def fetch_quota_usage(
    agy_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout_seconds: float = 8.0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fetch 5-hour and weekly rolling quota via `agy usage --json`."""
    ts = _utc_now(now)
    exe = find_agy_executable(agy_bin=agy_bin, env=env)
    if not exe:
        return _unavailable_quota("agy executable not found", now=ts)

    try:
        proc = subprocess.run(
            [exe, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            env=dict(env) if env is not None else None,
        )
    except subprocess.TimeoutExpired:
        return _unavailable_quota(f"agy usage timed out after {timeout_seconds:g}s", now=ts)
    except OSError as exc:
        return _unavailable_quota(f"Failed to execute agy usage: {exc}", now=ts)

    if proc.returncode != 0:
        combined_err = (proc.stderr or "") + "\n" + (proc.stdout or "")
        return _unavailable_quota(
            _clean_subprocess_error(combined_err, proc.returncode),
            now=ts,
        )

    payload = _extract_json_object(proc.stdout)
    if payload is None:
        return _unavailable_quota("agy usage --json returned non-JSON output", now=ts)

    return parse_agy_usage_json(payload, now=ts)


def _safe_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def _validate_conversation_id(conversation_id: str) -> str:
    cid = conversation_id.strip()
    if not cid:
        raise ValueError("conversation_id must not be empty")
    if "\x00" in cid:
        raise ValueError(f"Invalid conversation_id: {conversation_id!r}")
    p = Path(cid)
    if p.is_absolute() or ".." in p.parts or "/" in cid or "\\" in cid:
        raise ValueError(
            f"Invalid conversation_id (must be a single identifier, not a path): {conversation_id!r}"
        )
    return cid


def _candidate_app_data_dirs(
    app_data_dir: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[Path]:
    environ = env if env is not None else os.environ
    raw: List[str] = []
    if app_data_dir:
        raw.append(app_data_dir)
    env_dir = environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if env_dir:
        raw.append(env_dir)
    home = Path(environ.get("HOME") or str(Path.home()))
    gemini_dir = home / ".gemini"
    for subdir in DEFAULT_APP_DATA_SUBDIRS:
        raw.append(str(gemini_dir / subdir))

    seen: Set[str] = set()
    out: List[Path] = []
    for entry in raw:
        expanded = Path(entry).expanduser()
        key = os.path.normpath(str(expanded))
        if key not in seen:
            seen.add(key)
            out.append(expanded)
    return out


def _target_app_data_dirs(
    app_data_dir: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[Path]:
    """Return app data roots to scan; explicit app_data_dir scopes exclusively to it."""
    if app_data_dir:
        return [Path(app_data_dir).expanduser()]
    return _candidate_app_data_dirs(app_data_dir=None, env=env)


def _unescape_pbtxt_string(raw: str) -> str:
    """Decode protobuf text-format string escapes (including octal UTF-8 bytes)."""
    buf = bytearray()
    i = 0
    length = len(raw)
    simple_escapes = {
        "n": ord("\n"),
        "r": ord("\r"),
        "t": ord("\t"),
        "a": ord("\a"),
        "b": ord("\b"),
        "f": ord("\f"),
        "v": ord("\v"),
        '"': ord('"'),
        "'": ord("'"),
        "\\": ord("\\"),
    }
    while i < length:
        ch = raw[i]
        if ch != "\\" or i + 1 >= length:
            buf.extend(ch.encode("utf-8"))
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt in simple_escapes:
            buf.append(simple_escapes[nxt])
            i += 2
        elif nxt in "01234567":
            j = i + 1
            while j < length and j < i + 4 and raw[j] in "01234567":
                j += 1
            buf.append(int(raw[i + 1 : j], 8) & 0xFF)
            i = j
        elif nxt in ("x", "X") and i + 2 < length:
            j = i + 2
            while j < length and j < i + 4 and raw[j] in "0123456789abcdefABCDEF":
                j += 1
            if j > i + 2:
                buf.append(int(raw[i + 2 : j], 16) & 0xFF)
                i = j
            else:
                buf.extend(nxt.encode("utf-8"))
                i += 2
        else:
            buf.extend(nxt.encode("utf-8"))
            i += 2
    return bytes(buf).decode("utf-8", errors="replace")


def _read_annotation_title(
    app_data_dir: Optional[Path],
    conversation_id: str,
) -> Optional[str]:
    if app_data_dir is None:
        return None
    try:
        cid = _validate_conversation_id(conversation_id)
    except ValueError:
        return None
    ann_path = app_data_dir / "annotations" / f"{cid}.pbtxt"
    try:
        if not ann_path.is_file():
            return None
        text = ann_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = PBTXT_TITLE_RE.search(text)
    if not match:
        return None
    title = _unescape_pbtxt_string(match.group(1)).strip()
    return title or None


def _load_db_conversation_metadata(
    app_data_dir: Path,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Read conversation titles and parent links from conversation_summaries.db."""
    db_path = app_data_dir / "conversation_summaries.db"
    try:
        if not db_path.is_file():
            return {}, {}
        base_uri = db_path.resolve().as_uri()
    except OSError:
        return {}, {}

    def _query(uri: str) -> Tuple[Dict[str, str], Dict[str, str]]:
        titles: Dict[str, str] = {}
        parents: Dict[str, str] = {}
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            try:
                rows = con.execute(
                    "SELECT conversation_id, title, parent_conversation_id "
                    "FROM conversation_summaries"
                ).fetchall()
                for cid, title, parent_id in rows:
                    if not isinstance(cid, str) or not cid.strip():
                        continue
                    key = cid.strip().lower()
                    if isinstance(title, str) and title.strip():
                        titles[key] = title.strip()
                    if isinstance(parent_id, str) and parent_id.strip():
                        parents[key] = parent_id.strip().lower()
            except sqlite3.Error:
                pass
            try:
                rows = con.execute(
                    "SELECT conversation_id, parent_id FROM conversation_parents"
                ).fetchall()
                for cid, parent_id in rows:
                    if (
                        isinstance(cid, str)
                        and cid.strip()
                        and isinstance(parent_id, str)
                        and parent_id.strip()
                    ):
                        parents.setdefault(cid.strip().lower(), parent_id.strip().lower())
            except sqlite3.Error:
                pass
        finally:
            con.close()
        return titles, parents

    try:
        return _query(f"{base_uri}?mode=ro")
    except sqlite3.OperationalError:
        try:
            return _query(f"{base_uri}?mode=ro&immutable=1")
        except (sqlite3.Error, OSError):
            return {}, {}
    except (sqlite3.Error, OSError):
        return {}, {}


def _resolve_conversation_name(
    app_data_dir: Optional[Path],
    conversation_id: str,
    db_titles: Mapping[str, str],
) -> str:
    ann_title = _read_annotation_title(app_data_dir, conversation_id)
    if ann_title:
        return ann_title
    db_title = db_titles.get(conversation_id.lower())
    if db_title:
        return db_title
    return "(untitled)"


def _derive_conversation_id_and_brain(path: Path) -> Tuple[Optional[str], Optional[Path]]:
    # Expected layout: <app_data>/brain/<id>/.system_generated/logs/transcript.jsonl
    parts = path.parts
    if (
        len(parts) >= 5
        and parts[-1] in ("transcript.jsonl", "transcript_full.jsonl")
        and parts[-2] == "logs"
        and parts[-3] == ".system_generated"
    ):
        conv_dir = path.parents[2]
        brain_dir = conv_dir.parent
        if brain_dir.name == "brain":
            return conv_dir.name, brain_dir
        return conv_dir.name, brain_dir
    return None, None


def resolve_transcript_path(
    transcript_path: Optional[str] = None,
    conversation_id: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Path, Optional[str], Optional[Path], str]:
    """Locate the target transcript.jsonl file.

    Returns (transcript_file, conversation_id, brain_dir, resolved_by).
    Raises FileNotFoundError when no matching transcript exists.
    """
    environ = env if env is not None else os.environ
    app_dirs = _candidate_app_data_dirs(app_data_dir=app_data_dir, env=environ)

    # 1. Explicit transcript_path
    if transcript_path:
        candidate = Path(transcript_path).expanduser().resolve()
        if not candidate.is_file():
            raise FileNotFoundError(f"Transcript file not found: {candidate}")
        cid, brain_dir = _derive_conversation_id_and_brain(candidate)
        return candidate, cid, brain_dir, "explicit_transcript_path"

    # 2. Explicit conversation_id
    if conversation_id:
        cid = _validate_conversation_id(conversation_id)
        for root in app_dirs:
            brain_dir = root / "brain"
            candidate = brain_dir / cid / TRANSCRIPT_SUBPATH
            if candidate.is_file():
                return candidate.resolve(), cid, brain_dir.resolve(), "conversation_id"
        searched = ", ".join(str(r / "brain" / cid / TRANSCRIPT_SUBPATH) for r in app_dirs)
        raise FileNotFoundError(
            f"No transcript found for conversation '{cid}'. Searched: {searched}"
        )

    # 3. Environment variable ANTIGRAVITY_TRANSCRIPT_PATH
    env_tx = environ.get("ANTIGRAVITY_TRANSCRIPT_PATH")
    if env_tx:
        candidate = Path(env_tx).expanduser().resolve()
        if candidate.is_file():
            cid, brain_dir = _derive_conversation_id_and_brain(candidate)
            return candidate, cid, brain_dir, "env_transcript_path"

    # 4. Environment variable ANTIGRAVITY_CONVERSATION_ID
    env_cid = environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if env_cid:
        cid = _validate_conversation_id(env_cid)
        for root in app_dirs:
            brain_dir = root / "brain"
            candidate = brain_dir / cid / TRANSCRIPT_SUBPATH
            if candidate.is_file():
                return candidate.resolve(), cid, brain_dir.resolve(), "env_conversation_id"

    # 5. Fallback: most recently modified transcript across known app data roots
    newest: Optional[Tuple[float, Path, str, Path]] = None
    for root in app_dirs:
        brain_dir = root / "brain"
        if not brain_dir.is_dir():
            continue
        try:
            entries = list(brain_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            candidate = entry / TRANSCRIPT_SUBPATH
            try:
                if candidate.is_file():
                    mtime = candidate.stat().st_mtime
                    if newest is None or mtime > newest[0]:
                        newest = (mtime, candidate.resolve(), entry.name, brain_dir.resolve())
            except OSError:
                continue

    if newest is not None:
        _, tx_path, cid, brain_dir = newest
        return tx_path, cid, brain_dir, "most_recent"

    searched_roots = ", ".join(str(r / "brain") for r in app_dirs)
    raise FileNotFoundError(
        f"Could not locate any Antigravity transcript. Searched brain directories: {searched_roots}"
    )


def _read_jsonl_steps(path: Path) -> Tuple[List[Dict[str, Any]], int]:
    """Read JSONL records, deduplicating repeated integer step_index values.

    When step_index repeats, the latest record wins while keeping first-seen
    ordering. Blank lines are skipped and malformed/torn lines are counted.
    """
    records: List[Dict[str, Any]] = []
    index_to_pos: Dict[int, int] = {}
    malformed = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                malformed += 1
                continue
            if not isinstance(obj, dict):
                malformed += 1
                continue

            step_idx = obj.get("step_index")
            if isinstance(step_idx, int) and not isinstance(step_idx, bool):
                existing = index_to_pos.get(step_idx)
                if existing is not None:
                    records[existing] = obj
                else:
                    index_to_pos[step_idx] = len(records)
                    records.append(obj)
            else:
                records.append(obj)

    return records, malformed


def _first_present_int(mapping: Mapping[str, Any], keys: Tuple[str, ...]) -> Optional[int]:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            parsed = _safe_int(mapping[key])
            if parsed is not None:
                return parsed
    return None


def _extract_usage_record(step: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    nested = step.get("usage")
    if not isinstance(nested, Mapping):
        alt = step.get("token_usage")
        nested = alt if isinstance(alt, Mapping) else {}

    input_raw = _first_present_int(step, ("input_tokens",))
    if input_raw is None:
        input_raw = _first_present_int(nested, ("input_tokens", "prompt_tokens"))

    cache_read_raw = _first_present_int(step, ("cache_read_tokens", "cache_read_input_tokens"))
    if cache_read_raw is None:
        cache_read_raw = _first_present_int(
            nested, ("cache_read_tokens", "cache_read_input_tokens", "cached_tokens")
        )

    cache_create_raw = _first_present_int(
        step,
        ("cache_creation_tokens", "cache_write_tokens", "cache_creation_input_tokens"),
    )
    if cache_create_raw is None:
        cache_create_raw = _first_present_int(
            nested,
            ("cache_creation_tokens", "cache_write_tokens", "cache_creation_input_tokens"),
        )

    output_raw = _first_present_int(step, ("output_tokens",))
    if output_raw is None:
        output_raw = _first_present_int(nested, ("output_tokens", "completion_tokens"))

    thinking_raw = _first_present_int(step, ("thinking_tokens", "reasoning_tokens"))
    if thinking_raw is None:
        thinking_raw = _first_present_int(nested, ("thinking_tokens", "reasoning_tokens"))

    has_any_token_field = any(
        val is not None
        for val in (input_raw, cache_read_raw, cache_create_raw, output_raw, thinking_raw)
    )

    model_raw = step.get("model")
    if not isinstance(model_raw, str) or not model_raw.strip():
        nested_model = nested.get("model")
        model_raw = nested_model if isinstance(nested_model, str) else ""
    model = model_raw.strip()

    is_planner_with_model = step.get("type") == "PLANNER_RESPONSE" and bool(model)
    if not has_any_token_field and not is_planner_with_model:
        return None

    if not model:
        model = "unknown"

    input_tokens = max(0, input_raw or 0)
    cache_read_tokens = max(0, cache_read_raw or 0)
    cache_creation_tokens = max(0, cache_create_raw or 0)
    output_tokens = max(0, output_raw or 0)
    thinking_tokens = max(0, thinking_raw or 0)

    # In Antigravity transcripts, input_tokens is uncached input (disjoint from
    # cache_read_tokens and cache_creation_tokens). thinking_tokens is tracked
    # for display only and not added again because output_tokens includes it.
    total_input_tokens = input_tokens + cache_read_tokens + cache_creation_tokens
    total_tokens = total_input_tokens + output_tokens
    created_at = step.get("created_at") if isinstance(step.get("created_at"), str) else None

    return {
        "step_index": step.get("step_index"),
        "model": model,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_input_tokens": total_input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "total_tokens": total_tokens,
        "created_at": created_at,
    }


def _cache_hit_rate(input_tokens: int, cache_read_tokens: int) -> float:
    denom = input_tokens + cache_read_tokens
    if denom <= 0:
        return 0.0
    return round((cache_read_tokens / denom) * 100.0, 1)


def _new_model_bucket(model: str, created_at: Optional[str]) -> Dict[str, Any]:
    return {
        "model": model,
        "calls": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "total_input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "total_tokens": 0,
        "cache_hit_rate": 0.0,
        "first_seen": created_at,
        "last_seen": created_at,
    }


def _merge_bucket_values(target: Dict[str, Any], rec: Mapping[str, Any]) -> None:
    target["calls"] += rec.get("calls", 1)
    target["input_tokens"] += rec["input_tokens"]
    target["cache_read_tokens"] += rec["cache_read_tokens"]
    target["cache_creation_tokens"] += rec["cache_creation_tokens"]
    target["total_input_tokens"] += rec["total_input_tokens"]
    target["output_tokens"] += rec["output_tokens"]
    target["thinking_tokens"] += rec["thinking_tokens"]
    target["total_tokens"] += rec["total_tokens"]
    target["cache_hit_rate"] = _cache_hit_rate(
        target["input_tokens"], target["cache_read_tokens"]
    )
    ts_first = rec.get("first_seen") or rec.get("created_at")
    ts_last = rec.get("last_seen") or rec.get("created_at")
    if ts_first and not target["first_seen"]:
        target["first_seen"] = ts_first
    if ts_last:
        target["last_seen"] = ts_last


def _aggregate_models(model_lists: Iterable[List[Dict[str, Any]]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    buckets: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    for model_list in model_lists:
        for item in model_list:
            model = item["model"]
            if model not in buckets:
                buckets[model] = _new_model_bucket(model, item.get("first_seen"))
                order.append(model)
            _merge_bucket_values(buckets[model], item)

    models = [buckets[m] for m in order]
    totals = _totals_from_models(models)
    return models, totals


def _totals_from_models(models: List[Dict[str, Any]]) -> Dict[str, Any]:
    calls = sum(m["calls"] for m in models)
    input_tokens = sum(m["input_tokens"] for m in models)
    cache_read_tokens = sum(m["cache_read_tokens"] for m in models)
    cache_creation_tokens = sum(m["cache_creation_tokens"] for m in models)
    total_input_tokens = sum(m["total_input_tokens"] for m in models)
    output_tokens = sum(m["output_tokens"] for m in models)
    thinking_tokens = sum(m["thinking_tokens"] for m in models)
    total_tokens = sum(m["total_tokens"] for m in models)
    return {
        "calls": calls,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_input_tokens": total_input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "total_tokens": total_tokens,
        "cache_hit_rate": _cache_hit_rate(input_tokens, cache_read_tokens),
        "model_count": len(models),
    }


def _extract_role_from_args(args: Any) -> Optional[str]:
    if not isinstance(args, Mapping):
        return None
    role = args.get("Role") or args.get("role") or args.get("Description") or args.get("description")
    if isinstance(role, str):
        cleaned = role.strip()
        if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
            try:
                unquoted = json.loads(cleaned)
                if isinstance(unquoted, str):
                    cleaned = unquoted.strip()
            except json.JSONDecodeError:
                pass
        return cleaned or None
    return None


def _load_full_step_contents(transcript_path: Path, needed_indices: Set[int]) -> Dict[int, str]:
    if not needed_indices:
        return {}
    full_path = transcript_path.with_name("transcript_full.jsonl")
    if not full_path.is_file():
        return {}
    result: Dict[int, str] = {}
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                idx = obj.get("step_index")
                if isinstance(idx, int) and idx in needed_indices:
                    content = obj.get("content")
                    if isinstance(content, str):
                        result[idx] = content
    except OSError:
        return {}
    return result


def discover_subagents(
    transcript_path: Path,
    steps: List[Dict[str, Any]],
    current_conversation_id: Optional[str] = None,
) -> List[Dict[str, Optional[str]]]:
    """Discover spawned subagent conversation IDs from transcript steps."""
    active_roles: List[Optional[str]] = []
    in_subagent_window = False
    candidate_steps: List[Tuple[Dict[str, Any], List[Optional[str]]]] = []
    truncated_indices: Set[int] = set()

    for step in steps:
        if step.get("type") == "PLANNER_RESPONSE":
            active_roles = []
            tool_calls = step.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, Mapping):
                        continue
                    name = tc.get("name")
                    if isinstance(name, str) and name in SUBAGENT_TOOL_NAMES:
                        active_roles.append(_extract_role_from_args(tc.get("args")))
            in_subagent_window = bool(active_roles)
            continue

        if not in_subagent_window:
            continue

        candidate_steps.append((step, list(active_roles)))
        truncated_fields = step.get("truncated_fields")
        step_idx = step.get("step_index")
        if (
            isinstance(truncated_fields, list)
            and "content" in truncated_fields
            and isinstance(step_idx, int)
        ):
            truncated_indices.add(step_idx)

    full_contents = _load_full_step_contents(transcript_path, truncated_indices)
    self_id = current_conversation_id.lower() if current_conversation_id else None

    discovered: List[Dict[str, Optional[str]]] = []
    seen_ids: Set[str] = set()

    for step, roles in candidate_steps:
        step_idx = step.get("step_index")
        content = ""
        if isinstance(step_idx, int) and step_idx in full_contents:
            content = full_contents[step_idx]
        elif isinstance(step.get("content"), str):
            content = step["content"]

        if not content:
            continue

        role_hint = roles[0] if len(roles) == 1 else None
        matches = list(SUBAGENT_ID_CONTEXT_RE.finditer(content))
        if not matches:
            continue

        for match_idx, match in enumerate(matches):
            cid = match.group(1).lower()
            if cid == self_id or cid in seen_ids:
                continue
            seen_ids.add(cid)
            assigned_role = role_hint
            if assigned_role is None and roles:
                if match_idx < len(roles):
                    assigned_role = roles[match_idx]
                else:
                    assigned_role = roles[0]
            discovered.append({"conversation_id": cid, "role": assigned_role})

    return discovered


def _parse_steps_usage(
    path: Path,
    steps: List[Dict[str, Any]],
    malformed_lines: int,
    conversation_id: Optional[str] = None,
    include_subagents: bool = True,
    since: Optional[datetime] = None,
) -> Dict[str, Any]:
    since_utc = _utc_now(since) if since is not None else None
    buckets: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    latest_context_tokens = 0
    latest_context_input_tokens = 0
    latest_model: Optional[str] = None
    last_activity_dt: Optional[datetime] = None
    fallback_mtime_dt: Optional[datetime] = None
    fallback_mtime_loaded = False

    for step in steps:
        rec = _extract_usage_record(step)
        if rec is None:
            continue
        step_dt = _parse_iso_timestamp(rec["created_at"])
        if step_dt is None and since_utc is not None:
            if not fallback_mtime_loaded:
                fallback_mtime_loaded = True
                try:
                    fallback_mtime_dt = datetime.fromtimestamp(
                        path.stat().st_mtime, tz=timezone.utc
                    )
                except OSError:
                    fallback_mtime_dt = None
            step_dt = fallback_mtime_dt
        if since_utc is not None and step_dt is not None and step_dt < since_utc:
            continue
        if step_dt is not None and (last_activity_dt is None or step_dt > last_activity_dt):
            last_activity_dt = step_dt
        model = rec["model"]
        if model not in buckets:
            buckets[model] = _new_model_bucket(model, rec["created_at"])
            order.append(model)
        _merge_bucket_values(buckets[model], rec)
        latest_context_tokens = rec["total_tokens"]
        latest_context_input_tokens = rec["total_input_tokens"]
        latest_model = model

    models = [buckets[m] for m in order]
    totals = _totals_from_models(models)
    subagent_refs = (
        discover_subagents(path, steps, current_conversation_id=conversation_id)
        if include_subagents
        else []
    )

    return {
        "conversation_id": conversation_id,
        "transcript_path": str(path),
        "malformed_lines": malformed_lines,
        "latest_context_tokens": latest_context_tokens,
        "latest_context_input_tokens": latest_context_input_tokens,
        "latest_model": latest_model,
        "last_activity": _format_utc_iso(last_activity_dt) if last_activity_dt else None,
        "models": models,
        "totals": totals,
        "subagent_refs": subagent_refs,
    }


def parse_transcript_file(
    path: Path,
    conversation_id: Optional[str] = None,
    include_subagents: bool = True,
    since: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Parse a single transcript.jsonl file and aggregate model token usage."""
    steps, malformed_lines = _read_jsonl_steps(path)
    return _parse_steps_usage(
        path=path,
        steps=steps,
        malformed_lines=malformed_lines,
        conversation_id=conversation_id,
        include_subagents=include_subagents,
        since=since,
    )


def _resolve_subagent_transcript(brain_dir: Optional[Path], sub_cid: str) -> Path:
    if brain_dir is None:
        raise FileNotFoundError("Cannot resolve subagent transcript without a brain directory")
    validated_cid = _validate_conversation_id(sub_cid)
    brain_root = brain_dir.resolve()
    candidate = (brain_root / validated_cid / TRANSCRIPT_SUBPATH).resolve()
    if not candidate.is_relative_to(brain_root):
        raise ValueError(f"Subagent path escapes brain directory: {sub_cid!r}")
    return candidate


def _analyze_recursive(
    tx_path: Path,
    conversation_id: Optional[str],
    brain_dir: Optional[Path],
    include_subagents: bool,
    visited: Set[str],
    depth: int = 0,
    since: Optional[datetime] = None,
    step_cache: Optional[Dict[Path, Tuple[List[Dict[str, Any]], int]]] = None,
) -> Dict[str, Any]:
    if step_cache is not None and tx_path in step_cache:
        steps, malformed_lines = step_cache[tx_path]
        parsed = _parse_steps_usage(
            tx_path,
            steps,
            malformed_lines,
            conversation_id=conversation_id,
            include_subagents=include_subagents,
            since=since,
        )
    else:
        parsed = parse_transcript_file(
            tx_path,
            conversation_id=conversation_id,
            include_subagents=include_subagents,
            since=since,
        )

    subagents: List[Dict[str, Any]] = []
    unreadable_subagents: List[Dict[str, Any]] = []

    if include_subagents:
        for ref in parsed["subagent_refs"]:
            sub_cid = ref["conversation_id"]
            if not sub_cid:
                continue
            sub_key = sub_cid.lower()
            if sub_key in visited:
                continue
            visited.add(sub_key)
            role = ref.get("role")
            try:
                sub_tx = _resolve_subagent_transcript(brain_dir, sub_cid)
                if not sub_tx.is_file():
                    unreadable_subagents.append(
                        {
                            "conversation_id": sub_cid,
                            "role": role,
                            "error": "transcript not found",
                        }
                    )
                    continue
                sub_data = _analyze_recursive(
                    sub_tx,
                    conversation_id=sub_cid,
                    brain_dir=brain_dir,
                    include_subagents=True,
                    visited=visited,
                    depth=depth + 1,
                    since=since,
                    step_cache=step_cache,
                )
            except (OSError, ValueError) as exc:
                unreadable_subagents.append(
                    {
                        "conversation_id": sub_cid,
                        "role": role,
                        "error": str(exc),
                    }
                )
                continue

            if since is None or sub_data["totals"]["calls"] > 0:
                subagents.append(
                    {
                        "conversation_id": sub_cid,
                        "role": role,
                        "depth": depth + 1,
                        "transcript_path": sub_data["transcript_path"],
                        "models": sub_data["models"],
                        "totals": sub_data["totals"],
                        "latest_context_tokens": sub_data["latest_context_tokens"],
                        "latest_context_input_tokens": sub_data.get(
                            "latest_context_input_tokens", 0
                        ),
                        "latest_model": sub_data["latest_model"],
                        "last_activity": sub_data.get("last_activity"),
                    }
                )
            subagents.extend(sub_data["subagents"])
            unreadable_subagents.extend(sub_data["unreadable_subagents"])

    max_activity_dt = _parse_iso_timestamp(parsed.get("last_activity"))
    for sub in subagents:
        sub_dt = _parse_iso_timestamp(sub.get("last_activity"))
        if sub_dt is not None and (max_activity_dt is None or sub_dt > max_activity_dt):
            max_activity_dt = sub_dt

    parsed.pop("subagent_refs", None)
    parsed["subagents"] = subagents
    parsed["unreadable_subagents"] = unreadable_subagents
    parsed["last_activity"] = _format_utc_iso(max_activity_dt) if max_activity_dt else None
    return parsed


def analyze_conversation(
    transcript_path: Optional[str] = None,
    conversation_id: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    include_subagents: bool = True,
    include_quota: bool = False,
    quota_data: Optional[Dict[str, Any]] = None,
    agy_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    max_context_tokens: Optional[int] = None,
    runtime_max_context_tokens: Optional[int] = None,
    runtime_used_percent: Optional[float] = None,
) -> Dict[str, Any]:
    """Resolve and analyze an Antigravity conversation (and optional subagents/quota)."""
    if max_context_tokens is not None and (
        isinstance(max_context_tokens, bool)
        or not isinstance(max_context_tokens, int)
        or max_context_tokens <= 0
    ):
        raise ValueError(
            f"max_context_tokens must be a positive integer, got {max_context_tokens!r}"
        )

    tx_path, resolved_cid, brain_dir, resolved_by = resolve_transcript_path(
        transcript_path=transcript_path,
        conversation_id=conversation_id,
        app_data_dir=app_data_dir,
        env=env,
    )
    visited: Set[str] = set()
    if resolved_cid:
        visited.add(resolved_cid.lower())

    main = _analyze_recursive(
        tx_path=tx_path,
        conversation_id=resolved_cid,
        brain_dir=brain_dir,
        include_subagents=include_subagents,
        visited=visited,
        depth=0,
    )

    all_model_lists = [main["models"]] + [s["models"] for s in main["subagents"]]
    combined_models, combined_totals = _aggregate_models(all_model_lists)
    subagent_totals = _totals_from_models(
        _aggregate_models([s["models"] for s in main["subagents"]])[0]
    )

    resolved_max_ctx, max_ctx_source = resolve_model_max_context(
        main["latest_model"],
        override_max_tokens=max_context_tokens,
        runtime_max_tokens=runtime_max_context_tokens,
        env=env,
    )
    ctx_info = build_context_window_info(
        used_tokens=main["latest_context_tokens"],
        input_tokens=main.get("latest_context_input_tokens", 0),
        model=main["latest_model"],
        max_tokens=resolved_max_ctx,
        source=max_ctx_source,
        runtime_used_percent=runtime_used_percent,
    )

    if quota_data is not None:
        resolved_quota: Optional[Dict[str, Any]] = quota_data
    elif include_quota:
        resolved_quota = fetch_quota_usage(agy_bin=agy_bin, env=env)
    else:
        resolved_quota = None

    return {
        "conversation_id": resolved_cid,
        "transcript_path": str(tx_path),
        "resolved_by": resolved_by,
        "include_subagents": include_subagents,
        "malformed_lines": main["malformed_lines"],
        "latest_context_tokens": main["latest_context_tokens"],
        "latest_context_input_tokens": main.get("latest_context_input_tokens", 0),
        "latest_model": main["latest_model"],
        "max_context_tokens": ctx_info["max_tokens"],
        "max_context_source": ctx_info["source"],
        "context_window_used_percent": ctx_info["used_percent"],
        "context_window": ctx_info,
        "models": main["models"],
        "totals": main["totals"],
        "subagents": main["subagents"],
        "subagent_totals": subagent_totals,
        "unreadable_subagents": main["unreadable_subagents"],
        "combined_models": combined_models,
        "combined_totals": combined_totals,
        "quota": resolved_quota,
    }


def _is_ancestor(
    candidate_ancestor: str,
    node: str,
    parent_map: Mapping[str, str],
) -> bool:
    current = parent_map.get(node)
    seen: Set[str] = {node}
    while current and current not in seen:
        if current == candidate_ancestor:
            return True
        seen.add(current)
        current = parent_map.get(current)
    return False


def analyze_all_conversations(
    window_spec: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    include_subagents: bool = True,
    include_quota: bool = True,
    quota_data: Optional[Dict[str, Any]] = None,
    agy_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    max_context_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    """Analyze all conversations with model calls inside the specified time window."""
    # Validate window specification and override before invoking external `agy usage --json`.
    parse_time_window_spec(window_spec)
    if max_context_tokens is not None and (
        isinstance(max_context_tokens, bool)
        or not isinstance(max_context_tokens, int)
        or max_context_tokens <= 0
    ):
        raise ValueError(
            f"max_context_tokens must be a positive integer, got {max_context_tokens!r}"
        )

    if quota_data is not None:
        resolved_quota: Optional[Dict[str, Any]] = quota_data
    elif include_quota:
        resolved_quota = fetch_quota_usage(agy_bin=agy_bin, env=env, now=now)
    else:
        resolved_quota = None

    window_info, since_dt, _ = resolve_time_window(
        window_spec,
        quota_data=resolved_quota,
        now=now,
        no_quota=(not include_quota and quota_data is None),
    )

    app_dirs = _target_app_data_dirs(app_data_dir=app_data_dir, env=env)
    discovered_by_key: Dict[str, Dict[str, Any]] = {}
    db_titles_by_root: Dict[Path, Dict[str, str]] = {}
    all_db_parents: Dict[str, str] = {}

    for root in app_dirs:
        if not root.is_dir():
            continue
        titles, parents = _load_db_conversation_metadata(root)
        db_titles_by_root[root] = titles
        for child_key, parent_key in parents.items():
            if child_key != parent_key:
                all_db_parents.setdefault(child_key, parent_key)

        brain_dir = root / "brain"
        if not brain_dir.is_dir():
            continue
        try:
            entries = list(brain_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            cid = entry.name
            cid_key = cid.lower()
            if cid_key in discovered_by_key:
                continue
            candidate = entry / TRANSCRIPT_SUBPATH
            try:
                if not candidate.is_file():
                    continue
                stat_res = candidate.stat()
                resolved_tx = candidate.resolve()
            except OSError:
                continue
            discovered_by_key[cid_key] = {
                "key": cid_key,
                "cid": cid,
                "tx_path": resolved_tx,
                "brain_dir": brain_dir.resolve(),
                "app_dir": root,
                "mtime": stat_res.st_mtime,
            }

    use_mtime_prefilter = now is None
    mtime_cutoff = since_dt.timestamp() - 60.0

    recent_parents: Set[str] = set()
    if use_mtime_prefilter:
        for cid_key, meta in discovered_by_key.items():
            if meta["mtime"] >= mtime_cutoff:
                parent_key = all_db_parents.get(cid_key)
                seen_anc: Set[str] = {cid_key}
                while parent_key and parent_key not in seen_anc:
                    recent_parents.add(parent_key)
                    seen_anc.add(parent_key)
                    parent_key = all_db_parents.get(parent_key)

    active_candidates: List[Dict[str, Any]] = [
        meta
        for cid_key, meta in discovered_by_key.items()
        if (not use_mtime_prefilter) or meta["mtime"] >= mtime_cutoff or cid_key in recent_parents
    ]

    # Build cycle-safe parent map: DB parent pointers first (authoritative), then transcript edges.
    parent_of: Dict[str, str] = {}
    for child_key, parent_key in all_db_parents.items():
        if (
            child_key in discovered_by_key
            and parent_key in discovered_by_key
            and child_key != parent_key
            and not _is_ancestor(child_key, parent_key, parent_of)
        ):
            parent_of[child_key] = parent_key

    step_cache: Dict[Path, Tuple[List[Dict[str, Any]], int]] = {}
    for meta in active_candidates:
        try:
            steps, malformed = _read_jsonl_steps(meta["tx_path"])
        except OSError:
            continue
        step_cache[meta["tx_path"]] = (steps, malformed)
        refs = discover_subagents(
            meta["tx_path"], steps, current_conversation_id=meta["cid"]
        )
        parent_key = meta["key"]
        for ref in refs:
            sub_cid = ref.get("conversation_id")
            if not sub_cid:
                continue
            sub_key = sub_cid.lower()
            if (
                sub_key == parent_key
                or sub_key not in discovered_by_key
                or sub_key in parent_of
                or _is_ancestor(sub_key, parent_key, parent_of)
            ):
                continue
            parent_of[sub_key] = parent_key

    child_ids: Set[str] = set(parent_of.keys())
    top_level_candidates = [
        meta for meta in active_candidates if meta["key"] not in child_ids
    ]

    matched: List[Tuple[str, float, str, Dict[str, Any]]] = []
    for meta in top_level_candidates:
        cid = meta["cid"]
        cid_key = meta["key"]
        tx_path = meta["tx_path"]
        brain_dir = meta["brain_dir"]
        app_dir = meta["app_dir"]
        try:
            main = _analyze_recursive(
                tx_path=tx_path,
                conversation_id=cid,
                brain_dir=brain_dir,
                include_subagents=include_subagents,
                visited={cid_key},
                depth=0,
                since=since_dt,
                step_cache=step_cache,
            )
        except OSError:
            continue

        all_model_lists = [main["models"]] + [s["models"] for s in main["subagents"]]
        conv_combined_models, conv_combined_totals = _aggregate_models(all_model_lists)
        if conv_combined_totals["calls"] <= 0:
            continue

        conv_sub_totals = _totals_from_models(
            _aggregate_models([s["models"] for s in main["subagents"]])[0]
        )
        conv_name = _resolve_conversation_name(
            app_dir, cid, db_titles_by_root.get(app_dir, {})
        )
        last_activity = main.get("last_activity") or _format_utc_iso(
            datetime.fromtimestamp(meta["mtime"], tz=timezone.utc)
        )

        resolved_max_ctx, max_ctx_source = resolve_model_max_context(
            main["latest_model"],
            override_max_tokens=max_context_tokens,
            env=env,
        )
        ctx_info = build_context_window_info(
            used_tokens=main["latest_context_tokens"],
            input_tokens=main.get("latest_context_input_tokens", 0),
            model=main["latest_model"],
            max_tokens=resolved_max_ctx,
            source=max_ctx_source,
        )

        conv_report: Dict[str, Any] = {
            "conversation_id": cid,
            "conversation_name": conv_name,
            "last_activity": last_activity,
            "transcript_path": str(tx_path),
            "resolved_by": "all_scan",
            "include_subagents": include_subagents,
            "malformed_lines": main["malformed_lines"],
            "latest_context_tokens": main["latest_context_tokens"],
            "latest_context_input_tokens": main.get("latest_context_input_tokens", 0),
            "latest_model": main["latest_model"],
            "max_context_tokens": ctx_info["max_tokens"],
            "max_context_source": ctx_info["source"],
            "context_window_used_percent": ctx_info["used_percent"],
            "context_window": ctx_info,
            "models": main["models"],
            "totals": main["totals"],
            "subagents": main["subagents"],
            "subagent_totals": conv_sub_totals,
            "unreadable_subagents": main["unreadable_subagents"],
            "combined_models": conv_combined_models,
            "combined_totals": conv_combined_totals,
            "quota": None,
        }
        matched.append((last_activity, meta["mtime"], cid, conv_report))

    matched.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    conversations = [item[3] for item in matched]

    combined_models, combined_totals = _aggregate_models(
        [c["combined_models"] for c in conversations]
    )

    return {
        "mode": "all",
        "window": window_info,
        "app_data_dirs": [str(d) for d in app_dirs if d.is_dir()],
        "include_subagents": include_subagents,
        "conversation_count": len(conversations),
        "conversations": conversations,
        "combined_models": combined_models,
        "combined_totals": combined_totals,
        "quota": resolved_quota,
    }


def format_compact_tokens(n: int) -> str:
    """Format an integer token count compactly (e.g., 950, 12.4k, 1.3M)."""
    abs_n = abs(n)
    if abs_n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if abs_n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def format_compact_context_limit(n: int) -> str:
    """Format a maximum context window limit compactly (e.g., 1M, 2M, 200k)."""
    if n in (1_048_576, 1_047_576):
        return "1M"
    if n == 2_097_152:
        return "2M"
    if n >= 1_000_000:
        if n % 1_000_000 == 0:
            return f"{n // 1_000_000}M"
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000 and n % 1_000 == 0:
        return f"{n // 1_000}k"
    return format_compact_tokens(n)


def _extract_report_context(
    report: Mapping[str, Any],
) -> Tuple[int, Optional[int], Optional[float], Optional[str]]:
    ctx_obj = report.get("context_window")
    if not isinstance(ctx_obj, Mapping):
        ctx_obj = {}
    used = int(report.get("latest_context_tokens") or ctx_obj.get("used_tokens") or 0)
    raw_max = report.get("max_context_tokens")
    if raw_max is None:
        raw_max = ctx_obj.get("max_tokens")
    max_ctx: Optional[int] = (
        int(raw_max)
        if not isinstance(raw_max, bool) and isinstance(raw_max, (int, float)) and raw_max > 0
        else None
    )
    raw_pct = report.get("context_window_used_percent")
    if raw_pct is None:
        raw_pct = ctx_obj.get("used_percent")
    if not isinstance(raw_pct, bool) and isinstance(raw_pct, (int, float)) and math.isfinite(float(raw_pct)):
        used_pct: Optional[float] = float(raw_pct)
    elif max_ctx is not None:
        used_pct = round((used / max_ctx) * 100.0, 1)
    else:
        used_pct = None
    model = report.get("latest_model") or ctx_obj.get("model")
    model_str = str(model) if isinstance(model, str) and model else None
    return used, max_ctx, used_pct, model_str


def _format_context_window_summary(
    report: Mapping[str, Any],
    markdown: bool = True,
    include_bar: bool = False,
) -> str:
    used, max_ctx, used_pct, model = _extract_report_context(report)
    if max_ctx is not None and max_ctx > 0:
        pct = used_pct if used_pct is not None else round((used / max_ctx) * 100.0, 1)
        if markdown and include_bar:
            bar = f"`{_progress_bar(pct)}`"
            model_part = f" (`{model}`)" if model else ""
            return f"**{used:,} / {max_ctx:,}** tokens (**{pct:.1f}%** used) {bar}{model_part}"
        if markdown:
            model_part = f", `{model}`" if model else ""
            return f"{used:,} / {max_ctx:,} tokens ({pct:.1f}% used{model_part})"
        model_part = f", {model}" if model else ""
        return f"{used:,} / {max_ctx:,} tokens ({pct:.1f}% used{model_part})"
    if markdown:
        return f"{used:,} tokens" + (f" (`{model}`)" if model else "")
    return f"{used:,} tokens" + (f" ({model})" if model else "")


def _progress_bar(percent: float, width: int = 12) -> str:
    """Render a fixed-width Unicode progress bar for a percentage in [0, 100]."""
    clamped = max(0.0, min(100.0, float(percent)))
    filled = int(round((clamped / 100.0) * width))
    return ("█" * filled) + ("░" * (width - filled))


def _model_table_rows(
    models: List[Dict[str, Any]],
    totals: Dict[str, Any],
    show_cache_write: bool,
    show_thinking: bool,
) -> Tuple[List[str], List[List[str]]]:
    headers = ["Model", "Calls", "Input (Uncached)", "Cache Read"]
    if show_cache_write:
        headers.append("Cache Write")
    headers.extend(["Output"])
    if show_thinking:
        headers.append("Thinking*")
    headers.extend(["Total Tokens", "Cache Hit %"])

    rows: List[List[str]] = []
    for m in models:
        row = [
            m["model"],
            f"{m['calls']:,}",
            f"{m['input_tokens']:,}",
            f"{m['cache_read_tokens']:,}",
        ]
        if show_cache_write:
            row.append(f"{m['cache_creation_tokens']:,}")
        row.append(f"{m['output_tokens']:,}")
        if show_thinking:
            row.append(f"{m['thinking_tokens']:,}")
        row.extend([f"{m['total_tokens']:,}", f"{m['cache_hit_rate']:.1f}%"])
        rows.append(row)

    total_row = [
        "Total",
        f"{totals['calls']:,}",
        f"{totals['input_tokens']:,}",
        f"{totals['cache_read_tokens']:,}",
    ]
    if show_cache_write:
        total_row.append(f"{totals['cache_creation_tokens']:,}")
    total_row.append(f"{totals['output_tokens']:,}")
    if show_thinking:
        total_row.append(f"{totals['thinking_tokens']:,}")
    total_row.extend([f"{totals['total_tokens']:,}", f"{totals['cache_hit_rate']:.1f}%"])
    rows.append(total_row)
    return headers, rows


def _append_markdown_model_table(
    lines: List[str],
    models: List[Dict[str, Any]],
    totals: Dict[str, Any],
    empty_message: str = "_No model usage steps recorded yet._",
) -> None:
    if not models:
        lines.append(empty_message)
        return
    show_cache_write = totals.get("cache_creation_tokens", 0) > 0
    show_thinking = totals.get("thinking_tokens", 0) > 0
    headers, rows = _model_table_rows(models, totals, show_cache_write, show_thinking)
    aligns = ["---"] + ["---:"] * (len(headers) - 1)
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join(aligns) + " |")
    for idx, row in enumerate(rows):
        is_total = idx == len(rows) - 1
        if is_total:
            formatted = [f"**{cell}**" for cell in row]
        else:
            formatted = [f"`{row[0]}`"] + row[1:]
        lines.append("| " + " | ".join(formatted) + " |")
    if show_thinking:
        lines.append("")
        lines.append(
            "_* Thinking tokens are shown for reference and are not double-counted in Total Tokens._"
        )


def _append_markdown_subagents(
    lines: List[str],
    main_totals: Mapping[str, Any],
    subagents: List[Dict[str, Any]],
    sub_totals: Mapping[str, Any],
    unreadable: List[Dict[str, Any]],
    heading_prefix: str = "####",
) -> None:
    if subagents:
        lines.extend(
            [
                "",
                f"{heading_prefix} Main vs. Subagents",
                "",
                f"- **Main conversation**: {main_totals['total_tokens']:,} tokens ({main_totals['calls']:,} calls)",
                f"- **Subagents ({len(subagents)})**: {sub_totals['total_tokens']:,} tokens ({sub_totals['calls']:,} calls)",
                "",
                "| Subagent ID | Role | Models | Calls | Total Tokens |",
                "| --- | --- | --- | ---: | ---: |",
            ]
        )
        for sub in subagents:
            sub_models = ", ".join(f"`{m['model']}`" for m in sub["models"]) or "none"
            role = sub.get("role") or "-"
            lines.append(
                f"| `{sub['conversation_id']}` | {role} | {sub_models} | "
                f"{sub['totals']['calls']:,} | {sub['totals']['total_tokens']:,} |"
            )

    if unreadable:
        lines.extend(["", f"{heading_prefix} Inaccessible Subagents", ""])
        for entry in unreadable:
            role_part = f" ({entry['role']})" if entry.get("role") else ""
            lines.append(
                f"- `{entry['conversation_id']}`{role_part}: {entry.get('error', 'unreadable')}"
            )


def _append_markdown_quota(
    lines: List[str],
    quota: Optional[Mapping[str, Any]],
    heading: str = "#### Rolling Quota Remaining",
) -> None:
    if quota is None:
        return
    lines.extend(["", heading, ""])
    groups = quota.get("groups") or []
    if quota.get("available") and groups:
        lines.append("| Model Group | Window | Remaining | Resets In | Reset Time (UTC) |")
        lines.append("| --- | --- | ---: | ---: | --- |")
        has_bucket = False
        for group in groups:
            gname = group.get("name") or "Quota"
            for bucket in group.get("buckets") or []:
                has_bucket = True
                wlabel = bucket.get("window_label") or bucket.get("name") or "Quota"
                pct = f"{float(bucket.get('remaining_percent', 0.0)):.1f}%"
                resets_in = bucket.get("resets_in") or "-"
                reset_time = bucket.get("reset_time") or "-"
                lines.append(
                    f"| {gname} | {wlabel} | {pct} | {resets_in} | `{reset_time}` |"
                    if reset_time != "-"
                    else f"| {gname} | {wlabel} | {pct} | {resets_in} | - |"
                )
        if not has_bucket and quota.get("summary_text"):
            lines.append(f"> {quota['summary_text']}")
    elif quota.get("available") and quota.get("summary_text"):
        lines.append("```text")
        lines.append(quota["summary_text"])
        lines.append("```")
    else:
        err = quota.get("error") or "unavailable"
        lines.append(f"_Quota unavailable: {err}_")


def _append_artifact_quota(
    lines: List[str],
    quota: Optional[Mapping[str, Any]],
) -> None:
    if quota is None:
        return
    lines.extend(["", "## Rolling Quota Remaining", ""])
    groups = quota.get("groups") or []
    if quota.get("available") and groups:
        lines.append("| Model Group | Window | Remaining | Bar | Resets In | Reset Time (UTC) |")
        lines.append("| --- | --- | ---: | :---: | ---: | --- |")
        has_bucket = False
        for group in groups:
            gname = group.get("name") or "Quota"
            for bucket in group.get("buckets") or []:
                has_bucket = True
                wlabel = bucket.get("window_label") or bucket.get("name") or "Quota"
                pct_val = float(bucket.get("remaining_percent", 0.0))
                pct_str = f"{pct_val:.1f}%"
                bar = f"`{_progress_bar(pct_val)}`"
                resets_in = bucket.get("resets_in") or "-"
                reset_time = bucket.get("reset_time") or "-"
                reset_cell = f"`{reset_time}`" if reset_time != "-" else "-"
                lines.append(
                    f"| {gname} | {wlabel} | {pct_str} | {bar} | {resets_in} | {reset_cell} |"
                )
        if not has_bucket and quota.get("summary_text"):
            lines.extend(["```text", quota["summary_text"], "```"])
    elif quota.get("available") and quota.get("summary_text"):
        lines.extend(["```text", quota["summary_text"], "```"])
    else:
        err = quota.get("error") or "unavailable"
        lines.append(f"_Quota unavailable: {err}_")


def _format_low_quota_warnings(quota: Optional[Mapping[str, Any]]) -> List[str]:
    low_buckets: List[str] = []
    if quota is None or not quota.get("available"):
        return low_buckets
    for group in quota.get("groups") or []:
        gname = group.get("name") or "Quota"
        for bucket in group.get("buckets") or []:
            pct = float(bucket.get("remaining_percent", 0.0))
            if pct < 20.0:
                wlabel = bucket.get("window_label") or bucket.get("name") or "Quota"
                resets_in = bucket.get("resets_in") or "unknown"
                low_buckets.append(f"{gname} ({wlabel}: {pct:.1f}%, resets in {resets_in})")
    return low_buckets


def _format_window_reset_suffix(window: Mapping[str, Any], markdown: bool = True) -> str:
    bucket_groups = window.get("bucket_groups") or []
    distinct_resets: List[Tuple[str, str]] = []
    seen_resets: Set[str] = set()
    for bg in bucket_groups:
        rt = bg.get("reset_time")
        if isinstance(rt, str) and rt and rt not in seen_resets:
            seen_resets.add(rt)
            distinct_resets.append((str(bg.get("group") or "Quota"), rt))
    if len(distinct_resets) > 1:
        if markdown:
            parts = [f"{g}: `{rt}`" for g, rt in distinct_resets]
        else:
            parts = [f"{g}: {rt}" for g, rt in distinct_resets]
        return f" (resets: {', '.join(parts)})"
    reset_time = window.get("reset_time")
    if isinstance(reset_time, str) and reset_time:
        return f" (resets `{reset_time}`)" if markdown else f" (resets {reset_time})"
    return ""


def _append_text_model_table(
    lines: List[str],
    models: List[Dict[str, Any]],
    totals: Dict[str, Any],
    empty_message: str = "No model usage steps recorded yet.",
) -> None:
    if not models:
        lines.append(empty_message)
        return
    show_cache_write = totals.get("cache_creation_tokens", 0) > 0
    show_thinking = totals.get("thinking_tokens", 0) > 0
    headers, rows = _model_table_rows(models, totals, show_cache_write, show_thinking)
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows))
        for i in range(len(headers))
    ]

    def _fmt_row(cells: List[str]) -> str:
        parts = [cells[0].ljust(widths[0])]
        for i in range(1, len(cells)):
            parts.append(cells[i].rjust(widths[i]))
        return "  ".join(parts)

    lines.append(_fmt_row(headers))
    lines.append("  ".join("-" * w for w in widths))
    for idx, row in enumerate(rows):
        if idx == len(rows) - 1:
            lines.append("  ".join("-" * w for w in widths))
        lines.append(_fmt_row(row))
    if show_thinking:
        lines.append("")
        lines.append("* Thinking tokens are shown for reference only (not added to Total Tokens).")


def _append_text_subagents(
    lines: List[str],
    main_totals: Mapping[str, Any],
    subagents: List[Dict[str, Any]],
    sub_totals: Mapping[str, Any],
    unreadable: List[Dict[str, Any]],
) -> None:
    if subagents:
        lines.extend(
            [
                "",
                f"Main conversation : {main_totals['total_tokens']:,} tokens ({main_totals['calls']:,} calls)",
                f"Subagents ({len(subagents)})     : {sub_totals['total_tokens']:,} tokens ({sub_totals['calls']:,} calls)",
            ]
        )
        for sub in subagents:
            sub_models = ", ".join(m["model"] for m in sub["models"]) or "none"
            role = f" [{sub['role']}]" if sub.get("role") else ""
            lines.append(
                f"  - {sub['conversation_id']}{role}: "
                f"{sub['totals']['total_tokens']:,} tokens ({sub_models})"
            )

    if unreadable:
        lines.append("")
        lines.append("Inaccessible subagents:")
        for entry in unreadable:
            role = f" [{entry['role']}]" if entry.get("role") else ""
            lines.append(
                f"  - {entry['conversation_id']}{role}: {entry.get('error', 'unreadable')}"
            )


def _append_text_quota(
    lines: List[str],
    quota: Optional[Mapping[str, Any]],
) -> None:
    if quota is None:
        return
    lines.extend(["", "Rolling Quota Remaining"])
    groups = quota.get("groups") or []
    if quota.get("available") and groups:
        q_headers = ["Model Group", "Window", "Remaining", "Resets In", "Reset Time (UTC)"]
        q_rows: List[List[str]] = []
        for group in groups:
            gname = group.get("name") or "Quota"
            for bucket in group.get("buckets") or []:
                q_rows.append(
                    [
                        gname,
                        bucket.get("window_label") or bucket.get("name") or "Quota",
                        f"{float(bucket.get('remaining_percent', 0.0)):.1f}%",
                        bucket.get("resets_in") or "-",
                        bucket.get("reset_time") or "-",
                    ]
                )
        if q_rows:
            q_widths = [
                max(len(q_headers[i]), *(len(r[i]) for r in q_rows))
                for i in range(len(q_headers))
            ]

            def _fmt_q_row(cells: List[str]) -> str:
                parts = [
                    cells[0].ljust(q_widths[0]),
                    cells[1].ljust(q_widths[1]),
                    cells[2].rjust(q_widths[2]),
                    cells[3].rjust(q_widths[3]),
                    cells[4].ljust(q_widths[4]),
                ]
                return "  ".join(parts)

            lines.append(_fmt_q_row(q_headers))
            lines.append("  ".join("-" * w for w in q_widths))
            for row in q_rows:
                lines.append(_fmt_q_row(row))
        elif quota.get("summary_text"):
            lines.append(quota["summary_text"])
    elif quota.get("available") and quota.get("summary_text"):
        lines.append(quota["summary_text"])
    else:
        lines.append(f"Quota unavailable: {quota.get('error') or 'unavailable'}")


def format_markdown(report: Mapping[str, Any]) -> str:
    """Render a conversation token usage report as Markdown."""
    conv_id = report.get("conversation_id") or "unknown"
    resolved_by = report.get("resolved_by")
    models = report.get("combined_models") or report.get("models") or []
    totals = report.get("combined_totals") or report.get("totals") or _totals_from_models([])
    main_totals = report.get("totals") or _totals_from_models([])
    subagents = report.get("subagents") or []
    unreadable = report.get("unreadable_subagents") or []

    model_names = [m["model"] for m in models]
    models_label = ", ".join(f"`{name}`" for name in model_names) if model_names else "none recorded"

    lines: List[str] = [
        "### Conversation Token Usage",
        "",
        f"- **Conversation ID**: `{conv_id}`",
    ]
    if resolved_by == "most_recent":
        lines.append(
            "- **Resolution note**: Fell back to the most recently modified transcript."
        )
    lines.extend(
        [
            f"- **Grand Total Tokens**: **{totals['total_tokens']:,}**",
            f"- **Models Consumed**: {models_label}",
            f"- **Total Model Calls**: {totals['calls']:,}",
            f"- **Context Window (Main)**: {_format_context_window_summary(report, markdown=True)}",
            "",
        ]
    )

    _append_markdown_model_table(lines, models, totals)
    _append_markdown_subagents(
        lines,
        main_totals=main_totals,
        subagents=subagents,
        sub_totals=report.get("subagent_totals") or _totals_from_models([]),
        unreadable=unreadable,
        heading_prefix="####",
    )
    _append_markdown_quota(lines, report.get("quota"))

    lines.extend(
        [
            "",
            "_Note: Counts reflect completed steps recorded in `transcript.jsonl`; "
            "the currently in-flight assistant response is recorded after the turn completes._",
        ]
    )
    return "\n".join(lines)


def format_all_markdown(report: Mapping[str, Any]) -> str:
    """Render a multi-conversation windowed token usage report as Markdown."""
    window = report.get("window") or {}
    label = window.get("label") or "Selected Window"
    conversations = report.get("conversations") or []
    combined_models = report.get("combined_models") or []
    combined_totals = report.get("combined_totals") or _totals_from_models([])
    model_names = [m["model"] for m in combined_models]
    models_label = ", ".join(f"`{name}`" for name in model_names) if model_names else "none recorded"

    reset_suffix = _format_window_reset_suffix(window, markdown=True)
    lines: List[str] = [
        f"## Token Usage Summary ({label})",
        "",
        f"- **Window**: `{window.get('since', '-')}` to `{window.get('until', '-')}`{reset_suffix}",
    ]
    if window.get("fallback_reason"):
        lines.append(f"- **Window Note**: {window['fallback_reason']}")
    lines.extend(
        [
            f"- **Conversations Matched**: {report.get('conversation_count', len(conversations))}",
            f"- **Grand Total Tokens**: **{combined_totals['total_tokens']:,}**",
            f"- **Models Consumed**: {models_label}",
            f"- **Total Model Calls**: {combined_totals['calls']:,}",
            "",
        ]
    )

    _append_markdown_model_table(
        lines,
        combined_models,
        combined_totals,
        empty_message="_No conversations with model usage found in this time window._",
    )

    for conv in conversations:
        conv_id = conv.get("conversation_id") or "unknown"
        conv_name = conv.get("conversation_name") or "(untitled)"
        conv_models = conv.get("combined_models") or conv.get("models") or []
        conv_totals = conv.get("combined_totals") or conv.get("totals") or _totals_from_models([])
        conv_main_totals = conv.get("totals") or _totals_from_models([])
        conv_model_names = [m["model"] for m in conv_models]
        conv_models_label = (
            ", ".join(f"`{name}`" for name in conv_model_names)
            if conv_model_names
            else "none recorded"
        )
        lines.extend(
            [
                "",
                "---",
                "",
                f"### {conv_name} (`{conv_id}`)",
                "",
                f"- **Conversation Name**: {conv_name}",
                f"- **Conversation ID**: `{conv_id}`",
                f"- **Last Activity**: `{conv.get('last_activity') or '-'}`",
                f"- **Grand Total Tokens**: **{conv_totals['total_tokens']:,}**",
                f"- **Models Consumed**: {conv_models_label}",
                f"- **Total Model Calls**: {conv_totals['calls']:,}",
                f"- **Context Window (Main)**: {_format_context_window_summary(conv, markdown=True)}",
                "",
            ]
        )
        _append_markdown_model_table(lines, conv_models, conv_totals)
        _append_markdown_subagents(
            lines,
            main_totals=conv_main_totals,
            subagents=conv.get("subagents") or [],
            sub_totals=conv.get("subagent_totals") or _totals_from_models([]),
            unreadable=conv.get("unreadable_subagents") or [],
            heading_prefix="####",
        )

    _append_markdown_quota(lines, report.get("quota"))
    lines.extend(
        [
            "",
            "_Note: Counts reflect completed steps recorded in `transcript.jsonl` "
            "within the selected time window; any currently in-flight assistant response "
            "is recorded after the turn completes._",
        ]
    )
    return "\n".join(lines)


def format_artifact(report: Mapping[str, Any]) -> str:
    """Render a rich GitHub Flavored Markdown dashboard for the Artifacts side pane."""
    conv_id = report.get("conversation_id") or "unknown"
    resolved_by = report.get("resolved_by")
    models = report.get("combined_models") or report.get("models") or []
    totals = report.get("combined_totals") or report.get("totals") or _totals_from_models([])
    main_totals = report.get("totals") or _totals_from_models([])
    subagents = report.get("subagents") or []
    unreadable = report.get("unreadable_subagents") or []
    quota = report.get("quota")

    model_names = [m["model"] for m in models]
    models_label = ", ".join(f"`{name}`" for name in model_names) if model_names else "none recorded"
    ctx_summary = _format_context_window_summary(report, markdown=True, include_bar=True)

    compact_breakdown = (
        f"in {format_compact_tokens(totals['input_tokens'])}"
        f" · cache {format_compact_tokens(totals['cache_read_tokens'])}"
        f" · out {format_compact_tokens(totals['output_tokens'])}"
    )

    lines: List[str] = [
        "# Token Usage & Quota",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| **Conversation ID** | `{conv_id}` |",
        f"| **Grand Total Tokens** | **{totals['total_tokens']:,}** ({compact_breakdown}) |",
        f"| **Models Consumed** | {models_label} |",
        f"| **Total Model Calls** | {totals['calls']:,} |",
        f"| **Context Window** | {ctx_summary} |",
    ]
    if quota and quota.get("fetched_at"):
        lines.append(f"| **Quota Checked** | `{quota['fetched_at']}` |")
    if resolved_by == "most_recent":
        lines.append(
            "| **Resolution Note** | Fell back to the most recently modified transcript |"
        )

    warnings: List[str] = []
    low_buckets = _format_low_quota_warnings(quota)
    if low_buckets:
        warnings.append(f"Low rolling quota remaining: {'; '.join(low_buckets)}.")
    ctx_used, ctx_max, ctx_pct, _ = _extract_report_context(report)
    if ctx_max is not None and ctx_pct is not None and ctx_pct >= CONTEXT_WARNING_PERCENT:
        warnings.append(
            f"High context window usage: {ctx_used:,} / {ctx_max:,} tokens "
            f"({ctx_pct:.1f}% used); consider running `/compact`."
        )
    if warnings:
        lines.append("")
        lines.append("> [!WARNING]")
        for msg in warnings:
            lines.append(f"> {msg}")

    lines.extend(["", "## Models Consumed", ""])
    _append_markdown_model_table(lines, models, totals)
    _append_artifact_quota(lines, quota)
    _append_markdown_subagents(
        lines,
        main_totals=main_totals,
        subagents=subagents,
        sub_totals=report.get("subagent_totals") or _totals_from_models([]),
        unreadable=unreadable,
        heading_prefix="##",
    )

    lines.extend(
        [
            "",
            "> [!NOTE]",
            "> Counts reflect completed steps recorded in `transcript.jsonl`; "
            "the currently in-flight assistant response is recorded after the turn completes. "
            "Run `/token-usage` again to refresh this artifact.",
        ]
    )
    return "\n".join(lines)


def format_all_artifact(report: Mapping[str, Any]) -> str:
    """Render a rich GitHub Flavored Markdown dashboard for multi-conversation usage."""
    window = report.get("window") or {}
    label = window.get("label") or "Selected Window"
    conversations = report.get("conversations") or []
    combined_models = report.get("combined_models") or []
    combined_totals = report.get("combined_totals") or _totals_from_models([])
    quota = report.get("quota")

    model_names = [m["model"] for m in combined_models]
    models_label = ", ".join(f"`{name}`" for name in model_names) if model_names else "none recorded"
    compact_breakdown = (
        f"in {format_compact_tokens(combined_totals['input_tokens'])}"
        f" · cache {format_compact_tokens(combined_totals['cache_read_tokens'])}"
        f" · out {format_compact_tokens(combined_totals['output_tokens'])}"
    )
    reset_suffix = _format_window_reset_suffix(window, markdown=True)

    lines: List[str] = [
        f"# Token Usage & Quota ({label})",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| **Window** | `{window.get('since', '-')}` to `{window.get('until', '-')}`{reset_suffix} |",
    ]
    if window.get("fallback_reason"):
        lines.append(f"| **Window Note** | {window['fallback_reason']} |")
    lines.extend(
        [
            f"| **Conversations Matched** | {report.get('conversation_count', len(conversations))} |",
            f"| **Grand Total Tokens** | **{combined_totals['total_tokens']:,}** ({compact_breakdown}) |",
            f"| **Models Consumed** | {models_label} |",
            f"| **Total Model Calls** | {combined_totals['calls']:,} |",
        ]
    )
    if quota and quota.get("fetched_at"):
        lines.append(f"| **Quota Checked** | `{quota['fetched_at']}` |")

    low_buckets = _format_low_quota_warnings(quota)
    if low_buckets:
        lines.extend(
            [
                "",
                "> [!WARNING]",
                f"> Low rolling quota remaining: {'; '.join(low_buckets)}.",
            ]
        )

    lines.extend(["", "## Combined Models Consumed", ""])
    _append_markdown_model_table(
        lines,
        combined_models,
        combined_totals,
        empty_message="_No conversations with model usage found in this time window._",
    )
    _append_artifact_quota(lines, quota)

    lines.extend(["", "## Conversations", ""])
    if not conversations:
        lines.append("_No conversations with model usage found in this time window._")
    else:
        for conv in conversations:
            conv_id = conv.get("conversation_id") or "unknown"
            conv_name = conv.get("conversation_name") or "(untitled)"
            conv_models = conv.get("combined_models") or conv.get("models") or []
            conv_totals = conv.get("combined_totals") or conv.get("totals") or _totals_from_models([])
            conv_main_totals = conv.get("totals") or _totals_from_models([])
            conv_model_names = [m["model"] for m in conv_models]
            conv_models_label = (
                ", ".join(f"`{name}`" for name in conv_model_names)
                if conv_model_names
                else "none recorded"
            )
            lines.extend(
                [
                    f"### {conv_name} (`{conv_id}`)",
                    "",
                    f"- **Conversation Name**: {conv_name}",
                    f"- **Conversation ID**: `{conv_id}`",
                    f"- **Last Activity**: `{conv.get('last_activity') or '-'}`",
                    f"- **Grand Total Tokens**: **{conv_totals['total_tokens']:,}**",
                    f"- **Models Consumed**: {conv_models_label}",
                    f"- **Total Model Calls**: {conv_totals['calls']:,}",
                    f"- **Context Window (Main)**: {_format_context_window_summary(conv, markdown=True, include_bar=True)}",
                    "",
                ]
            )
            _append_markdown_model_table(lines, conv_models, conv_totals)
            _append_markdown_subagents(
                lines,
                main_totals=conv_main_totals,
                subagents=conv.get("subagents") or [],
                sub_totals=conv.get("subagent_totals") or _totals_from_models([]),
                unreadable=conv.get("unreadable_subagents") or [],
                heading_prefix="####",
            )
            lines.append("")

    lines.extend(
        [
            "> [!NOTE]",
            "> Counts reflect completed steps recorded in `transcript.jsonl` "
            "within the selected time window; any currently in-flight assistant response "
            "is recorded after the turn completes.",
        ]
    )
    return "\n".join(lines)


def format_text(report: Mapping[str, Any]) -> str:
    """Render a conversation token usage report as aligned plain text."""
    conv_id = report.get("conversation_id") or "unknown"
    models = report.get("combined_models") or report.get("models") or []
    totals = report.get("combined_totals") or report.get("totals") or _totals_from_models([])
    main_totals = report.get("totals") or _totals_from_models([])
    subagents = report.get("subagents") or []
    unreadable = report.get("unreadable_subagents") or []

    model_names = [m["model"] for m in models]
    lines: List[str] = [
        "Conversation Token Usage",
        f"Conversation ID : {conv_id}",
    ]
    if report.get("resolved_by") == "most_recent":
        lines.append("Resolution Note : Fell back to most recently modified transcript")
    lines.extend(
        [
            f"Grand Total     : {totals['total_tokens']:,} tokens ({totals['calls']:,} calls)",
            f"Models Consumed : {', '.join(model_names) if model_names else 'none recorded'}",
            f"Context Window  : {_format_context_window_summary(report, markdown=False)}",
            "",
        ]
    )

    _append_text_model_table(lines, models, totals)
    _append_text_subagents(
        lines,
        main_totals=main_totals,
        subagents=subagents,
        sub_totals=report.get("subagent_totals") or _totals_from_models([]),
        unreadable=unreadable,
    )
    _append_text_quota(lines, report.get("quota"))

    lines.append("")
    lines.append("Note: In-flight assistant response is recorded once the turn completes.")
    return "\n".join(lines)


def format_all_text(report: Mapping[str, Any]) -> str:
    """Render a multi-conversation windowed token usage report as plain text."""
    window = report.get("window") or {}
    label = window.get("label") or "Selected Window"
    conversations = report.get("conversations") or []
    combined_models = report.get("combined_models") or []
    combined_totals = report.get("combined_totals") or _totals_from_models([])
    model_names = [m["model"] for m in combined_models]
    reset_suffix = _format_window_reset_suffix(window, markdown=False)

    lines: List[str] = [
        f"Token Usage Summary ({label})",
        f"Window          : {window.get('since', '-')} to {window.get('until', '-')}{reset_suffix}",
    ]
    if window.get("fallback_reason"):
        lines.append(f"Window Note     : {window['fallback_reason']}")
    lines.extend(
        [
            f"Conversations   : {report.get('conversation_count', len(conversations))}",
            f"Grand Total     : {combined_totals['total_tokens']:,} tokens ({combined_totals['calls']:,} calls)",
            f"Models Consumed : {', '.join(model_names) if model_names else 'none recorded'}",
            "",
        ]
    )

    _append_text_model_table(
        lines,
        combined_models,
        combined_totals,
        empty_message="No conversations with model usage found in this time window.",
    )

    for conv in conversations:
        conv_id = conv.get("conversation_id") or "unknown"
        conv_name = conv.get("conversation_name") or "(untitled)"
        conv_models = conv.get("combined_models") or conv.get("models") or []
        conv_totals = conv.get("combined_totals") or conv.get("totals") or _totals_from_models([])
        conv_main_totals = conv.get("totals") or _totals_from_models([])
        conv_model_names = [m["model"] for m in conv_models]
        lines.extend(
            [
                "",
                "=" * 80,
                f"Conversation    : {conv_name}",
                f"Conversation ID : {conv_id}",
                f"Last Activity   : {conv.get('last_activity') or '-'}",
                f"Grand Total     : {conv_totals['total_tokens']:,} tokens ({conv_totals['calls']:,} calls)",
                f"Models Consumed : {', '.join(conv_model_names) if conv_model_names else 'none recorded'}",
                f"Context Window  : {_format_context_window_summary(conv, markdown=False)}",
                "",
            ]
        )
        _append_text_model_table(lines, conv_models, conv_totals)
        _append_text_subagents(
            lines,
            main_totals=conv_main_totals,
            subagents=conv.get("subagents") or [],
            sub_totals=conv.get("subagent_totals") or _totals_from_models([]),
            unreadable=conv.get("unreadable_subagents") or [],
        )

    _append_text_quota(lines, report.get("quota"))
    lines.append("")
    lines.append("Note: In-flight assistant response is recorded once the turn completes.")
    return "\n".join(lines)


def format_json(report: Mapping[str, Any]) -> str:
    """Render a conversation token usage report as pretty-printed JSON."""
    return json.dumps(report, indent=2)


def format_all_json(report: Mapping[str, Any]) -> str:
    """Render a multi-conversation token usage report as pretty-printed JSON."""
    return json.dumps(report, indent=2)


def format_all_statusline(report: Mapping[str, Any]) -> str:
    """Render a compact single-line summary for multi-conversation usage."""
    count = int(report.get("conversation_count", len(report.get("conversations") or [])))
    totals = report.get("combined_totals") or _totals_from_models([])
    models = report.get("combined_models") or []
    if count == 0 or (totals.get("calls", 0) == 0 and totals.get("total_tokens", 0) == 0):
        return f"Conversations: {count} | Tokens: 0"
    total_str = format_compact_tokens(totals["total_tokens"])
    in_str = format_compact_tokens(totals["input_tokens"])
    cache_str = format_compact_tokens(totals["cache_read_tokens"])
    out_str = format_compact_tokens(totals["output_tokens"])
    model_names = [m["model"] for m in models]
    models_part = ", ".join(model_names) if model_names else "unknown"
    return (
        f"Conversations: {count} | Tokens: {total_str} "
        f"(in {in_str} | cache {cache_str} | out {out_str}) | Models: {models_part}"
    )


def _format_statusline_ctx(
    used_tokens: Optional[int],
    max_tokens: Optional[int],
    used_pct: Optional[float],
) -> Optional[str]:
    if used_tokens is not None and used_tokens > 0:
        if max_tokens is not None and max_tokens > 0:
            pct = (
                used_pct
                if used_pct is not None
                else round((used_tokens / max_tokens) * 100.0, 1)
            )
            return f"{format_compact_tokens(used_tokens)}/{format_compact_context_limit(max_tokens)} ({pct:.1f}%)"
        return format_compact_tokens(used_tokens)
    if used_pct is not None:
        if max_tokens is not None and max_tokens > 0:
            return f"{used_pct:.1f}% of {format_compact_context_limit(max_tokens)}"
        return f"{used_pct:.1f}%"
    return None


def _extract_context_from_statusline_payload(
    payload: Mapping[str, Any],
) -> Dict[str, Any]:
    cw = payload.get("context_window")
    if not isinstance(cw, Mapping):
        return {"max_tokens": None, "used_percent": None, "used_tokens": None}

    raw_max = cw.get("context_window_size")
    max_tokens: Optional[int] = None
    if not isinstance(raw_max, bool) and isinstance(raw_max, (int, float)) and raw_max > 0:
        max_tokens = int(raw_max)

    raw_pct = cw.get("used_percentage")
    used_percent: Optional[float] = None
    if (
        not isinstance(raw_pct, bool)
        and isinstance(raw_pct, (int, float))
        and math.isfinite(float(raw_pct))
    ):
        used_percent = float(raw_pct)

    used_tokens: Optional[int] = None
    cur_usage = cw.get("current_usage")
    if isinstance(cur_usage, Mapping):
        inp = _first_present_int(cur_usage, ("input_tokens", "prompt_tokens"))
        cr = _first_present_int(
            cur_usage, ("cache_read_tokens", "cache_read_input_tokens", "cached_tokens")
        )
        cc = _first_present_int(
            cur_usage,
            ("cache_creation_tokens", "cache_write_tokens", "cache_creation_input_tokens"),
        )
        out = _first_present_int(cur_usage, ("output_tokens", "completion_tokens"))
        if any(v is not None for v in (inp, cr, cc, out)):
            used_tokens = max(0, inp or 0) + max(0, cr or 0) + max(0, cc or 0) + max(0, out or 0)

    return {
        "max_tokens": max_tokens,
        "used_percent": used_percent,
        "used_tokens": used_tokens,
    }


def format_statusline(
    report: Optional[Mapping[str, Any]],
    fallback_model: Optional[str] = None,
    runtime_context: Optional[Mapping[str, Any]] = None,
) -> str:
    """Render a compact single-line summary for the agy CLI status line."""
    rt = runtime_context if isinstance(runtime_context, Mapping) else {}
    rt_used = rt.get("used_tokens")
    rt_max = rt.get("max_tokens")
    rt_pct = rt.get("used_percent")
    rt_ctx_str = _format_statusline_ctx(rt_used, rt_max, rt_pct)

    if not report:
        parts = ["Tokens: 0"]
        if rt_ctx_str:
            parts.append(f"Ctx: {rt_ctx_str}")
        if fallback_model:
            parts.append(f"Model: {fallback_model}")
        return " | ".join(parts)

    totals = report.get("combined_totals") or report.get("totals") or _totals_from_models([])
    models = report.get("combined_models") or report.get("models") or []
    sub_totals = report.get("subagent_totals") or _totals_from_models([])

    if totals.get("calls", 0) == 0 and totals.get("total_tokens", 0) == 0:
        parts = ["Tokens: 0"]
        if rt_ctx_str:
            parts.append(f"Ctx: {rt_ctx_str}")
        if fallback_model:
            parts.append(f"Model: {fallback_model}")
        return " | ".join(parts)

    total_str = format_compact_tokens(totals["total_tokens"])
    in_str = format_compact_tokens(totals["input_tokens"])
    cache_str = format_compact_tokens(totals["cache_read_tokens"])
    out_str = format_compact_tokens(totals["output_tokens"])
    sub_suffix = ""
    if sub_totals.get("total_tokens", 0) > 0:
        sub_suffix = f" (+sub {format_compact_tokens(sub_totals['total_tokens'])})"

    rep_used, rep_max, rep_pct, _ = _extract_report_context(report)
    if rep_used > 0:
        ctx_str = _format_statusline_ctx(
            rep_used,
            rep_max if rep_max is not None else rt_max,
            rep_pct if rep_pct is not None else rt_pct,
        )
    else:
        ctx_str = rt_ctx_str
    ctx_part = f" | Ctx: {ctx_str}" if ctx_str else ""

    model_names = [m["model"] for m in models]
    if not model_names and fallback_model:
        model_names = [fallback_model]
    models_part = ", ".join(model_names) if model_names else "unknown"
    return (
        f"Tokens: {total_str} (in {in_str} | cache {cache_str} | out {out_str})"
        f"{sub_suffix}{ctx_part} | Models: {models_part}"
    )


def _extract_model_from_statusline_payload(payload: Mapping[str, Any]) -> Optional[str]:
    model = payload.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    if isinstance(model, Mapping):
        for key in ("id", "name", "display_name", "displayName"):
            val = model.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Display total tokens and models consumed by an Antigravity conversation."
    )
    parser.add_argument(
        "--conversation-id",
        help="Conversation ID to inspect (defaults to ANTIGRAVITY_CONVERSATION_ID or most recent).",
    )
    parser.add_argument(
        "--transcript-path",
        help="Explicit path to a transcript.jsonl file.",
    )
    parser.add_argument(
        "--app-data-dir",
        help="Override Antigravity app data directory (e.g. ~/.gemini/antigravity-cli).",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "artifact", "text", "json", "statusline"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--no-subagents",
        action="store_true",
        help="Exclude spawned subagent conversations from totals.",
    )
    parser.add_argument(
        "--no-quota",
        action="store_true",
        help="Skip fetching 5-hour and weekly rolling quota from `agy usage --json`.",
    )
    parser.add_argument(
        "--agy-bin",
        help="Optional explicit path to the `agy` CLI executable for quota queries.",
    )
    parser.add_argument(
        "--max-context-tokens",
        type=int,
        default=None,
        help="Override the current model's maximum context window size (positive integer tokens).",
    )
    parser.add_argument(
        "--all",
        nargs="?",
        const=_ALL_DEFAULT_SENTINEL,
        default=None,
        metavar="HOURS|5h|weekly",
        help=(
            "Display usage across all conversations active in the last N hours "
            "(default: 24), or in the current rolling quota bucket ('5h' or 'weekly')."
        ),
    )
    parser.add_argument(
        "--hours",
        metavar="HOURS|5h|weekly",
        help=(
            "Window for --all: positive number of hours, '5h' (current 5-hour "
            "rolling bucket), or 'weekly' (current weekly rolling bucket). Implies --all."
        ),
    )
    parser.add_argument(
        "--statusline-stdin",
        action="store_true",
        help="Read agy CLI statusLine JSON payload from stdin and emit a single status line.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.max_context_tokens is not None and args.max_context_tokens <= 0:
        print(
            f"Error: --max-context-tokens must be a positive integer, got {args.max_context_tokens}.",
            file=sys.stderr,
        )
        return 2

    all_mode = args.all is not None or args.hours is not None
    if all_mode:
        if args.all is not None and args.all != _ALL_DEFAULT_SENTINEL and args.hours is not None:
            print(
                "Error: Specify a window with either --all VALUE or --hours VALUE, not both.",
                file=sys.stderr,
            )
            return 2
        if args.conversation_id or args.transcript_path or args.statusline_stdin:
            print(
                "Error: --all / --hours cannot be combined with "
                "--conversation-id, --transcript-path, or --statusline-stdin.",
                file=sys.stderr,
            )
            return 2

        window_spec = args.hours if args.hours is not None else args.all
        include_quota = args.format != "statusline" and not args.no_quota
        try:
            report = analyze_all_conversations(
                window_spec=window_spec,
                app_data_dir=args.app_data_dir,
                include_subagents=not args.no_subagents,
                include_quota=include_quota,
                agy_bin=args.agy_bin,
                max_context_tokens=args.max_context_tokens,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        if args.format == "markdown":
            print(format_all_markdown(report))
        elif args.format == "artifact":
            print(format_all_artifact(report))
        elif args.format == "text":
            print(format_all_text(report))
        elif args.format == "json":
            print(format_all_json(report))
        elif args.format == "statusline":
            print(format_all_statusline(report))
        return 0

    transcript_path = args.transcript_path
    conversation_id = args.conversation_id
    fallback_model: Optional[str] = None
    runtime_ctx: Dict[str, Any] = {"max_tokens": None, "used_percent": None, "used_tokens": None}

    if args.statusline_stdin:
        raw_stdin = sys.stdin.read().strip()
        if raw_stdin:
            try:
                payload = json.loads(raw_stdin)
            except json.JSONDecodeError:
                payload = {}
            if isinstance(payload, Mapping):
                fallback_model = _extract_model_from_statusline_payload(payload)
                runtime_ctx = _extract_context_from_statusline_payload(payload)
                if not transcript_path and isinstance(payload.get("transcript_path"), str):
                    tx = payload["transcript_path"].strip()
                    if tx:
                        transcript_path = tx
                if not conversation_id:
                    cid = payload.get("conversation_id") or payload.get("session_id")
                    if isinstance(cid, str) and cid.strip():
                        conversation_id = cid.strip()
        try:
            report = analyze_conversation(
                transcript_path=transcript_path,
                conversation_id=conversation_id,
                app_data_dir=args.app_data_dir,
                include_subagents=not args.no_subagents,
                include_quota=False,
                max_context_tokens=args.max_context_tokens,
                runtime_max_context_tokens=runtime_ctx["max_tokens"],
                runtime_used_percent=runtime_ctx["used_percent"],
            )
        except (FileNotFoundError, ValueError, OSError):
            print(
                format_statusline(
                    None,
                    fallback_model=fallback_model,
                    runtime_context=runtime_ctx,
                )
            )
            return 0
        print(
            format_statusline(
                report,
                fallback_model=fallback_model,
                runtime_context=runtime_ctx,
            )
        )
        return 0

    include_quota = args.format != "statusline" and not args.no_quota
    try:
        report = analyze_conversation(
            transcript_path=transcript_path,
            conversation_id=conversation_id,
            app_data_dir=args.app_data_dir,
            include_subagents=not args.no_subagents,
            include_quota=include_quota,
            agy_bin=args.agy_bin,
            max_context_tokens=args.max_context_tokens,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.format == "markdown":
        print(format_markdown(report))
    elif args.format == "artifact":
        print(format_artifact(report))
    elif args.format == "text":
        print(format_text(report))
    elif args.format == "json":
        print(format_json(report))
    elif args.format == "statusline":
        print(format_statusline(report, fallback_model=fallback_model))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
