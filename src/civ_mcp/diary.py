"""Diary feature — structured per-turn reflections, always on.

Writes/reads JSONL diary files stored in ~/.civ6-mcp/.
"""

from __future__ import annotations

import json
import os
import shutil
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


class DiaryIndex:
    """In-memory byte offsets for this session's agent rows, never game data.

    The file stays authoritative. Read just the new tail after our own
    append, but rebuild on reopen, external edits, truncation or replacement.
    A reload may revisit an earlier turn, so keep file order, not turn order.
    """

    def __init__(self) -> None:
        self._source: tuple[Path, int, int] | None = None
        self._size = self._mtime = 0
        self._complete = False
        self._last: dict[int, int] = {}
        self._groups: dict[tuple, list[int]] = {}

    def refresh(self, path: Path, *, appended: bool = False) -> None:
        if not path.exists():
            self.__init__()
            return
        if path.is_symlink():
            raise OSError("Refusing a redirected diary")
        st = path.stat()
        source = path, st.st_dev, st.st_ino
        same = self._source == source
        if same and (st.st_size, st.st_mtime_ns) == (self._size, self._mtime):
            return
        start = (
            self._size
            if appended and same and self._complete and st.st_size > self._size
            else 0
        )
        self._source = None  # a failed scan must never return partial results
        if start == 0:
            self._last.clear()
            self._groups.clear()
        offset = start
        with path.open("rb") as stream:
            stream.seek(start)
            for raw in stream:
                pos, offset = offset, offset + len(raw)
                self._complete = raw.endswith(b"\n")
                row = _parse_row(raw)
                if not row or type(row.get("turn")) is not int:
                    continue
                if not row.get("is_agent", "v" not in row and "reflections" in row):
                    continue
                turn, pid, ts = row["turn"], row.get("pid"), row.get("timestamp")
                self._last[turn] = pos
                if (
                    row.get("is_agent")
                    and type(pid) is int
                    and isinstance(ts, str)
                    and ts
                ):
                    key = turn, pid, ts
                else:
                    key = turn, pos
                self._groups.setdefault(key, []).append(pos)
        if offset != st.st_size:
            raise OSError("Diary changed while reading")
        self._source = source
        self._size, self._mtime = st.st_size, st.st_mtime_ns

    def offset(self, path: Path, turn: int, *, appended: bool = False) -> int | None:
        self.refresh(path, appended=appended)
        return self._last.get(turn)

    def entries(
        self,
        path: Path,
        *,
        last_n: int = 5,
        turn: int | None = None,
        from_turn: int | None = None,
        to_turn: int | None = None,
    ) -> list[dict]:
        self.refresh(path)
        groups = self._groups.items()
        if turn is not None:
            offsets = [items for key, items in groups if key[0] == turn]
        elif from_turn is not None or to_turn is not None:
            offsets = [
                items
                for key, items in groups
                if (from_turn is None or key[0] >= from_turn)
                and (to_turn is None or key[0] <= to_turn)
            ]
        else:
            offsets = list(self._groups.values())[-min(50, max(1, last_n)) :]
        if not offsets:
            return []
        entries = []
        with path.open("rb") as stream:
            for items in offsets:
                merged = None
                for pos in items:
                    stream.seek(pos)
                    row = _parse_row(stream.readline())
                    if row is None:
                        continue
                    if merged is None:
                        merged = row
                    else:
                        _merge_fields(merged, row.get("reflections") or {})
                if merged:
                    entries.append(merged)
        return entries


def merge_agent_reflections(
    path: Path, turn: int, new_reflections: dict, *, index: DiaryIndex | None = None
) -> dict | None:
    """Merge new reflections into the most recent agent row for this turn.

    Finds the last is_agent=True row matching the given turn, appends each
    non-empty reflection field with ' | ' separator, and rewrites the file.
    Returns the merged row dict if successful, None otherwise.
    """
    pos = (index or DiaryIndex()).offset(path, turn)
    if pos is None:
        return None
    stamp = path.stat()
    with ExitStack() as cleanup:
        with path.open("rb") as src:
            src.seek(pos)
            row = _parse_row(src.readline())
            if (
                not row
                or row.get("turn") != turn
                or not row.get("is_agent", "v" not in row and "reflections" in row)
            ):
                raise OSError("Diary changed during update")
            if not _merge_fields(row, new_reflections):
                return row
            end = src.tell()
            src.seek(0)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                cleanup.callback(Path(tmp.name).unlink, missing_ok=True)
                left = pos
                while left:
                    block = src.read(min(1024 * 1024, left))
                    if not block:
                        raise OSError("Diary truncated during update")
                    tmp.write(block)
                    left -= len(block)
                tmp.write(
                    json.dumps(row, separators=(",", ":")).encode("utf-8") + b"\n"
                )
                src.seek(end)
                shutil.copyfileobj(src, tmp)
        current = path.stat()
        if not os.path.samestat(stamp, current) or (
            stamp.st_size,
            stamp.st_mtime_ns,
        ) != (current.st_size, current.st_mtime_ns):
            raise OSError("Diary changed during update")
        os.replace(tmp.name, path)
    return row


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
