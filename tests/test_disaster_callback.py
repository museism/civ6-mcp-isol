"""Exercise the Gathering Storm disaster report in a standalone Lua 5.1 VM."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp.binding import BindingError
from civ_mcp.connection import LuaError
from civ_mcp.lua._helpers import SENTINEL
from civ_mcp.natural_wonder import WonderResult, handle_natural_disaster

lua51 = pytest.importorskip("lupa.lua51")


@pytest.fixture
def disaster(monkeypatch):
    monkeypatch.setenv("CIV_MCP_LANGUAGE", "zh-Hans")
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        id, title, queue = "NaturalDisasterPopup", "灾难性火山喷发", {}
        turn, visible, clicks, unlocks, other = 67, true, 0, 0, 0
        Game = {GetCurrentGameTurn=function() return turn end}
        ContextPtr = {
            GetID=function() return id end,
            IsHidden=function() return not visible end,
            LookUpControl=function(_, path)
                if path==overlay then return {IsHidden=function() return false end} end
            end
        }
        Controls = {
            DisasterName={GetText=function() return title end},
            Close={IsHidden=function() return false end, IsDisabled=function() return false end},
        }
        -- Model the native close button during event playback: show the
        -- next queued report first, unlocking only after the last one.
        function OnClose()
            clicks=clicks+1
            if fail then error("failed") end
            if stuck then return end
            if advance then turn=turn+1 end
            if #queue>0 then title=table.remove(queue,1); return end
            visible=false
            unlocks=unlocks+1
        end
        function forbidden() other=other+1; error("unexpected action") end
        Close, OnLocalPlayerTurnEnd = forbidden, forbidden
        UI={HasSentTurnComplete=function() return true end, RequestAction=forbidden}
    """)
    conn = AsyncMock()
    conn.lua_states = {18: "InvitePopup", 22: "NaturalDisasterPopup", 37: "InGame"}

    def execute(index, script, **kwargs):
        assert index == 22
        lines.clear()
        vm.execute(script)
        assert lines.pop() == SENTINEL
        return lines.copy()

    conn.execute_in_state.side_effect = execute
    yield vm, conn
    assert vm.globals().other == 0
    conn.execute_write.assert_not_called()


def test_disaster_in_flight_releases_once_after_last_distinct_report(disaster):
    vm, conn = disaster
    vm.execute('queue={"洪水", "沙尘暴"}')
    result = asyncio.run(handle_natural_disaster(conn, 67))
    assert result == WonderResult(
        ("灾难性火山喷发", "洪水", "沙尘暴"), True, "NATURAL_DISASTER"
    )
    assert "已关闭自然灾害报告" in result.message
    assert vm.eval("clicks==3 and unlocks==1 and not visible")


def test_advance_on_close_is_confirmed_only_if_popup_is_hidden(disaster, monkeypatch):
    vm, conn = disaster
    monkeypatch.delenv("CIV_MCP_LANGUAGE")
    vm.execute("advance=true")
    result = asyncio.run(handle_natural_disaster(conn, 67))
    assert result and result.verified and "NaturalDisasterPopup" in result.message
    assert vm.eval("clicks==1 and unlocks==1 and turn==68")


@pytest.mark.parametrize(
    "condition",
    [
        'id="InvitePopup"',
        'overlay="/InGame/NaturalWonderPopup"',
        'overlay="/InGame/WorldPopups/NaturalWonderPopup"',
        'overlay="/InGame/Diplomacy/DiplomacyDealView"',
        'overlay="/InGame/Screens/qd_dealpopup"',
        'overlay="/InGame/FakePopups/InGamePopup"',
        'overlay="/InGame/WorldCongressPopup"',
        'overlay="/InGame/WorldCrisisPopup"',
        "turn=68",
        "turn=-1",
        "Controls.DisasterName=nil",
        "Controls.Close=nil",
        "Controls.Close.IsDisabled=function() return true end",
        "Controls.Close.IsHidden=function() return true end",
        "Controls.Close.IsDisabled=function() return nil end",
        "title=' '",
        "OnClose=nil",
        "Controls.DisasterName.GetText=function() turn=68; return title end",
    ],
)
def test_must_reconfirm_exact_enabled_disaster_and_turn(disaster, condition):
    vm, conn = disaster
    vm.execute(condition)
    result = asyncio.run(handle_natural_disaster(conn, 67, visible_hint=True))
    assert result and not result.verified
    assert "WAITING_FOR_USER|NATURAL_DISASTER" in result.message
    assert vm.eval("clicks==0 and unlocks==0")


