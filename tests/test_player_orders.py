"""Player orders stay within the turn the agent saw, even under concurrency."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from lupa import lua51

from civ_mcp import server
from civ_mcp.game_state import GameState
from civ_mcp.orders import (
    PLAYER_ORDERS,
    OrderPaused,
    authorize_order,
    current_order,
    guard_order,
)


@pytest.fixture
def world():
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lambda line: lines.append(str(line))
    vm.execute("""
        player, turn, active, sent, commands = 0, 28, true, false, 0
        Game = {GetLocalPlayer=function() return player end, GetCurrentGameTurn=function() return turn end}
        Players={[0]={
            IsTurnActive=function() return active end,
            CanUnreadyTurn=function() return unready or false end,
        }}
        UI={
            HasSentTurnComplete=function() return sent end,
            IsProcessingMessages=function() return processing or false end,
            IsGameCoreBusy=function() return busy or false end,
        }
        ContextPtr={LookUpControl=function(_,path)
            if path==panel then return {IsHidden=function() return false end} end
        end}
    """)
    game = GameState(AsyncMock())
    game._observed_turn = 28
    game.get_core_turn = AsyncMock(return_value=28)

    def run(code):
        lines.clear()
        vm.execute(code)
        assert lines.pop() == "---END---"
        return list(lines)

    game.conn.execute_write.side_effect = run
    return vm, game, run


@pytest.mark.parametrize(
    "situation",
    [
        "active=false",
        "busy=true",
        "sent=true",
        "unready=true",
        "processing=true",
        "turn=29",
        "turn=27",
        "player=-1",
        "UI=nil",
        "ContextPtr=nil",
        'panel="/InGame/Diplomacy/DiplomacyDealView"',
        'panel="/InGame/WorldPopups/NaturalDisasterPopup"',
        'panel="/InGame/Screens/qd_dealpopup"',
    ],
)
def test_preflight_refuses_unconfirmed_control(world, situation):
    vm, game, _ = world
    vm.execute(situation)
    with pytest.raises(OrderPaused):
        asyncio.run(authorize_order(game))
    assert vm.globals().commands == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("_observed_turn", 27),
        ("_last_game_over", object()),
        ("_pending_end_turn", True),
        ("_unreported_advance", (27, 28)),
    ],
)
def test_order_rejected_before_dispatch_on_stale_state(world, field, value):
    _, game, _ = world
    setattr(game, field, value)
    with pytest.raises(OrderPaused):
        asyncio.run(authorize_order(game))
    game.conn.execute_write.assert_not_called()


@pytest.mark.parametrize("change", ["player=1", "turn=29", "sent=true", "active=false"])
def test_turn_change_in_final_action_frame(world, change):
    vm, game, run = world
    control = asyncio.run(authorize_order(game))
    vm.execute(change)
    script = guard_order(control, 'commands=commands+1;print("---END---")', ingame=True)
    assert run(script) == ["CIV6_ORDER_INTERRUPTED"]
    assert vm.globals().commands == 0


def _request(app, name):
    return SimpleNamespace(
        method="tools/call",
        params={"name": name, "arguments": {}},
        lifespan_context=app,
    )


@pytest.mark.parametrize(
    "first", ["unit_action", "purchase_item", "end_turn", "load_game_save"]
)
@pytest.mark.parametrize(
    "second", ["end_turn", "unit_action", "purchase_item", "dismiss_popup"]
)
def test_concurrent_mutations_cannot_be_replayed_on_the_next_turn(world, first, second):
    _, game, _ = world
    app = server.AppContext(game, Mock(), Mock(), Mock(), Mock(), Mock(), Mock())

    async def exercise():
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(ctx):
            if first in PLAYER_ORDERS:
                assert current_order().turn == 28
            started.set()
            await release.wait()
            return "done"

        active = asyncio.create_task(
            server._session_middleware(_request(app, first), slow)
        )
        await asyncio.wait_for(started.wait(), 1)
        assert current_order() is None
        retry = AsyncMock()
        answer = await server._session_middleware(_request(app, second), retry)
        assert answer.is_error and "IN_PROGRESS" in answer.content[0].text
        retry.assert_not_called()
        release.set()
        assert await active == "done"
        assert app.active_order is None and not app.ending_turn

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "name",
    [
        "get_turn_status",
        "get_game_overview",
        "respond_to_diplomacy",
        "respond_to_trade",
        "dismiss_popup",
        "queue_wc_votes",
    ],
)
def test_a_pending_turn_still_accepts_recovery_and_replies(world, name):
    _, game, _ = world
    game._pending_end_turn = True
    app = server.AppContext(game, Mock(), Mock(), Mock(), Mock(), Mock(), Mock())
    execute = AsyncMock(return_value="ok")
    assert asyncio.run(server._session_middleware(_request(app, name), execute)) == "ok"
    game.get_core_turn.assert_not_called()
    execute.assert_awaited_once()


def test_every_registered_mutation_has_an_explicit_policy():
    tools = asyncio.run(server.mcp.list_tools())
    actions = {
        tool.name for tool in tools if not tool.name.startswith(("get_", "list_"))
    }
    exceptions = {
        "end_turn",
        "recover_turn",
        "city_action",
        "queue_wc_votes",
        "respond_to_diplomacy",
        "respond_to_trade",
        "dismiss_popup",
        "launch_game",
        "run_lua",
        *server._GAME_TRANSITIONS,
    }
    assert actions - exceptions == PLAYER_ORDERS


@pytest.mark.parametrize(
    "panel",
    [
        "/InGame/WorldPopups/NaturalDisasterPopup",
        "/InGame/WorldPopups/NaturalWonderPopup",
        "/InGame/Diplomacy/DiplomacyDealView",
        "/InGame/FakePopups/PopupDialog",
    ],
)
def test_panel_arriving_between_preflight_and_action_prevents_ordinary_order(
    world, panel
):
    vm, gs, execute = world
    pinned = asyncio.run(authorize_order(gs))
    vm.globals().panel = panel
    script = guard_order(pinned, 'commands=commands+1; print("---END---")', ingame=True)
    assert execute(script) == ["CIV6_ORDER_PANEL"]
    assert vm.globals().commands == 0


@pytest.mark.parametrize("advance", [False, True])
def test_busy_preflight_waits_only_for_the_original_turn(world, monkeypatch, advance):
    vm, gs, execute = world
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    def read(script):
        row = execute(script)
        vm.execute("busy=false")
        return row

    vm.execute("busy=true")
    gs.conn.execute_write.side_effect = read
    gs.get_core_turn.side_effect = [28, 29 if advance else 28]
    if advance:
        with pytest.raises(OrderPaused, match="TURN_CHANGED"):
            asyncio.run(authorize_order(gs))
    else:
        assert asyncio.run(authorize_order(gs)).turn == 28
    assert gs.conn.execute_write.await_count == 2
    assert vm.globals().commands == 0


@pytest.mark.parametrize(
    "outcome",
    [
        "Game.GetWinningTeam=function()return 0,4 end",
        "Game.GetWinningTeam=function()return 1,1 end",
        "Players[0].IsAlive=function()return false end",
    ],
)
def test_result_before_or_between_preflight_and_dispatch_stops_orders(world, outcome):
    vm, game, execute = world
    approved = asyncio.run(authorize_order(game))
    vm.execute(outcome)
    # Some victory screens leave the current player active.
    with pytest.raises(OrderPaused, match="GAME OVER"):
        asyncio.run(authorize_order(game))
    for ingame in (True, False):
        script = guard_order(
            approved, 'commands=commands+1;print("---END---")', ingame=ingame
        )
        assert execute(script) == ["CIV6_GAME_FINISHED"]
    assert vm.globals().commands == 0
