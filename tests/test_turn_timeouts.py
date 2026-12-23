"""Interrupt interactive MCP calls at each stage, without FireTuner."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from civ_mcp import end_turn, server
from civ_mcp.connection import GameConnection
from civ_mcp.game_state import GameState
from civ_mcp.lua.turn_diplomacy import build_checked_end_turn


def _app():
    return server.AppContext(
        GameState(AsyncMock()), AsyncMock(), Mock(), Mock(), Mock(), Mock(), Mock()
    )


def _request(session, name="end_turn"):
    return SimpleNamespace(
        method="tools/call", params={"name": name}, lifespan_context=session
    )


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("phase", ["preflight", "dispatch", "waiting", "report"])
def test_total_budget_includes_preflight_and_post_advance(monkeypatch, bound, phase):
    monkeypatch.delenv("CIV_MCP_AUTO_RECOVER", raising=False)
    monkeypatch.setattr(server, "_INTERACTIVE_TURN_SECONDS", 0.05)

    async def run():
        app = _app()
        gs = app.game
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))
        session = server.BoundSession() if bound else app
        if bound:
            session.app = app
            session.dispatch = lambda request, call: call(request)
        never = asyncio.Event()

        async def interrupted():
            if phase != "preflight":
                gs._pending_end_turn = True
                gs._pending_end_turn_from = 28
            if phase == "waiting":
                gs._turn_acknowledged = True
            if phase == "report":
                gs.check_game_over = AsyncMock(side_effect=never.wait)
                return await end_turn._report_advance(gs, 28, 29, None, [])
            await never.wait()

        async def send(_):
            return await server._logged(ctx, "end_turn", {}, interrupted)

        result = await server._session_middleware(_request(session), send)
        assert "TURN_CHECK_REQUIRED" in result.content[0].text
        assert "get_turn_status" in result.content[0].text
        assert not session.ending_turn
        state = {
            "preflight": "NO_PENDING",
            "dispatch": "DISPATCH_UNCONFIRMED(28)",
            "waiting": "LUA_REPLIED(28)",
            "report": "ADVANCED(28->29)",
        }[phase]
        assert end_turn.request_state(gs) == state
        assert state in app.logger.log_tool_call.await_args.args[2]
        if phase == "report":
            gs.end_turn = AsyncMock()
            receipt = await server.end_turn(ctx, "one", "two", "three", "four", "five")
            assert "Turn 28 -> 29" in receipt and "TURN_ADVANCED" in receipt
            gs.end_turn.assert_not_called()
            assert gs._unreported_advance is None
        gs.conn.execute_write.assert_not_called()

    asyncio.run(run())


def test_standard_client_does_not_queue_a_second_turn():
    async def run():
        app = _app()
        started = asyncio.Event()
        finish = asyncio.Event()

        async def wait(_):
            started.set()
            await finish.wait()
            return "finished"

        request = _request(app)
        active = asyncio.create_task(server._session_middleware(request, wait))
        await started.wait()
        retry = AsyncMock()
        for name in ("end_turn", "get_turn_status"):
            response = await server._session_middleware(_request(app, name), retry)
            assert "TURN_IN_PROGRESS" in response.content[0].text
        retry.assert_not_awaited()
        finish.set()
        assert await active == "finished"
        assert not app.ending_turn

    asyncio.run(run())


def test_standard_connection_never_replays_a_lost_end_turn(monkeypatch):
    monkeypatch.delenv("CIV_MCP_BIND_SESSION", raising=False)
    conn = GameConnection()
    conn._ensure_game_states = AsyncMock()
    conn.ingame_index = 5
    conn._locked_execute = AsyncMock(side_effect=ConnectionResetError("lost reply"))
    conn.reconnect = AsyncMock()
    with pytest.raises(ConnectionError):
        asyncio.run(conn.execute_write(build_checked_end_turn(28, None, "CLEAR")))
    conn._locked_execute.assert_awaited_once()
    conn.reconnect.assert_not_called()