@pytest.mark.parametrize(
    "condition",
    [
        "fail=true",
        "stuck=true",
        "queue={title}",
        'queue={"洪水"}; advance=true',
    ],
)
def test_failed_unchanged_or_new_turn_report_is_not_clicked_again(disaster, condition):
    vm, conn = disaster
    vm.execute(condition)
    result = asyncio.run(handle_natural_disaster(conn))
    assert result and not result.verified
    assert result.message.startswith("WAITING_FOR_USER|NATURAL_DISASTER")
    assert vm.eval("clicks==1 and unlocks==0 and visible")


def test_revalidate_report_between_verification_and_next_click(disaster):
    vm, conn = disaster
    vm.execute('queue={"洪水"}')
    execute = conn.execute_in_state.side_effect

    def replaced(*args, **kwargs):
        if conn.execute_in_state.await_count == 3:
            vm.execute('title="沙尘暴"')
        return execute(*args, **kwargs)

    conn.execute_in_state.side_effect = replaced
    result = asyncio.run(handle_natural_disaster(conn, 67))
    assert result and not result.verified
    assert vm.eval("clicks==1 and unlocks==0 and visible")


@pytest.mark.parametrize(
    "states", [{}, {1: "NaturalDisasterPopup", 2: "NaturalDisasterPopup"}]
)
def test_missing_or_ambiguous_vm_requires_visibility_hint(disaster, states):
    _, conn = disaster
    conn.lua_states = states
    assert asyncio.run(handle_natural_disaster(conn)) is None
    result = asyncio.run(handle_natural_disaster(conn, visible_hint=True))
    assert result and not result.verified
    conn.execute_in_state.assert_not_awaited()


@pytest.mark.parametrize(
    "error", [LuaError("not available"), TimeoutError(), EOFError()]
)
def test_failed_probe_alone_does_not_invent_a_report(disaster, error, monkeypatch):
    _, conn = disaster
    monkeypatch.delenv("CIV_MCP_LANGUAGE")
    conn.execute_in_state.side_effect = error
    assert asyncio.run(handle_natural_disaster(conn)) is None
    result = asyncio.run(handle_natural_disaster(conn, visible_hint=True))
    assert result and not result.verified
    assert "WAITING_FOR_USER|NATURAL_DISASTER" in result.message
    assert "NaturalDisasterPopup" in result.message


def test_failed_verification_after_callback_is_not_silently_ignored(disaster):
    vm, conn = disaster
    execute = conn.execute_in_state.side_effect

    def timeout(*args, **kwargs):
        reply = execute(*args, **kwargs)
        conn.execute_in_state.side_effect = TimeoutError()
        return reply

    conn.execute_in_state.side_effect = timeout
    result = asyncio.run(handle_natural_disaster(conn))
    assert result and not result.verified
    assert "WAITING_FOR_USER|NATURAL_DISASTER" in result.message
    assert vm.globals().clicks == 1


def test_invisible_or_stale_vm_does_not_claim_a_disaster(disaster):
    vm, conn = disaster
    vm.execute("visible=false")
    assert asyncio.run(handle_natural_disaster(conn)) is None
    vm.execute('visible=true; id="InvitePopup"')
    assert asyncio.run(handle_natural_disaster(conn)) is None
    conn.execute_in_state.side_effect = None
    conn.execute_in_state.return_value = []
    assert asyncio.run(handle_natural_disaster(conn)) is None
    assert vm.globals().clicks == 0


def test_invalid_turn_cannot_authorize_manual_dismissal(disaster):
    vm, conn = disaster
    vm.execute("turn=-1")
    assert asyncio.run(handle_natural_disaster(conn)) is None
    assert vm.globals().clicks == 0


def test_binding_failure_propagates_during_optional_probe(disaster):
    _, conn = disaster
    conn.execute_in_state.side_effect = BindingError("game changed")
    with pytest.raises(BindingError):
        asyncio.run(handle_natural_disaster(conn))
