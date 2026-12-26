"""Synthetic diaries only. Ensure the index cannot leak across game paths."""

import asyncio
import json
from unittest.mock import Mock

import pytest

from civ_mcp import diary
from civ_mcp.telemetry import EVENT_DIARY_ROW, LocalSink


def record(turn, *, agent=True, note="新计划", ts="now"):
    return {
        "turn": turn,
        "is_agent": agent,
        "pid": 0 if agent else 1,
        "v": 1,
        "timestamp": ts,
        "reflections": {"tactical": note},
    }


def store(path, *rows):
    with path.open("ab") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\r\n")


def test_read_only_tail_after_append_and_rescan_after_edit(tmp_path, monkeypatch):
    f = tmp_path / "d.jsonl"
    for turn in range(1, 201):
        store(f, record(turn), record(turn, agent=False))
    idx = diary.DiaryIndex()
    assert idx.offset(f, 201) is None
    parse = Mock(wraps=diary._parse_row)
    monkeypatch.setattr(diary, "_parse_row", parse)
    store(f, record(201), record(201, agent=False))
    assert idx.offset(f, 201, appended=True) is not None
    assert parse.call_count == 2
    assert idx.offset(f, 202) is None and parse.call_count == 2
    assert [r["turn"] for r in idx.entries(f)] == [197, 198, 199, 200, 201]
    assert parse.call_count == 7
    assert len(idx.entries(f, last_n=1000)) == 50
    assert [r["turn"] for r in idx.entries(f, from_turn=30, to_turn=32)] == [30, 31, 32]
    assert len(idx.entries(f, turn=70)) == 1
    content = f.read_bytes()
    f.write_bytes(
        b"truncated record\n" + content.replace("新计划".encode(), b"manual edit", 1)
    )
    assert idx.entries(f, turn=1)[0]["reflections"]["tactical"] == "manual edit"


def test_cache_is_per_file_preserves_retry_order_and_supports_older_saves(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    idx = diary.DiaryIndex()
    store(
        a,
        record(20, note="a"),
        record(21),
        record(20, note="b"),
        record(20, ts="later", note="c"),
    )
    assert [entry["reflections"]["tactical"] for entry in idx.entries(a, turn=20)] == [
        "a | b",
        "c",
    ]
    diary.merge_agent_reflections(a, 20, {"tactical": "d"}, index=idx)
    assert idx.entries(a, last_n=1)[0]["reflections"]["tactical"] == "c | d"
    assert not idx.entries(b)
    store(b, record(4, note="other"))
    assert idx.offset(b, 20) is None
    assert idx.entries(b)[0]["reflections"]["tactical"] == "other"
    assert idx.entries(a, turn=4) == []
    a.write_bytes(b"")
    assert idx.entries(a) == []


@pytest.mark.parametrize(
    "partial", [b'{"partial":', b'{"turn":1,"reflections":{"tactical":"a"}}']
)
def test_interrupted_jsonl_does_not_consume_next_entry(tmp_path, partial):
    f = tmp_path / "diary_example_23_run.jsonl"
    f.write_bytes(partial)
    idx = diary.DiaryIndex()
    idx.refresh(f)
    sink = LocalSink(tmp_path)
    sink.start("run", {})
    sink.bind_game("example", 23)
    asyncio.run(sink.emit(EVENT_DIARY_ROW, record(2)))
    assert f.read_bytes().startswith(partial + b"\n")
    assert idx.offset(f, 2, appended=True) is not None
    assert idx.entries(f, last_n=1)[0]["turn"] == 2


def test_replaced_file_cannot_inherit_old_offsets(tmp_path):
    f = tmp_path / "diary"
    replacement = tmp_path / "other"
    idx = diary.DiaryIndex()
    store(f, record(12), record(13))
    assert idx.offset(f, 13) is not None
    store(replacement, record(91), record(92))
    replacement.replace(f)
    assert idx.offset(f, 13) is None and idx.offset(f, 92) is not None
