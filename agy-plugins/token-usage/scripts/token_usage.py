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
import os
import re
import sys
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


def parse_transcript_file(
    path: Path,
    conversation_id: Optional[str] = None,
    include_subagents: bool = True,
) -> Dict[str, Any]:
    """Parse a single transcript.jsonl file and aggregate model token usage."""
    steps, malformed_lines = _read_jsonl_steps(path)
    buckets: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    latest_context_tokens = 0
    latest_model: Optional[str] = None

    for step in steps:
        rec = _extract_usage_record(step)
        if rec is None:
            continue
        model = rec["model"]
        if model not in buckets:
            buckets[model] = _new_model_bucket(model, rec["created_at"])
            order.append(model)
        _merge_bucket_values(buckets[model], rec)
        latest_context_tokens = rec["total_tokens"]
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
        "latest_model": latest_model,
        "models": models,
        "totals": totals,
        "subagent_refs": subagent_refs,
    }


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
) -> Dict[str, Any]:
    parsed = parse_transcript_file(
        tx_path,
        conversation_id=conversation_id,
        include_subagents=include_subagents,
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

            subagents.append(
                {
                    "conversation_id": sub_cid,
                    "role": role,
                    "depth": depth + 1,
                    "transcript_path": sub_data["transcript_path"],
                    "models": sub_data["models"],
                    "totals": sub_data["totals"],
                    "latest_context_tokens": sub_data["latest_context_tokens"],
                    "latest_model": sub_data["latest_model"],
                }
            )
            subagents.extend(sub_data["subagents"])
            unreadable_subagents.extend(sub_data["unreadable_subagents"])

    parsed.pop("subagent_refs", None)
    parsed["subagents"] = subagents
    parsed["unreadable_subagents"] = unreadable_subagents
    return parsed


def analyze_conversation(
    transcript_path: Optional[str] = None,
    conversation_id: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    include_subagents: bool = True,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Resolve and analyze an Antigravity conversation (and optional subagents)."""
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

    return {
        "conversation_id": resolved_cid,
        "transcript_path": str(tx_path),
        "resolved_by": resolved_by,
        "include_subagents": include_subagents,
        "malformed_lines": main["malformed_lines"],
        "latest_context_tokens": main["latest_context_tokens"],
        "latest_model": main["latest_model"],
        "models": main["models"],
        "totals": main["totals"],
        "subagents": main["subagents"],
        "subagent_totals": subagent_totals,
        "unreadable_subagents": main["unreadable_subagents"],
        "combined_models": combined_models,
        "combined_totals": combined_totals,
    }


def format_compact_tokens(n: int) -> str:
    """Format an integer token count compactly (e.g., 950, 12.4k, 1.3M)."""
    abs_n = abs(n)
    if abs_n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if abs_n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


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
            f"- **Latest Context Window (Main)**: {report.get('latest_context_tokens', 0):,} tokens"
            + (
                f" (`{report['latest_model']}`)"
                if report.get("latest_model")
                else ""
            ),
            "",
        ]
    )

    if not models:
        lines.append("_No model usage steps recorded yet._")
    else:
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

    if subagents:
        sub_totals = report.get("subagent_totals") or _totals_from_models([])
        lines.extend(
            [
                "",
                "#### Main vs. Subagents",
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
        lines.extend(["", "#### Inaccessible Subagents", ""])
        for entry in unreadable:
            role_part = f" ({entry['role']})" if entry.get("role") else ""
            lines.append(
                f"- `{entry['conversation_id']}`{role_part}: {entry.get('error', 'unreadable')}"
            )

    lines.extend(
        [
            "",
            "_Note: Counts reflect completed steps recorded in `transcript.jsonl`; "
            "the currently in-flight assistant response is recorded after the turn completes._",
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
            f"Latest Context  : {report.get('latest_context_tokens', 0):,} tokens"
            + (f" ({report['latest_model']})" if report.get("latest_model") else ""),
            "",
        ]
    )

    if not models:
        lines.append("No model usage steps recorded yet.")
    else:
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

    if subagents:
        sub_totals = report.get("subagent_totals") or _totals_from_models([])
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

    lines.append("")
    lines.append("Note: In-flight assistant response is recorded once the turn completes.")
    return "\n".join(lines)


def format_json(report: Mapping[str, Any]) -> str:
    """Render a conversation token usage report as pretty-printed JSON."""
    return json.dumps(report, indent=2)


def format_statusline(
    report: Optional[Mapping[str, Any]],
    fallback_model: Optional[str] = None,
) -> str:
    """Render a compact single-line summary for the agy CLI status line."""
    if not report:
        if fallback_model:
            return f"Tokens: 0 | Model: {fallback_model}"
        return "Tokens: 0"

    totals = report.get("combined_totals") or report.get("totals") or _totals_from_models([])
    models = report.get("combined_models") or report.get("models") or []
    sub_totals = report.get("subagent_totals") or _totals_from_models([])

    if totals.get("calls", 0) == 0 and totals.get("total_tokens", 0) == 0:
        if fallback_model:
            return f"Tokens: 0 | Model: {fallback_model}"
        return "Tokens: 0"

    total_str = format_compact_tokens(totals["total_tokens"])
    in_str = format_compact_tokens(totals["input_tokens"])
    cache_str = format_compact_tokens(totals["cache_read_tokens"])
    out_str = format_compact_tokens(totals["output_tokens"])
    sub_suffix = ""
    if sub_totals.get("total_tokens", 0) > 0:
        sub_suffix = f" (+sub {format_compact_tokens(sub_totals['total_tokens'])})"

    model_names = [m["model"] for m in models]
    if not model_names and fallback_model:
        model_names = [fallback_model]
    models_part = ", ".join(model_names) if model_names else "unknown"
    return (
        f"Tokens: {total_str} (in {in_str} | cache {cache_str} | out {out_str})"
        f"{sub_suffix} | Models: {models_part}"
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
        choices=("markdown", "text", "json", "statusline"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--no-subagents",
        action="store_true",
        help="Exclude spawned subagent conversations from totals.",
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

    transcript_path = args.transcript_path
    conversation_id = args.conversation_id
    fallback_model: Optional[str] = None

    if args.statusline_stdin:
        raw_stdin = sys.stdin.read().strip()
        if raw_stdin:
            try:
                payload = json.loads(raw_stdin)
            except json.JSONDecodeError:
                payload = {}
            if isinstance(payload, Mapping):
                fallback_model = _extract_model_from_statusline_payload(payload)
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
            )
        except (FileNotFoundError, ValueError, OSError):
            print(format_statusline(None, fallback_model=fallback_model))
            return 0
        print(format_statusline(report, fallback_model=fallback_model))
        return 0

    try:
        report = analyze_conversation(
            transcript_path=transcript_path,
            conversation_id=conversation_id,
            app_data_dir=args.app_data_dir,
            include_subagents=not args.no_subagents,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.format == "markdown":
        print(format_markdown(report))
    elif args.format == "text":
        print(format_text(report))
    elif args.format == "json":
        print(format_json(report))
    elif args.format == "statusline":
        print(format_statusline(report, fallback_model=fallback_model))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
