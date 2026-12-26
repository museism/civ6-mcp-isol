"""Run the popup scanner on simulated Lua contexts without a game or desktop."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp import game_launcher, game_lifecycle
from civ_mcp.lua import SENTINEL

lua51 = pytest.importorskip("lupa.lua51")

TECH = "TechCivicCompletedPopup"


@pytest.fixture
def popups(monkeypatch):
    monkeypatch.setattr(
        game_launcher, "dismiss_crash_dialogs", AsyncMock(return_value=[])
    )
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        active, sent, calls = true, false, 0
        Game = {GetLocalPlayer=function() return 0 end}
        Players = {[0]={IsTurnActive=function() return active end}}
        UI = {
            GetInterfaceMode=function() return 1 end,
            HasSentTurnComplete=function() return sent end,
        }
        InterfaceModeTypes = {CINEMATIC=2}
        visible = {TechCivicCompletedPopup=true, InvitePopup=true}
        ids = {[50]="InvitePopup", [51]="TechCivicCompletedPopup", [52]="WorldCrisisPopup"}
        ContextPtr = {
            GetID=function() return ids[current] or "Other" end,
            IsHidden=function() return not visible[ids[current]] end,
            LookUpControl=function(_, path)
                local name=path:match("/InGame/(.+)$")
                return {IsHidden=function() return not visible[name] end}
            end,
        }
        function Close()
            calls=calls+1
            assert(ids[current]=="TechCivicCompletedPopup")
            visible[ids[current]]=false
        end
    """)
    conn = AsyncMock()
    conn.lua_states = {50: "InvitePopup", 51: TECH, 52: "WorldCrisisPopup"}

    def execute(script, index=0):
        vm.globals().current = index
        lines.clear()
        vm.execute(script)
        assert lines.pop() == SENTINEL
        return lines.copy()

    def in_state(index, script, **kwargs):
        vm.execute(vm.globals().before or "")
        return execute(script, index)

    conn.execute_write.side_effect = execute
    conn.execute_in_state.side_effect = in_state
    return vm, conn


@pytest.mark.parametrize("hook", ["", "OnClose=Close; Close=nil"])
def test_turn_74_tech_popup_does_not_scan_or_claim_invites(popups, hook):
    vm, conn = popups
    vm.execute(hook)
    assert asyncio.run(game_lifecycle.dismiss_popup(conn)) == f"Dismissed: {TECH}"
    assert vm.eval("visible.InvitePopup and calls==1")
    conn.execute_in_state.assert_awaited_once()
    assert conn.execute_in_state.await_args.args[0] == 51


@pytest.mark.parametrize(
    "change",
    [
        "visible.TechCivicCompletedPopup=false",
        "visible.DiplomacyActionView=true",
        "visible.DiplomacyDealView=true",
        "sent=true",
        "active=false",
    ],
)
def test_no_state_scan_during_diplomacy_or_ai_processing(popups, change):
    vm, conn = popups
    vm.execute(change)
    assert "Dismissed:" not in asyncio.run(game_lifecycle.dismiss_popup(conn))
    conn.execute_in_state.assert_not_awaited()


@pytest.mark.parametrize(
    "change, count",
    [
        ("Close=nil", 0),
        ("Close=function() calls=calls+1 end", 1),
        ("Close=function() calls=calls+1; return false end", 1),
        ("OnClose=Close; Close=function() calls=calls+1; error('failed') end", 1),
        ('ids[51]="InvitePopup"', 0),
        ("sent=true", 0),
        ("active=false", 0),
        ("visible.DiplomacyActionView=true", 0),
        ("visible.DiplomacyDealView=true", 0),
        ("visible.TechCivicCompletedPopup=false", 0),
    ],
)
def test_not_closed_or_changed_in_flight_is_not_reported_or_retried(
    popups, change, count
):
    vm, conn = popups
    vm.globals().before = change
    result = asyncio.run(game_lifecycle.dismiss_popup(conn))
    assert "Dismissed:" not in result
    assert "unconfirmed" in result
    assert vm.globals().calls == count
    conn.execute_in_state.assert_awaited_once()


@pytest.mark.parametrize(
    "observations",
    [[], ["EXCL_VISIBLE"], ["EXCL_VISIBLE|InvitePopup"], RuntimeError("offline")],
)
def test_unknown_or_failed_precheck_never_falls_back_to_broad_scan(
    popups, observations
):
    _, conn = popups
    conn.execute_write.side_effect = [[], observations]
    assert "Dismissed:" not in asyncio.run(game_lifecycle.dismiss_popup(conn))
    conn.execute_in_state.assert_not_awaited()


def test_missing_state_is_probed_then_rechecked_before_close(popups):
    vm, conn = popups
    del conn.lua_states[51]
    assert asyncio.run(game_lifecycle.dismiss_popup(conn)) == f"Dismissed: {TECH}"
    assert vm.globals().calls == 1
    assert [c.args[0] for c in conn.execute_in_state.await_args_list] == [51, 51]


def test_probe_stops_when_popup_disappears(popups):
    vm, conn = popups
    del conn.lua_states[51]
    vm.globals().before = 'ids[51]="Other"; visible.TechCivicCompletedPopup=false'
    assert "Dismissed:" not in asyncio.run(game_lifecycle.dismiss_popup(conn))
    conn.execute_in_state.assert_awaited_once()
    assert vm.globals().calls == 0


def test_missing_state_probe_has_small_budget(popups):
    vm, conn = popups
    del conn.lua_states[51]
    vm.execute('ids[51]="Other"')
    assert "Dismissed:" not in asyncio.run(game_lifecycle.dismiss_popup(conn))
    assert conn.execute_in_state.await_count <= 4
    assert vm.globals().calls == 0


@pytest.mark.parametrize("changed", [False, True])
def test_recovery_targets_one_notice_on_the_original_turn(popups, monkeypatch, changed):
    vm, conn = popups
    vm.execute("""
        turn=74
        Game.GetCurrentGameTurn=function() return turn end
        function Close() calls=calls+1 end
    """)
    if changed:
        vm.globals().before = "turn=75"

    async def delayed_frame(*_):
        vm.execute("if calls==1 then visible.TechCivicCompletedPopup=false end")

    monkeypatch.setattr(asyncio, "sleep", delayed_frame)
    result = asyncio.run(game_lifecycle.dismiss_popup(conn, expected_notice=(74, TECH)))
    assert ("Dismissed:" in result) != changed
    assert vm.globals().calls == (0 if changed else 1)
    assert vm.eval("visible.InvitePopup")


def test_recovery_never_closes_a_different_notice(popups):
    vm, conn = popups
    vm.execute("Game.GetCurrentGameTurn=function() return 74 end")
    result = asyncio.run(
        game_lifecycle.dismiss_popup(conn, expected_notice=(74, "BoostUnlockedPopup"))
    )
    assert "NOTICE_CHANGED" in result
    assert vm.globals().calls == 0
