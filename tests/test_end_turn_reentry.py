"""The MCP turn boundary, with local in-memory game doubles and temporary diaries."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from civ_mcp import diary, server
from civ_mcp import lua as lq
from civ_mcp.game_state import GameState
from civ_mcp.logger import GameLogger
from civ_mcp.telemetry import EVENT_DIARY_ROW, LocalSink, TelemetryEmitter


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    monkeypatch.setattr(diary, "DIARY_DIR", tmp_path)
    monkeypatch.setattr(server.heartbeat, "write", Mock())

    def reopen(remote=None):
        emitter = TelemetryEmitter()
        emitter.add_sink(LocalSink(tmp_path))
        if remote:
            emitter.add_sink(remote)
        emitter.start(run_id="reentry", metadata={})
        logger = GameLogger(emitter)
        logger.bind_game("china", 123)
        game = GameState(AsyncMock())
        game.get_game_identity = AsyncMock(return_value=("china", 123))
        game.get_game_overview = AsyncMock(
            return_value=SimpleNamespace(turn=78, player_id=0)
        )
        game.get_diary_snapshot = AsyncMock(
            return_value=lq.DiarySnapshot(
                players=[
                    lq.PlayerRow(
                        0, "中国", "永乐", True, 68, 3, 10, 13, 5, 70, 6, 1, 0, 2, 1
                    ),
                    lq.PlayerRow(
                        8, "朝鲜", "善德", False, 80, 4, 12, 15, 5, 90, 9, 2, 1, 2, 1
                    ),
                ],
                cities=[
                    lq.CityRow(
                        0, 1, "北京", 3, 5, 8, 2, 4, 1, 0, 5, 0, 1, "", "", 100, 0
                    )
                ],
            )
        )
        game.end_turn = AsyncMock(return_value="Turn paused — TURN_PROCESSING")
        game.submit_congress = AsyncMock()
        app = SimpleNamespace(
            game=game,
            logger=logger,
            spatial=SimpleNamespace(set_turn=Mock(), record=AsyncMock()),
            camera=Mock(),
            watchdog=Mock(),
            map_capture=SimpleNamespace(bind_game=Mock(), capture=AsyncMock()),
        )
        return SimpleNamespace(
            request_context=SimpleNamespace(lifespan_context=app)
        ), game

    return SimpleNamespace(
        reopen=reopen,
        path=diary.diary_path("china", 123, "reentry"),
        cities=tmp_path / "diary_china_123_reentry_cities.jsonl",
    )


def _submit(ctx, tactical="发现奇观"):
    return asyncio.run(
        server.end_turn(ctx, tactical, "score 68", "waiting", "move next turn", "T80")
    )


def test_same_turn_retries_and_reopen_keep_one_snapshot(session):
    ctx, game = session.reopen()
    _submit(ctx)
    _submit(ctx, "确认回合")
    _submit(ctx)
    game.get_diary_snapshot.assert_awaited_once()
    ctx, restarted = session.reopen()
    _submit(ctx, "服务重连")
    restarted.get_diary_snapshot.assert_not_awaited()
    rows = [json.loads(line) for line in session.path.read_bytes().splitlines()]
    assert len(rows) == 2 and [r["pid"] for r in rows] == [0, 8]
    assert rows[0]["reflections"]["tactical"] == "发现奇观 | 确认回合 | 服务重连"
    assert rows[0]["reflections"]["strategic"] == "score 68"
    assert len(session.cities.read_bytes().splitlines()) == 1


def test_reconciling_an_advanced_turn_cannot_rewrite_notes(session):
    ctx, game = session.reopen()
    _submit(ctx)
    original = session.path.read_bytes()
    game._pending_end_turn = True
    game._pending_end_turn_from = 78
    game.get_game_overview.return_value.turn = 79
    game.end_turn.return_value = "Turn 78 -> 79"
    assert "Turn 78 -> 79" in _submit(ctx, "等待旧请求")
    assert session.path.read_bytes() == original
    game._pending_end_turn = False
    game._pending_end_turn_from = None
    game.end_turn.return_value = "Turn 79 -> 80"
    _submit(ctx, "第79回合新决策")
    entries = [row for row in diary.read_diary_entries(session.path) if row["is_agent"]]
    assert [(row["turn"], row["reflections"]["tactical"]) for row in entries] == [
        (78, "发现奇观"),
        (79, "第79回合新决策"),
    ]


def test_no_overview_does_not_rewrite_previous_turn(session):
    ctx, game = session.reopen()
    _submit(ctx)
    original = session.path.read_bytes()
    game.get_game_overview.side_effect = ConnectionError("unknown turn")
    assert "TURN_UNCONFIRMED" in _submit(ctx, "未知回合")
    game.end_turn.assert_awaited_once()
    assert session.path.read_bytes() == original


def test_mismatched_ui_cannot_merge_stale_reflections(session):
    ctx, game = session.reopen()
    game.get_game_overview.return_value.turn = 23
    _submit(ctx)
    original = session.path.read_bytes()
    game.get_game_overview.return_value.core_turn = 24
    _submit(ctx, "等待界面同步")
    assert session.path.read_bytes() == original
    game.get_diary_snapshot.assert_awaited_once()
    game.end_turn.assert_awaited_once()


@pytest.mark.parametrize("repeat_notes", [True, False])
def test_reconciliation_never_needs_or_updates_reflections(session, repeat_notes):
    ctx, game = session.reopen()
    _submit(ctx)
    original = session.path.read_bytes()
    game._pending_end_turn = True
    game._pending_end_turn_from = 78
    game.get_game_overview.side_effect = AssertionError("Do not start a new turn")
    game.end_turn.return_value = "Turn paused — TURN_RETURNED"
    result = (
        _submit(ctx, "新消息") if repeat_notes else asyncio.run(server.end_turn(ctx))
    )
    assert "TURN_RETURNED" in result
    game.end_turn.assert_awaited_with(expected_turn=78)
    assert session.path.read_bytes() == original
    game.get_diary_snapshot.assert_awaited_once()


@pytest.mark.parametrize(
    "supplied,observed", [(77, 78), (79, 78), (78, 77), (None, 77)]
)
def test_stale_request_cannot_end_a_different_turn_or_write_diary(
    session, supplied, observed
):
    ctx, game = session.reopen()
    game._observed_turn = observed
    result = asyncio.run(
        server.end_turn(ctx, "a", "b", "c", "d", "e", expected_turn=supplied)
    )
    assert "TURN_CHANGED" in result
    game.end_turn.assert_not_called()
    game.get_diary_snapshot.assert_not_called()
    assert not session.path.exists()


def test_existing_manual_notes_and_unrelated_bytes_survive_update(session):
    corrupted = b"\xffinterrupted\r\n"
    manual = {"turn": 78, "reflections": {"tactical": "手动记录", "other": "保留"}}
    after = b'{"turn":78,"v":1,"pid":8,"is_agent":false}\r\n'
    session.path.write_bytes(
        corrupted + json.dumps(manual, ensure_ascii=False).encode() + b"\n" + after
    )
    ctx, game = session.reopen()
    _submit(ctx)
    game.get_diary_snapshot.assert_not_awaited()
    data = session.path.read_bytes()
    assert data.startswith(corrupted) and data.endswith(after)
    saved = diary.read_diary_entries(session.path)[0]["reflections"]
    assert saved["tactical"] == "手动记录 | 发现奇观"
    assert saved["other"] == "保留"


def test_history_replayed_rows_collapsed_in_view_only(session):
    row = {"turn": 78, "timestamp": "2026-12-22T08:00:00Z", "pid": 0, "is_agent": True}
    notes = ["原始", "原始 | 补充", "原始 | 补充 | 追加"]
    text = "".join(
        json.dumps(dict(row, reflections={"tactical": v})) + "\n" for v in notes
    )
    session.path.write_bytes(text.encode())
    (entry,) = diary.read_diary_entries(session.path)
    assert entry["reflections"]["tactical"] == "原始 | 补充 | 追加"
    assert session.path.read_bytes() == text.encode()


def test_failed_replace_preserves_original_and_removes_temp(session, monkeypatch):
    ctx, _ = session.reopen()
    _submit(ctx)
    original = session.path.read_bytes()
    before = set(session.path.parent.iterdir())
    monkeypatch.setattr(diary.os, "replace", Mock(side_effect=PermissionError("busy")))
    with pytest.raises(PermissionError):
        diary.merge_agent_reflections(session.path, 78, {"tactical": "new"})
    assert session.path.read_bytes() == original
    assert set(session.path.parent.iterdir()) == before


def test_merge_notifies_nonlocal_sink_without_second_local_append(session, monkeypatch):
    monkeypatch.delenv("CIV_MCP_BIND_SESSION")
    remote = Mock(emit=AsyncMock())
    ctx, _ = session.reopen(remote)
    _submit(ctx)
    remote.emit.reset_mock()
    _submit(ctx, "追加")
    assert len(session.path.read_bytes().splitlines()) == 2
    updates = [
        e.args[1] for e in remote.emit.await_args_list if e.args[0] == EVENT_DIARY_ROW
    ]
    assert (
        len(updates) == 1 and updates[0]["reflections"]["tactical"] == "发现奇观 | 追加"
    )


@pytest.mark.parametrize("strict", [True, False])
def test_bound_congress_retries_never_vote_or_end_turn_implicitly(
    session, monkeypatch, strict
):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1" if strict else "0")
    ctx, game = session.reopen()
    game.end_turn.return_value = "World Congress fires this turn"
    for _ in range(3):
        _submit(ctx)
    game.submit_congress.assert_not_awaited()


@pytest.mark.parametrize("cancel", [False, True])
def test_concurrent_end_turn_retry_is_rejected_without_queueing(cancel):
    async def run():
        session = server.BoundSession()
        request = SimpleNamespace(
            method="tools/call", params={"name": "end_turn"}, lifespan_context=session
        )
        started, release = asyncio.Event(), asyncio.Event()

        async def send(*_):
            started.set()
            await release.wait()
            return {"result": "Turn 78 -> 79"}

        session.dispatch = AsyncMock(side_effect=send)
        first = asyncio.create_task(server._session_middleware(request, AsyncMock()))
        await started.wait()
        second = await asyncio.wait_for(
            server._session_middleware(request, AsyncMock()), 1
        )
        assert second.is_error and "TURN_IN_PROGRESS" in second.content[0].text
        session.dispatch.assert_awaited_once()
        if cancel:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            release.set()
            assert await first == {"result": "Turn 78 -> 79"}
        release.set()
        await server._session_middleware(request, AsyncMock())
        assert session.dispatch.await_count == 2

    asyncio.run(run())
