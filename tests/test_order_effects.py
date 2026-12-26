"""Check actions across a frame boundary. Only the probe may repeat."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp.game_state import GameState

WORLD = r"""
Game={GetLocalPlayer=function() return 0 end}
GameInfo={}
Locale={Lookup=function(v) return v end}
local function fields() return setmetatable({}, {__index=function(_,name) return name end}) end
CityCommandTypes,PlayerOperations,UnitOperationTypes=fields(),fields(),fields()
YieldTypes={GOLD=2,FAITH=5}
local function lookup(data)
    local all={}
    for _,v in pairs(data) do all[#all+1]=v end
    return setmetatable(data,{__call=function()
        local i=0
        return function() i=i+1;return all[i] end
    end})
end
GameInfo.Yields=lookup({
    YIELD_FOOD={Index=0},YIELD_PRODUCTION={Index=1},YIELD_GOLD={Index=2},
    YIELD_SCIENCE={Index=3},YIELD_CULTURE={Index=4},YIELD_FAITH={Index=5},
})
favored,ignored,commands={}, {}, {}
local citizen={
    IsFavoredYield=function(_,i) return favored[i]==true end,
    IsDisfavoredYield=function(_,i) return ignored[i]==true end,
}
local trader={
    GetID=function()return 131075 end,
    GetX=function()return 5 end,GetY=function()return 6 end,
    GetMovesRemaining=function()return 2 end
}
local city={
    GetID=function()return 65539 end, GetOwner=function() return 0 end,
    GetName=function() return "甲" end,
    GetCitizens=function()return citizen end,
    GetTrade=function()return {GetOutgoingRoutes=function()
        if applied then return {{TraderUnitID=wrong and 3 or 131075,DestinationCityPlayer=0,DestinationCityID=65539}} end
        return {}
    end} end
}
local function send(op,params)
    commands[#commands+1]={op=op,params=params}
    if refuse==#commands then return false end
end
CityManager={
    GetCity=function()return city end,GetCityAt=function()return city end,
    RequestCommand=function(_,kind,t)
        assert(kind=="SET_FOCUS" and t.PARAM_DATA0 and t.PARAM_FLAGS)
        if send(kind,t)==false then return false end
        if ignoreFocus then return end
        local prefs=t.PARAM_FLAGS==0 and favored or ignored
        prefs[t.PARAM_YIELD_TYPE]=t.PARAM_DATA0==1
    end
}
UI={RequestPlayerOperation=function(p,kind,t)
    assert(p==0)
    return send(kind,t)
end}
UnitManager={
    GetUnit=function(p,idx) assert(p==0 and idx==3);return trader end,
    CanStartOperation=function() return true end,
    RequestOperation=function(_,kind,t) return send(kind,t) end
}
GameInfo.Governors={THE_TEST={Name="例",Hash=5,Index=3}}
GameInfo.Governments={GOV_T={Name="共和",Index=1}}
GameInfo.CommemorationTypes={[2]={CommemorationType="MONUMENTALITY"}}
GameInfo.GreatPersonIndividuals={[3]={Name="某甲"}}
GameInfo.Beliefs=lookup({
    PANTHEON={Name="万神殿",Index=4,Hash=44,BeliefClassType="BELIEF_CLASS_PANTHEON"},
    FOLLOWER={Name="甲",Index=5,Hash=55,BeliefClassType="BELIEF_CLASS_FOLLOWER",BeliefType="FOLLOWER",Description="A"},
    FOUNDER={Name="乙",Index=6,Hash=66,BeliefClassType="BELIEF_CLASS_FOUNDER",BeliefType="FOUNDER",Description="B"}
})
GameInfo.Religions=lookup({REL={Name="例",ReligionType="REL",Index=1,Hash=9}})
function Game.GetGreatPeople()return {
    CanRecruitPerson=function()return true end,CanPatronizePerson=function()return true end,
    GetPatronizeCost=function()return 12 end,
    GetTimeline=function()return {} end,
    GetPastTimeline=function()return {{Individual=3,Claimant=applied and 0 or 1}} end
} end
function Game.GetEras()return {
    GetPlayerNumAllowedCommemorations=function() return 1 end,
    GetPlayerCommemorateChoices=function()return {2} end,
    GetPlayerActiveCommemorations=function()return applied and {2} or {} end
} end
function Game.GetReligion() return {
    HasBeenFounded=function()return false end,
    IsInSomeReligion=function(_,i) return taken==i end,
    IsInSomePantheon=function()return false end,
    IsTooManyForReligion=function()return false end,
    GetReligions=function()return {{Founder=0,Religion=1,Beliefs=partial and {5} or {5,6}}} end
} end
Players={[0]={
    IsAlive=function()return true end,
    GetReligion=function() return {
        GetReligionTypeCreated=function()return applied and 1 or -1 end,
        GetNumBeliefsEarned=function() return 2 end,CanCreatePantheon=function() return true end,
        GetFaithBalance=function() return 120 end,GetPantheon=function()return applied and 4 or -1 end
    } end,
    GetCities=function()return {Members=function()
        local seen=false
        return function() if not seen then seen=true; return 1,city end end
    end} end,
    GetCulture=function() return {
        GetCurrentGovernment=function() return applied and 1 or 0 end,
        IsGovernmentUnlocked=function()return true end,SetGovernmentChangeConsidered=function()end,
        RequestChangeGovernment=function()return send("GOV_T") end
    } end,
    GetGovernors=function()return {
        CanAppoint=function()return true end,
        HasGovernor=function()return applied or appointed or false end,
        GetGovernor=function()return {GetAssignedCity=function() return applied and city or nil end} end
    } end
}}
"""


@pytest.fixture()
def scene(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    lua = lua51.LuaRuntime()
    outputs = []
    lua.globals().print = outputs.append
    lua.execute(WORLD)

    async def write(script):
        outputs.clear()
        if "checkEffect()" in script:
            lua.execute("reads=(reads or 0)+1;applied=reads==applyAt")
        lua.execute(script)
        assert outputs[-1] == "---END---"
        return outputs[:-1]

    conn = AsyncMock()
    conn.execute_write.side_effect = write
    return lua, GameState(conn)


@pytest.mark.parametrize("delay", [None, 1, 3])
@pytest.mark.parametrize(
    "call,args,success,count",
    [
        ("choose_dedication", (2,), "DEDICATION_CHOSEN", 1),
        ("change_government", ("GOV_T",), "GOVERNMENT_CHANGED", 1),
        ("appoint_governor", ("THE_TEST",), "APPOINTED", 1),
        ("assign_governor", ("THE_TEST", 65539), "ASSIGNED", 1),
        ("choose_pantheon", ("PANTHEON",), "PANTHEON_FOUNDED", 1),
        ("found_religion", ("REL", "FOLLOWER", "FOUNDER"), "RELIGION_FOUNDED", 3),
        ("recruit_great_person", (3,), "RECRUITED", 1),
        ("patronize_great_person", (3, "YIELD_GOLD"), "PATRONIZED", 1),
        ("make_trade_route", (131075, 7, 8), "TRADE_ROUTE_STARTED", 1),
    ],
)
def test_require_proof_after_request(scene, call, args, success, count, delay):
    vm, gs = scene
    vm.globals().applyAt = delay
    result = asyncio.run(getattr(gs, call)(*args))
    assert vm.eval("#commands") == count
    if delay is None:
        assert "UNCONFIRMED" in result and not result.startswith(success)
    else:
        assert result.startswith(success + "|")
        assert vm.globals().reads == delay
    if call == "found_religion":
        assert vm.eval(
            "commands[2].params.PARAM_BELIEF_TYPE==55 and commands[3].params.PARAM_BELIEF_TYPE==66"
        )
        assert vm.eval('commands[1].params.PARAM_INSERT_MODE=="VALUE_EXCLUSIVE"')


def test_wrong_trader_generation_cannot_confirm_a_route(scene):
    vm, gs = scene
    vm.execute("wrong=true;applyAt=1")
    assert "UNCONFIRMED" in asyncio.run(gs.make_trade_route(131075, 7, 8))
    assert vm.eval("#commands") == 1


def test_exclude_taken_and_prevent_partial_religion(scene):
    vm, gs = scene
    vm.execute("taken=6")
    assert "FOUNDER" not in str(asyncio.run(gs.get_religion_founding_status()))
    assert "BELIEF_UNAVAILABLE" in asyncio.run(
        gs.found_religion("REL", "FOLLOWER", "FOUNDER")
    )
    assert "BELIEF_CLASS" in asyncio.run(
        gs.found_religion("REL", "FOUNDER", "FOLLOWER")
    )
    assert vm.eval("#commands") == 0
    vm.execute("taken=nil;applyAt=1;partial=true")
    assert "RELIGION_UNCONFIRMED" in asyncio.run(
        gs.found_religion("REL", "FOLLOWER", "FOUNDER")
    )
    assert vm.eval("#commands") == 3


@pytest.mark.parametrize("refuse", [1, 2, 3])
def test_no_further_operations_after_refusal(scene, refuse):
    vm, gs = scene
    vm.globals().refuse = refuse
    result = asyncio.run(gs.found_religion("REL", "FOLLOWER", "FOUNDER"))
    assert "FOUNDED" not in result and result.startswith("Error:")
    assert vm.eval("#commands") == refuse


def test_invalid_patronage_currency_never_uses_faith(scene):
    vm, gs = scene
    assert "INVALID_YIELD" in asyncio.run(gs.patronize_great_person(3, "YIELD_FOOD"))
    assert vm.eval("#commands") == 0


def test_focus_sets_favored_and_clears_only_conflicting_ignored(scene):
    vm, gs = scene
    vm.execute("favored[2]=true;ignored[0]=true;ignored[4]=true")
    assert "FOCUS_SET" in asyncio.run(gs.set_city_focus(65539, "food"))
    assert vm.eval(
        "favored[0] and not ignored[0] and not favored[2] and ignored[4] and #commands==3"
    )
    assert vm.eval(
        "commands[1].params.PARAM_FLAGS==1 and commands[1].params.PARAM_DATA0==0"
    )
    assert vm.eval(
        "commands[2].params.PARAM_FLAGS==0 and commands[2].params.PARAM_DATA0==1"
    )
    assert "FOCUS_SET" in asyncio.run(gs.set_city_focus(65539, "YIELD_FOOD"))
    assert vm.eval("#commands") == 3
    assert "FOCUS_CLEARED" in asyncio.run(gs.set_city_focus(65539, "DEFAULT"))
    assert vm.eval("not favored[0] and not ignored[4] and #commands==5")


def test_focus_silent_failure_never_replays(scene):
    vm, gs = scene
    vm.execute("ignoreFocus=true")
    assert "FOCUS_UNCONFIRMED" in asyncio.run(gs.set_city_focus(65539, "food"))
    assert vm.eval("#commands") == 1
