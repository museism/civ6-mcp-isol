"""Exercise the registered MCP handlers with a fake FireTuner and isolated files."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from mcp import Client

from civ_mcp import diary, game_launcher, heartbeat, load_screen, server, telemetry
from civ_mcp.binding import BindingError, BindingStore, GameKey, current_scope
from civ_mcp.connection import MapNotReady, TunerUnavailable
from civ_mcp.lua.models import GameOverStatus
from civ_mcp.lua.overview import parse_overview_response
from civ_mcp.settings import auto_recover_enabled

FIRST, SECOND = str(uuid4()), str(uuid4())
GAME = GameKey("china", 1, 2)
OTHER = GameKey("china", 1, 3)


def test_idle_unbound_server_never_claims_tuner(tmp_path, monkeypatch):
    for name in (
        "CIV_MCP_BIND_SESSION",
        "CIV_MCP_SAVE_FILE",
        "CIV_MCP_ALERT_WEBHOOK",
        "CIV_MCP_TELEMETRY_BUCKET",
        "CIV_MCP_ENABLE_WEB",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(heartbeat, "HEARTBEAT_PATH", tmp_path / "heartbeat.json")
    monkeypatch.setattr(telemetry, "LOCAL_DIR", tmp_path)
    conn = server.GameConnection()
    conn.execute_write = AsyncMock(return_value=["CLEAR"])

    async def run():
        async with server._services(conn) as app:
            assert await app.popup_watcher._poll() == "CRITICAL"
            conn.execute_write.assert_not_awaited()
            # A foreground action has now opened the socket.
            conn._writer = Mock(is_closing=Mock(return_value=False))
            try:
                assert await app.popup_watcher._poll() == "CLEAR"
            finally:
                conn._writer = None
            assert await app.popup_watcher._poll() == "CRITICAL"
            conn.execute_write.assert_awaited_once()

    asyncio.run(run())


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CIV_MCP_BIND_SESSION", "1")
    monkeypatch.setenv("CIV_MCP_AUTO_RECOVER", "1")
    monkeypatch.setenv("CIV_MCP_RUN_ID", "should-never-be-used")
    monkeypatch.setenv("CIV_MCP_SAVE_FILE", "should-never-be-loaded")
    monkeypatch.setenv("CIV_MCP_LANGUAGE", "zh-Hans")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(heartbeat, "HEARTBEAT_PATH", tmp_path / "heartbeat.json")
    monkeypatch.setattr(telemetry, "LOCAL_DIR", tmp_path)
    monkeypatch.setattr(diary, "DIARY_DIR", tmp_path)
    monkeypatch.setattr(game_launcher, "SINGLE_SAVE_DIR", str(tmp_path))
    monkeypatch.setattr(game_launcher, "SAVE_DIR", str(tmp_path / "auto"))
    store = BindingStore(tmp_path / "bindings.sqlite3")
    monkeypatch.setattr(server, "BindingStore", lambda: store)
    conn = server.GameConnection()
    conn.read_game_key = AsyncMock(return_value=GAME)
    conn.reconnect = AsyncMock()
    conn.disconnect = AsyncMock()
    conn.execute_read = AsyncMock(return_value=[])
    monkeypatch.setattr(server, "GameConnection", lambda: conn)
    watchers = Mock()
    monkeypatch.setattr(server.AppContext, "start_watchers", watchers)
    overview = AsyncMock(
        return_value=parse_overview_response(
            ["42|0|中国|秦始皇|80|-3|25.4|18.6|12|Mining|法典|2|3|120|8|2|7|9|12"]
        )
    )
    monkeypatch.setattr(server.GameState, "get_game_overview", overview)
    monkeypatch.setattr(
        server.GameState, "check_game_over", AsyncMock(return_value=None)
    )

    def unexpected(*args, **kwargs):
        pytest.fail("unscoped side effect")

    for attr in ("kill_game", "load_save_from_menu", "launch_game", "restart_and_load"):
        monkeypatch.setattr(game_launcher, attr, unexpected)
    for attr in ("_auto_boot", "_web_server", "CloudSink", "AlertSink"):
        monkeypatch.setattr(server, attr, unexpected)
    monkeypatch.setattr(conn, "connect", unexpected)
    monkeypatch.setattr(conn, "execute_write", unexpected)
    return SimpleNamespace(
        store=store, conn=conn, watchers=watchers, overview=overview, root=tmp_path
    )


async def tool(client, name, thread=FIRST, *, denied=False, **arguments):
    result = await client.call_tool(name, arguments, meta={"thread_id": thread})
    text = result.content[0].text
    assert bool(result.is_error) == denied, text
    return text


def test_unbound_process_is_inert_until_overview(env):
    async def run():
        async with Client(server.mcp, mode="legacy") as client:
            assert not list(env.root.iterdir())
            for name in (
                "get_diary",
                "list_saves",
                "kill_game",
                "restart_and_load",
                "get_units",
                "run_lua",
            ):
                await tool(client, name, denied=True)
            await tool(client, "get_game_overview", denied=True, unexpected=True)
            env.conn.read_game_key.assert_not_awaited()
            env.conn.read_game_key.side_effect = ConnectionError("no game")
            await tool(client, "get_game_overview", denied=True)
            assert env.store.lookup(FIRST) is None
            env.watchers.assert_not_called()
            env.overview.assert_not_awaited()
            assert not list(env.root.glob("*.json*"))
        assert not auto_recover_enabled()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_both_directions_and_diary_survive_reopening(env, mode):
    async def run():
        async with Client(server.mcp, mode=mode) as client:
            assert "中国" in await tool(client, "get_game_overview")
            first = env.store.lookup(FIRST)
            assert first and first.game == GAME
            env.watchers.assert_called_once()
            assert (env.root / f"heartbeat_{first.run_id}.json").exists()
            assert not (env.root / "heartbeat.json").exists()
            assert (env.root / f"log_china_1_{first.run_id}.jsonl").exists()
            assert not list(env.root.glob("*should-never*"))
            await tool(client, "get_diary", SECOND, denied=True)
            env.conn.read_game_key.return_value = OTHER
            for name in (
                "get_diary",
                "get_game_overview",
                "get_units",
                "kill_game",
                "restart_and_load",
                "load_save_from_menu",
                "end_turn",
            ):
                await tool(client, name, denied=True)
            env.overview.assert_awaited_once()
            assert env.store.lookup(FIRST) == first
        with pytest.raises(BindingError):
            current_scope()
        diary.diary_path("china", 1, first.run_id).write_text(
            json.dumps({"turn": 10, "reflections": {"tactical": "old diary"}})
        )
        env.conn.binding_conflict = False
        env.conn.read_game_key.return_value = GAME
        async with Client(server.mcp, mode=mode) as client:
            assert "其他会话" in await tool(
                client, "get_game_overview", SECOND, denied=True
            )
            assert env.store.lookup(SECOND) is None
            env.conn.read_game_key.return_value = OTHER
            env.conn.binding_conflict = False
            await tool(client, "get_game_overview", SECOND)
            assert "old diary" not in await tool(client, "get_diary", SECOND)
            assert env.store.lookup(SECOND).run_id != first.run_id
        env.conn.read_game_key.return_value = GAME
        async with Client(server.mcp, mode=mode) as client:
            assert "old diary" in await tool(client, "get_diary")
            assert env.store.lookup(FIRST) == first

    asyncio.run(run())


def test_menu_and_offline_saves_cannot_start_live_services(env, monkeypatch):
    env.store.claim(FIRST, GAME)
    load = AsyncMock(return_value="owner only")
    monkeypatch.setattr(game_launcher, "load_save_from_menu", load)

    async def run():
        async with Client(server.mcp) as client:
            assert "本局" in await tool(client, "list_saves")
            env.conn.reconnect.assert_not_awaited()
            await tool(client, "load_save_from_menu", denied=True)
            load.assert_not_awaited()
            env.conn.lua_states = {1: "MainMenu"}
            assert "owner only" in await tool(client, "load_save_from_menu")
            load.assert_awaited_once()
            env.conn.read_game_key.assert_not_awaited()
            env.watchers.assert_not_called()

    asyncio.run(run())


def test_missing_or_corrupt_database_never_falls_back_to_another_game(env):
    async def run():
        async with Client(server.mcp) as client:
            await tool(client, "get_game_overview")
            env.store.path.unlink()
            await tool(client, "get_game_overview", denied=True)
            env.store.path.write_bytes(b"broken database")
            await tool(client, "get_game_overview", denied=True)
            env.overview.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize(
    "error, pid, message",
    [
        (TunerUnavailable(), 12345, "PID 12345"),
        (TunerUnavailable(), None, "无法连接本机 FireTuner"),
        (MapNotReady(), None, "已连接 FireTuner"),
    ],
)
def test_map_not_loaded_and_port_busy_are_distinct(
    env, monkeypatch, error, pid, message
):
    env.conn.read_game_key.side_effect = error
    diagnose = Mock(return_value=pid)
    monkeypatch.setattr(game_launcher, "tuner_client_pid", diagnose)

    async def run():
        async with Client(server.mcp) as client:
            assert message in await tool(client, "get_game_overview", denied=True)
            assert env.store.lookup(FIRST) is None
            assert diagnose.called == isinstance(error, TunerUnavailable)

    asyncio.run(run())


def test_idle_release_preserves_scope_and_waits_for_long_calls(env, monkeypatch):
    monkeypatch.setattr(server, "_TUNER_IDLE_SECONDS", 0.025)
    disconnected = asyncio.Event()
    env.conn.disconnect.side_effect = disconnected.set

    async def probe():
        env.conn.binding_conflict = False
        return GAME

    env.conn.read_game_key.side_effect = probe

    async def run():
        async with Client(server.mcp) as client:
            await tool(client, "get_game_overview")
            first = env.store.lookup(FIRST)
            await asyncio.wait_for(disconnected.wait(), 2)
            assert env.conn.binding_conflict
            disconnected.clear()

            async def slow_overview():
                await asyncio.sleep(0.075)
                assert not disconnected.is_set()
                return env.overview.return_value

            env.overview.side_effect = slow_overview
            await tool(client, "get_game_overview")
            assert env.watchers.call_count == 2
            assert first == env.store.lookup(FIRST)
            assert not env.conn.binding_conflict
            await asyncio.wait_for(disconnected.wait(), 2)

    asyncio.run(run())


def test_continue_notice_is_a_normal_mcp_result_and_map_recovers(env, monkeypatch):
    scope = env.store.claim(FIRST, GAME)
    monkeypatch.setattr(load_screen, "waiting_for_continue", lambda s: s == scope)
    env.conn.read_game_key.side_effect = MapNotReady("still on the leader page")

    async def run():
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "get_game_overview", {}, meta={"thread_id": FIRST}
            )
            assert not result.is_error
            assert result.content[0].text == load_screen.WAITING_FOR_USER
            assert result.structured_content == {"result": load_screen.WAITING_FOR_USER}
            env.watchers.assert_not_called()
            env.overview.assert_not_called()
            env.conn.read_game_key.assert_awaited_once()
            # A successful native probe after the click overrides the old log.
            env.conn.read_game_key.side_effect = None
            env.conn.binding_conflict = False
            assert "中国" in await tool(client, "get_game_overview")
            assert env.store.lookup(FIRST) == scope
            env.watchers.assert_called_once()

    asyncio.run(run())


def test_log_cannot_override_wrong_game_or_busy_tuner(env, monkeypatch):
    env.store.claim(FIRST, GAME)
    monkeypatch.setattr(load_screen, "waiting_for_continue", lambda s: True)
    monkeypatch.setattr(game_launcher, "tuner_client_pid", lambda: 12345)

    async def run():
        async with Client(server.mcp) as client:
            env.conn.read_game_key.return_value = OTHER
            assert "不符" in await tool(client, "get_game_overview", denied=True)
            env.conn.read_game_key.side_effect = TunerUnavailable()
            assert "12345" in await tool(client, "get_game_overview", denied=True)
            env.overview.assert_not_called()

    asyncio.run(run())


def test_game_over_releases_immediately_without_changing_owner(env, monkeypatch):
    monkeypatch.setattr(server, "_TUNER_IDLE_SECONDS", 600)
    monkeypatch.setattr(
        server.GameState,
        "check_game_over",
        AsyncMock(
            return_value=GameOverStatus(
                True, False, "中国", "秦始皇", "VICTORY_RELIGIOUS", True
            )
        ),
    )

    async def run():
        async with Client(server.mcp) as client:
            await tool(client, "get_game_overview")
            env.conn.disconnect.assert_awaited_once()
            assert env.store.lookup(FIRST).game == GAME

    asyncio.run(run())


def test_watcher_game_over_can_release_after_a_request(env, monkeypatch):
    sessions = []

    class TrackedSession(server.BoundSession):
        def __init__(self):
            super().__init__()
            sessions.append(self)

    monkeypatch.setattr(server, "BoundSession", TrackedSession)
    disconnected = asyncio.Event()
    env.conn.disconnect.side_effect = disconnected.set

    async def run():
        async with Client(server.mcp) as client:
            await tool(client, "get_game_overview")
            (session,) = sessions
            timer = session._idle_task
            assert timer is not None
            await tool(client, "list_saves")
            assert session._idle_task is timer
            session.app.logger.finished.set()
            await asyncio.wait_for(disconnected.wait(), 2)
            assert not session.watching
            assert session._idle_task is None

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_mcp_restart_restores_pending_turn_and_never_resends(env, monkeypatch, mode):
    scope = env.store.claim(FIRST, GAME)
    receipt = env.store.reserve_turn(scope, 42)
    monkeypatch.setattr(server.GameState, "get_core_turn", AsyncMock(return_value=42))
    monkeypatch.setattr(
        server.GameState, "get_diplomacy_sessions", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        server.GameState, "get_pending_deals", AsyncMock(return_value=[])
    )

    async def only_status(script):
        assert "TURN_STATUS|" in script and "RequestAction" not in script
        return ["TURN_STATUS|42|true|false|false|false|false|true|NONE"]

    env.conn.execute_write = AsyncMock(side_effect=only_status)

    async def run():
        async with Client(server.mcp, mode=mode) as client:
            status = await tool(client, "get_turn_status")
            assert "TURN_RECHECK" in status and "DISPATCH_UNCONFIRMED(42)" in status
            assert "TURN_PENDING" in await tool(
                client, "unit_action", denied=True, unit_id=23, action="skip"
            )
            assert env.store.pending_turn(scope) == receipt
        async with Client(server.mcp, mode=mode) as client:
            result = await tool(client, "end_turn")
            assert "TURN_RETURNED" in result
            assert env.store.pending_turn(scope) is None
            assert env.conn.execute_write.await_count == 3

    asyncio.run(run())


def test_bound_cancellation_keeps_marker_through_the_report(env):
    scope = env.store.claim(FIRST, GAME)
    gs = server.GameState(env.conn)
    gs.sync_turn(env.store, scope)
    gs.begin_turn_request(42)
    receipt = env.store.pending_turn(scope)
    assert receipt.turn == 42
    gs.finish_turn_request()
    assert env.store.pending_turn(scope) == receipt
    gs._pending_end_turn = False
    gs._pending_end_turn_from = None
    gs._unreported_advance = (42, 43)
    gs.finish_turn_request()
    assert env.store.pending_turn(scope) == receipt
    gs._unreported_advance = None
    gs.finish_turn_request()
    assert env.store.pending_turn(scope) is None


def test_verified_load_resets_receipt(env):
    scope = env.store.claim(FIRST, GAME)
    env.store.reserve_turn(scope, 42)
    gs = server.GameState(env.conn)
    gs.sync_turn(env.store, scope)
    assert gs._pending_end_turn
    gs._record_save_load("0040")
    gs.finish_turn_request()
    assert env.store.pending_turn(scope) is None
