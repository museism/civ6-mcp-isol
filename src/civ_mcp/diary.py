"""Diary feature — structured per-turn reflections, always on.

Writes/reads JSONL diary files stored in ~/.civ6-mcp/.
"""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path

DIARY_DIR = Path.home() / ".civ6-mcp"
_REFLECTION_FIELDS = ("tactical", "strategic", "tooling", "planning", "hypothesis")


def diary_path(civ: str, seed: int, run_id: str) -> Path:
    """Per-game diary file: diary_{civ}_{seed}_{run_id}.jsonl"""
    return DIARY_DIR / f"diary_{civ}_{seed}_{run_id}.jsonl"


def _parse_row(raw: bytes) -> dict | None:
    try:
        row = json.loads(raw)
    except ValueError:
        return None
    return row if isinstance(row, dict) else None


def _merge_fields(row: dict, reflections: dict) -> bool:
    """Append fresh notes only, preserving manual edits and previous retries."""
    existing = row.get("reflections") or {}
    if not isinstance(existing, dict) or not isinstance(reflections, dict):
        return False
    changed = False
    for field in _REFLECTION_FIELDS:
        new = reflections.get(field) or ""
        old = existing.get(field) or ""
        if not isinstance(new, str) or not isinstance(old, str):
            continue
        additions = [
            part
            for part in new.strip().split(" | ")
            if part and part not in old.strip().split(" | ")
        ]
        if additions:
            existing[field] = " | ".join(([old] if old else []) + additions)
            changed = True
    if changed:
        row["reflections"] = existing
    return changed


def merge_agent_reflections(
    path: Path, turn: int, new_reflections: dict
) -> dict | None:
    """Merge new reflections into the most recent agent row for this turn.

    Finds the last is_agent=True row matching the given turn, appends each
    non-empty reflection field with ' | ' separator, and rewrites the file.
    Returns the merged row dict if successful, None otherwise.
    """
    if not path.exists():
        return None
    lines = path.read_bytes().splitlines(keepends=True)
    for i in reversed(range(len(lines))):
        row = _parse_row(lines[i])
        if not row or row.get("turn") != turn:
            continue
        if not row.get("is_agent", "v" not in row and "reflections" in row):
            continue
        if not _merge_fields(row, new_reflections):
            return row
        # Never truncate the original diary if a write fails. Preserve all
        # other lines verbatim, including old formats and damaged fragments.
        lines[i] = json.dumps(row, separators=(",", ":")).encode("utf-8") + b"\n"
        with ExitStack() as cleanup:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                cleanup.callback(Path(tmp.name).unlink, missing_ok=True)
                tmp.writelines(lines)
            os.replace(tmp.name, path)
        return row
    return None


def read_diary_entries(path: Path) -> list[dict]:
    if not path.exists():
        return []
    entries = []
    # Older retries re-emitted the same snapshot locally. Group only exact
    # snapshot identities in the view; the file remains intact.
    snapshots = {}
    for line in path.read_bytes().splitlines():
        row = _parse_row(line)
        if not row:
            continue
        if (
            row.get("is_agent")
            and isinstance(row.get("turn"), int)
            and isinstance(row.get("pid"), int)
            and isinstance(row.get("timestamp"), str)
            and row["timestamp"]
        ):
            key = (row.get("turn"), row.get("pid"), row["timestamp"])
            if key in snapshots:
                _merge_fields(snapshots[key], row.get("reflections") or {})
                continue
            snapshots[key] = row
        entries.append(row)
    return entries


def format_diary_entry(e: dict) -> str:
    # New flat format (v2) — detected by "v" key
    if "v" in e:
        return _format_flat_entry(e)
    # Legacy nested format
    return _format_legacy_entry(e)


def _format_flat_entry(e: dict) -> str:
    """Format a v2 flat-key diary entry (one row per player, is_agent=True)."""
    t = e.get("turn", "?")
    r = e.get("reflections") or {}
    header = f"=== Turn {t} ==="
    score_line = (
        f"  Score: {e.get('score', '?')} | Cities: {e.get('cities', '?')} | "
        f"Pop: {e.get('pop', '?')} | "
        f"Sci: {e.get('science', '?')} | Cul: {e.get('culture', '?')} | "
        f"Gold: {e.get('gold', '?')} ({e.get('gold_per_turn', '?')}/t) | "
        f"Faith: {e.get('faith', '?')} | Favor: {e.get('favor', '?')} | "
        f"Explored: {e.get('exploration_pct', '?')}% | "
        f"Era: {e.get('era', '?')} ({e.get('era_score', '?')})"
    )
    stk = e.get("stockpiles")
    stk_line = ""
    if stk:
        parts = [f"{k}: {v}" for k, v in stk.items()]
        stk_line = "\n  Resources: " + ", ".join(parts)
    ref_lines = "\n".join(f"  {k}: {v}" for k, v in r.items())
    return f"{header}\n{score_line}{stk_line}\n{ref_lines}"


def _format_legacy_entry(e: dict) -> str:
    """Format a legacy nested-format diary entry."""
    t = e.get("turn", "?")
    s = e.get("score") or {}
    r = e.get("reflections") or {}
    header = f"=== Turn {t} ==="
    pop_str = f" Pop: {s['population']} |" if "population" in s else ""
    score_line = (
        f"  Score: {s.get('total', '?')} | Cities: {s.get('cities', '?')} |{pop_str} "
        f"Sci: {s.get('science', '?')} | Cul: {s.get('culture', '?')} | "
        f"Gold: {s.get('gold', '?')} ({s.get('gold_per_turn', '?')}/t) | "
        f"Faith: {s.get('faith', '?')} | Favor: {s.get('favor', '?')} | "
        f"Explored: {s.get('exploration_pct', '?')}% | "
        f"Era: {s.get('era', '?')} ({s.get('era_score', '?')})"
    )
    stk = s.get("stockpiles")
    stk_line = ""
    if stk:
        parts = []
        for name, v in stk.items():
            net = v.get("per_turn", 0) - v.get("demand", 0)
            parts.append(f"{name}: {v['amount']} ({net:+d}/t)")
        stk_line = "\n  Resources: " + ", ".join(parts)
    ref_lines = "\n".join(f"  {k}: {v}" for k, v in r.items())
    return f"{header}\n{score_line}{stk_line}\n{ref_lines}"
