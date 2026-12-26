"""Proactive diplomacy across UI frames, with no delayed writes after return."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from civ_mcp import lua as lq
from civ_mcp.game_state import GameState

lua51 = pytest.importorskip("lupa.lua51")


@pytest.fixture
def exchange():
    lua = lua51.LuaRuntime()
    rows = []
    lua.globals().print = rows.append
    lua.execute("""
    Game = {GetLocalPlayer=function() return 0 end}
    local diplo = {
        HasMet=function() return true end,
        IsAtWarWith=function() return war or false end,
        CanMakePeaceWith=function() return true end,
        CanDeclareWarOn=function() return true end,
        IsDiplomaticActionValid=function() return true end,
        HasDelegationAt=function() return delegation end,
        HasEmbassyAt=function() return embassy end,
        GetAllianceType=function() return allianceType end,
    }
    local player = {
        IsAlive=function() return true end,
        GetDiplomacy=function() return diplo end,
        GetDiplomaticAI=function() return {GetDiplomaticStateIndex=function() return state or 1 end} end,
        GetCulture=function() return {HasCivic=function() return true end} end,
    }
    Players = {[0]=player,[2]=player,[3]=player}
    PlayerConfigurations = {[2]={GetCivilizationShortDescription=function() return "法国" end}}
    Locale = {Lookup=function(s) return s end}
    GameInfo = {Alliances={ALLIANCE_MILITARY={Index=3,Hash=100}},
                Civics={CIVIC_DIPLOMATIC_SERVICE={Index=1}}}
    DealItemTypes = {AGREEMENTS=4}
    DealAgreementTypes = {ALLIANCE=55, MAKE_PEACE=66}
    DealProposalAction = {PROPOSED=1, ACCEPTED=2}
    DealDirection = {OUTGOING=1,INCOMING=2}
    DiplomacyManager = {
        HasQueuedSession=function() return queued or false end,
        FindOpenSessionID=function(me,other)
            if other == 2 then return sid or -1 end
            return stray or -1
        end,
        RequestSession=function(me,other,kind) assert(not requested); requested=kind; sid=7 end,
        GetSessionInfo=function(id) return {FromPlayer=0, ToPlayer=2} end,
    }
    local t = {
        SetSubType=function(_,id) subtype=id end, GetSubType=function() return subtype end,
        GetType=function() return 4 end, GetFromPlayerID=function() return 0 end,
        SetValueType=function(_,v) value=v end, GetValueType=function() return value end,
        SetLocked=function(_,b) locked=b end,
    }
    local deal = {
        AddItemOfType=function() added=true; return t end,
        GetItemCount=function() if extra then return 2 end; return added and 1 or 0 end,
        Validate=function()
            if changed then sid=8 end
            if concession then extra=true end
            if wrong then value=3 end
        end,
        IsValid=function() return not invalid end,
        Items=function()
            local i=0
            return function() i=i+1; if i==1 then return t end end
        end,
    }
    DealManager = {
        HasPendingDeal=function(from) return from == pendingFrom end,
        GetWorkingDeal=function(direction) assert(direction==1); return deal end,
        ClearWorkingDeal=function() cleared=true end,
        SendWorkingDeal=function(action) assert(action==1 and not sent); sent=action end,
    }
    """)

    def run(script):
        rows.clear()
        lua.execute(script)
        assert rows[-1:] == [lq.SENTINEL]
        return rows[:-1]

    return lua, run


@pytest.mark.parametrize(
    "action",
    [
        "DECLARE_FORMAL_WAR",
        "DIPLOMATIC_DELEGATION",
        "DECLARE_FRIENDSHIP",
        "RESIDENT_EMBASSY",
        "DENOUNCE",
    ],
)
def test_request_opens_once_and_never_answers_itself(exchange, action):
    lua, run = exchange
    assert run(lq.build_send_diplo_action(2, action)) == ["OK:REQUESTED|7|法国"]
    assert lua.eval("requested") == (
        "DECLARE_FRIEND" if action == "DECLARE_FRIENDSHIP" else action
    )
    assert not lua.eval("cleared or sent")


@pytest.mark.parametrize(
    "existing", ["queued=true", "sid=9", "stray=1", "pendingFrom=0", "pendingFrom=2"]
)
def test_never_overwrite_an_existing_negotiation(exchange, existing):
    lua, run = exchange
    lua.execute(existing)
    for script in (
        lq.build_send_diplo_action(2, "DENOUNCE"),
        lq.build_form_alliance(2, "MILITARY"),
        lq.build_propose_peace(2),
    ):
        assert run(script)[0].startswith(("ERR:ACTIVE_SESSION", "ERR:TRADE_PENDING"))
    assert not lua.eval("requested or sent or cleared")


@pytest.mark.parametrize("change", ["concession", "changed", "wrong", "invalid"])
def test_never_send_altered_deal_after_validation(exchange, change):
    lua, run = exchange
    lua.execute(change + "=true")
    assert run(lq.build_form_alliance(2, "MILITARY"))[0].startswith(
        "ERR:AGREEMENT_UNCONFIRMED"
    )
    assert not lua.eval("sent")


def test_alliance_uses_the_hash_and_checks_the_actual_alliance(exchange):
    lua, run = exchange
    assert run(lq.build_form_alliance(2, "NONEXISTENT"))[0].startswith(
        "ERR:INVALID_ALLIANCE"
    )
    assert not lua.eval("requested or cleared")
    assert run(lq.build_form_alliance(2, "MILITARY")) == ["OK:PROPOSED|7|法国"]
    assert lua.eval(
        "requested=='MAKE_DEAL' and locked and subtype==55 and value==100 and sent==1"
    )
    query = lq.build_diplomatic_outcome(2, "ALLIANCE_MILITARY")
    lua.execute("sid=nil; state=0; allianceType=2")
    assert run(query) == ["OUTCOME|UNKNOWN|-1|IDLE"]
    lua.execute("allianceType=3")
    assert run(query) == ["OUTCOME|YES|-1|IDLE"]


def test_peace_has_real_terms_and_waits_for_war_state(exchange):
    lua, run = exchange
    lua.execute("war=true")
    assert run(lq.build_propose_peace(2)) == ["OK:PROPOSED|7|法国"]
    assert lua.eval("requested=='MAKE_DEAL' and locked and subtype==66 and sent==1")
    query = lq.build_diplomatic_outcome(2, "MAKE_PEACE")
    lua.execute("sid=nil")
    assert run(query) == ["OUTCOME|UNKNOWN|-1|IDLE"]
    lua.execute("war=false")
    assert run(query) == ["OUTCOME|YES|-1|IDLE"]


def test_war_never_closes_a_new_session():
    async def run():
        writes = AsyncMock(
            side_effect=[["OK:REQUESTED|6|Rome"], ["OUTCOME|YES|7|GOODBYE"]]
        )
        game = GameState(SimpleNamespace(execute_write=writes))
        tasks = asyncio.all_tasks()
        result = await game.send_diplomatic_action(1, "DECLARE_FORMAL_WAR")
        assert result.startswith("WAR_DECLARED|") and "SESSION_CHANGED" in result
        assert writes.await_count == 2
        assert asyncio.all_tasks() == tasks

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["ACTIVE", "DEAL", "OTHER", "GOODBYE"])
def test_only_verified_farewell_can_be_closed(phase):
    writes = AsyncMock(
        side_effect=[
            ["OK:REQUESTED|6|Rome"],
            [f"OUTCOME|UNKNOWN|6|{phase}"],
            ["OK:SESSION_CLOSED"],
        ]
    )
    game = GameState(SimpleNamespace(execute_write=writes))
    result = asyncio.run(game.send_diplomatic_action(1, "DECLARE_FRIENDSHIP"))
    assert result.startswith("PENDING|") and "ACCEPTED" not in result
    if phase == "GOODBYE":
        assert writes.await_args == call(
            lq.build_diplomacy_respond(1, "EXIT", expected_session_id=6)
        )
        assert "SESSION_CLOSED" in result
    else:
        assert writes.await_count == 2
        assert "get_pending_" in result


@pytest.mark.parametrize("last", ["YES", "UNKNOWN"])
def test_delayed_peace_only_retries_readback(monkeypatch, last):
    monkeypatch.setattr("civ_mcp.readback.asyncio.sleep", AsyncMock())
    writes = AsyncMock(
        side_effect=[
            ["OK:PROPOSED|6|Rome"],
            *([["OUTCOME|UNKNOWN|-1|IDLE"]] * 3),
            [f"OUTCOME|{last}|-1|IDLE"],
        ]
    )
    game = GameState(SimpleNamespace(execute_write=writes))
    result = asyncio.run(game.propose_peace(1))
    assert result.startswith("CONFIRMED|" if last == "YES" else "PENDING|")
    assert "REJECTED" not in result
    assert writes.await_args_list == [call(lq.build_propose_peace(1))] + 4 * [
        call(lq.build_diplomatic_outcome(1, "MAKE_PEACE"))
    ]


def test_cancelled_diplomacy_never_leaves_a_timer():
    async def run():
        writes = AsyncMock(
            side_effect=[["OK:REQUESTED|6|Rome"], asyncio.CancelledError()]
        )
        game = GameState(SimpleNamespace(execute_write=writes))
        tasks = asyncio.all_tasks()
        with pytest.raises(asyncio.CancelledError):
            await game.send_diplomatic_action(1, "DECLARE_FORMAL_WAR")
        assert writes.await_count == 2 and asyncio.all_tasks() == tasks

    asyncio.run(run())
