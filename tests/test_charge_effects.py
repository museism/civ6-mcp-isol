"""Last-charge actions need a positive observation even when the actor is gone."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp.game_state import GameState
from civ_mcp.lua.charges import read_charge, watch_charge

SCENE = """
turn,me,uid,charges=182,0,3145732,1
ux,uy=60,51
pressure,followers,actions=200,3,0
Game={GetLocalPlayer=function()return me end,GetCurrentGameTurn=function()return turn end}
local function hook()
    local h={}
    function h.Add(fn) h.fn=fn end
    function h.Remove(fn) if h.fn==fn then h.fn=nil end end
    return h
end
Events={UnitOperationStarted=hook(),UnitGreatPersonActivated=hook(),UnitCommandStarted=hook(),LocalPlayerTurnEnd=hook()}
GameInfo={Units={[0]={UnitType="UNIT_MISSIONARY"}},UnitOperations={UNITOPERATION_SPREAD_RELIGION={Hash=99}}}
UnitOperationTypes={PARAM_X=1,PARAM_Y=2}
unit={
    GetID=function()return uid end,GetType=function()return 0 end,
    GetX=function()return ux end,GetY=function()return uy end,
    GetReligionType=function()return 4 end,GetMovesRemaining=function()return 2 end,
    GetSpreadCharges=function()return charges end,
}
Players={[0]={GetUnits=function()return {Members=function() return ipairs({unit}) end} end}}
UnitManager={
    GetUnit=function(owner,id) assert(owner==0 and id==4);return unit end,
    CanStartOperation=function()return true end,
    RequestOperation=function(u,op,params)
        assert(u==unit and op==99 and params[1]==60 and params[2]==51)
        actions=actions+1
        return apply()
    end,
}
cityOwner={
    GetOwner=function()return 0 end,GetID=function()return 327684 end,
    GetReligion=function()return {GetReligionsInCity=function()return {{Religion=4,Followers=followers,Pressure=pressure}} end} end,
}
CityManager={GetCityAt=function(x,y) if x==60 and y==51 then return cityOwner end end}
"""


@pytest.mark.parametrize(
    "effect,expected",
    [
        ("unit=nil;pressure=320", "pressure=200->320"),
        ("unit=nil;followers=4", "followers=3->4"),
        ("charges=0", "charges=1->0"),
        ("unit=nil;Events.UnitOperationStarted.fn(0,3145732,99)", "UNIT_CONSUMED"),
        (
            "unit=nil;Events.UnitOperationStarted.fn(0,3145732,100)",
            "CHARGE_UNCONFIRMED",
        ),
        ("unit=nil;Events.UnitOperationStarted.fn(1,3145732,99)", "CHARGE_UNCONFIRMED"),
        ("unit=nil;Events.UnitOperationStarted.fn(0,4,99)", "CHARGE_UNCONFIRMED"),
        ("unit=nil", "CHARGE_UNCONFIRMED"),
        ("uid=3211268;pressure=320", "CHARGE_UNCONFIRMED"),
        ("turn=183;pressure=320", "CHARGE_UNCONFIRMED"),
        ("return false", "CANNOT_SPREAD"),
    ],
)
def test_t182_last_spread(monkeypatch, effect, expected):
    vm = lua51.LuaRuntime()
    vm.execute(SCENE + "function apply() " + effect + " end")
    lines = []
    vm.globals().print = lines.append

    def run(code):
        lines.clear()
        vm.execute(code)
        assert lines[-1] == "---END---"
        return lines[:-1]

    conn = AsyncMock()
    conn.execute_write.side_effect = run
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = asyncio.run(GameState(conn).spread_religion(3145732))
    assert expected in result
    assert vm.eval(
        "actions==1 and __civmcp_charge==nil and Events.UnitOperationStarted.fn==nil and Events.LocalPlayerTurnEnd.fn==nil"
    )


@pytest.mark.parametrize("kind", ["BUILDER", "GREAT_PERSON"])
def test_consumable_command_effect(kind):
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute(
        SCENE
        + """
        producing="PROJECT_EXAMPLE"
        GameInfo.Projects={PROJECT_EXAMPLE={Index=9}}
        progress,cmdHash,currentHash=20,87,13
        bq={GetProjectProgress=function()return progress end,GetCurrentProductionTypeHash=function()return 13 end}
        cityOwner.GetBuildQueue=function() return bq end
        Players[0].GetCities=function()return {Members=function() return ipairs({cityOwner}) end} end
    """
    )
    vm.execute(watch_charge(kind))
    vm.execute("unit=nil")
    if kind == "BUILDER":
        vm.execute("progress=50")
    else:
        vm.execute("Events.UnitGreatPersonActivated.fn(0,3145732,9,20)")
    vm.execute(read_charge(3145732, kind, 1, 182, final=False))
    assert lines[0].startswith("EFFECT|")
    assert vm.eval(
        "not __civmcp_charge and not Events.UnitCommandStarted.fn and not Events.UnitGreatPersonActivated.fn"
    )
