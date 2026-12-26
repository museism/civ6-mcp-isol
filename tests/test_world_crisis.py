"""T187 World Congress results can be followed by a different crisis dialog."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from congress_stubs import CongressGame

from civ_mcp import turn_recovery
from civ_mcp import world_crisis as crisis


@pytest.fixture()
def game(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    g = CongressGame('turn=187;stage=0;visible="WorldCrisisPopup"')
    g.lua_states[14] = "WorldCrisisPopup"
    g.lua.globals().run(
        "WorldCrisisPopup",
        """
        local function button(hidden)
            local b=control(hidden,function()return disabled end)
            b.IsVisible=function() return not hidden() end
            return b
        end
        _G.title="紧急状况进行中"
        _G.handled=0
        Controls={
            TitleString=control(nil,nil,function()return title end),
            TrinketString=control(nil,nil,function()return "请求援助" end),
            CrisisTargetTitle=control(nil,nil,function()return "巴比伦" end),
            CrisisDuration=control(nil,nil,function()return "剩余 30 回合" end),
            SlideOnShow={IsReversing=function()return closing end},
            JoinButton=button(function()return not choice end),
            RejectButton=button(function()return not choice or mixed end),
            OKButton=button(function()return choice end),
        }
        local function result(which)
            _G.handled=handled+1
            _G.selected=which
            if fail then error("callback interrupted") end
            if not stuck then _G.visible="NONE" end
        end
        function OnClose() assert(not choice);result("acknowledge") end
        function OnJoinClicked() assert(choice);result("join") end
        function OnRejectClicked() assert(choice);result("reject") end
    """,
    )
    return g


def inspect(g):
    result = asyncio.run(crisis.inspect_crisis(g.gs))
    assert "请求援助" in result and "巴比伦" in result and "turn=187" in result
    return result.split("ticket=")[1].rstrip(".")


@pytest.mark.parametrize("action", ["acknowledge", "join", "reject"])
def test_acknowledge_and_decision_are_separate_and_single_use(game, action):
    game.lua.globals().choice = action != "acknowledge"
    t = inspect(game)
    other = "join" if action == "acknowledge" else "acknowledge"
    assert "unavailable" in asyncio.run(crisis.respond(game.gs, t, other))
    game.check("handled==0")
    result = asyncio.run(crisis.respond(game.gs, t, action))
    assert result.startswith("WORLD_CRISIS_CLOSED")
    assert game.lua.globals().selected == action
    assert "CHANGED" in asyncio.run(crisis.respond(game.gs, t, action))
    game.check("handled==1")


@pytest.mark.parametrize(
    "change",
    [
        "turn=188",
        "stage=1;visible='WorldCongressPopup'",
        "choice=true",
        "disabled=true",
        'title="另一事件"',
        'overlay="PopupDialog"',
        "paused=true",
        "network=true",
        "closing=true",
        "player=2",
    ],
)
def test_changed_crisis_screen_receives_no_answer(game, change):
    t = inspect(game)
    game.script(change)
    assert "WORLD_CRISIS_CLOSED" not in asyncio.run(
        crisis.respond(game.gs, t, "acknowledge")
    )
    game.check("handled==0")


@pytest.mark.parametrize("change", ["stuck=true", "fail=true"])
def test_no_repeat_on_missing_close(game, change):
    t = inspect(game)
    game.script(change)
    assert "UNCONFIRMED" in asyncio.run(crisis.respond(game.gs, t, "acknowledge"))
    assert "UNCONFIRMED" in asyncio.run(crisis.inspect_crisis(game.gs))
    game.check("handled==1")


def test_world_congress_then_new_crisis_reports_new_screen(game, monkeypatch):
    game.script('visible="WorldCongressPopup";page="RESULTS";choice=true')

    async def close(*args, **kwargs):
        game.script('visible="WorldCrisisPopup"')
        return "WC_NOTICE_CLOSED | WorldCongressPopup closed. Check get_turn_status."

    monkeypatch.setattr(turn_recovery.congress, "handle_panel", close)
    report = asyncio.run(turn_recovery.recover_turn(game.gs))
    assert report.startswith("PANEL|WorldCrisisPopup")
    assert "get_world_congress" in report and "PREVIOUS_SCREEN" in report
    assert "recover_turn" not in report
    assert "WORLD_CRISIS_CHOICE" in asyncio.run(crisis.inspect_crisis(game.gs))
    game.check("handled==0")


def test_incomplete_buttons_are_not_a_notice(game):
    game.script("choice=true;mixed=true")
    assert "UNCONFIRMED" in asyncio.run(crisis.inspect_crisis(game.gs))
    game.check("handled==0")
