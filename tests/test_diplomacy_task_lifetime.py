"""Delayed war animations must never issue commands after the connection is released."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from civ_mcp import game_state, lua
from civ_mcp.game_state import GameState


def state(reply="OK:WAR_DECLARED|Rome"):
    return GameState(SimpleNamespace(execute_write=AsyncMock(return_value=[reply])))


def test_stop_cancels_all_delayed_actions_and_is_repeatable():
    async def run():
        game = state()
        await game.send_diplomatic_action(1, "DECLARE_SURPRISE_WAR")
        await game.send_diplomatic_action(2, "DECLARE_FORMAL_WAR")
        await asyncio.sleep(0)  # Start both delayed actions.
        pending = tuple(game._background_tasks)
        assert len(pending) == 2
        await game.stop_background_tasks()
        assert all(task.cancelled() for task in pending)
        assert not game._background_tasks
        await game.stop_background_tasks()
        assert game.conn.execute_write.await_count == 2

    asyncio.run(run())


def test_stop_between_close_and_dismiss_then_resume(monkeypatch):
    async def run():
        game = state("WARN:WAR_UNCERTAIN|Rome")
        between = asyncio.Event()

        async def wait_for_frame(delay):
            if delay == 1:
                between.set()
                await asyncio.Event().wait()

        monkeypatch.setattr(game_state.asyncio, "sleep", wait_for_frame)
        await game.send_diplomatic_action(3, "DECLARE_FORMAL_WAR")
        await asyncio.wait_for(between.wait(), timeout=1)
        await game.stop_background_tasks()
        assert not game._background_tasks
        writes = game.conn.execute_write
        assert writes.await_count == 2
        assert writes.await_args == call(lua.build_war_close_session(3))

        # A later request on the same application may run a fresh animation.
        monkeypatch.setattr(game_state.asyncio, "sleep", AsyncMock())
        await game.send_diplomatic_action(4, "DECLARE_SURPRISE_WAR")
        (task,) = game._background_tasks
        await task
        assert not game._background_tasks
        assert writes.await_count == 5
        assert writes.await_args_list[-2:] == [
            call(lua.build_war_close_session(4)),
            call(lua.build_war_dismiss_view()),
        ]

    asyncio.run(run())


@pytest.mark.parametrize("reply", ["ERR:CANNOT_DECLARE_WAR|Peace", ""])
def test_rejected_or_unconfirmed_request_leaves_no_task(reply):
    async def run():
        game = state(reply)
        await game.send_diplomatic_action(3, "DECLARE_FORMAL_WAR")
        assert not game._background_tasks
        game.conn.execute_write.assert_awaited_once()

    asyncio.run(run())
