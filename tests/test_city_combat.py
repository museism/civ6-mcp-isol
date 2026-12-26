"""City and district command targeting and cross-context combat receipts."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp import lua as lq
from civ_mcp.game_state import GameState
from civ_mcp.lua.city_combat import STRIKE_TARGETS


@pytest.fixture()
def siege(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    vm = lua51.LuaRuntime()
    vm.execute("""
        turn,me,orders,uid,owner,damage,visible=210,0,0,2818048,7,0,true
        local function constant(n)return function()return n end end
        Game={GetCurrentGameTurn=function()return turn end,GetLocalPlayer=function()return me end}
        Locale={Lookup=function(s)return s end}
        CityCommandTypes={RANGE_ATTACK=8}
        UnitOperationTypes={PARAM_X=10,PARAM_Y=11}
        CityCommandResults={PLOTS=1,MODIFIERS=2,MODIFIER_IS_TARGET=4}
        GameInfo={Units={[1]={UnitType="UNIT_KNIGHT",Combat=50}},Districts={DISTRICT_CITY_CENTER={Index=0}}}
        knight={GetType=constant(1),GetX=constant(77),GetY=constant(40),GetMaxDamage=constant(100),
            GetOwner=function()return owner end,GetID=function()return uid end,GetDamage=function()return damage end}
        camp={GetType=constant(1),IsPillaged=function()return pillaged end,GetID=constant(53)}
        city={GetName=constant("巴比伦"),GetID=constant(65536),
            GetDistricts=function()return {Members=function()return ipairs({camp}) end} end}
        plot={GetIndex=constant(88),GetX=constant(77),GetY=constant(40)}
        Players={[0]={GetDiplomacy=function()return {IsAtWarWith=function(_,id)return id==7 end}end},
            [7]={GetUnits=function()return {Members=function()return ipairs({knight}) end} end}}
        PlayersVisibility={[0]={IsVisible=function(_,idx)return idx==88 and visible end}}
        Map={GetPlot=constant(plot),GetPlotByIndex=function(i)if i==88 then return plot end end,
            GetUnitsAt=function(x,y)
                assert(visible and x==77 and y==40)
                local once=true
                return {Units=function()return function()if once then once=false; return knight end end end}
            end}
        modifier=4
        CityManager={
            GetCity=function(p,i)assert(p==0 and i==0);return city end,
            GetCommandTargets=function()return {[1]={88},[2]={modifier},[3]={88}} end,
            CanStartCommand=function(source,kind,params)
                assert(kind==8)
                if not params then return not spent end
                return params[10]==77 and params[11]==40 and not blocked
            end,
            RequestCommand=function(source,kind,params)
                assert(kind==8 and params[10]==77 and params[11]==40 and orders==0)
                orders=orders+1
                shot=source:GetID()
            end}
    """)

    def run(script):
        out = []
        vm.globals().print = out.append
        vm.execute(script)
        assert out.pop() == lq.SENTINEL
        return out

    return vm, run


@pytest.mark.parametrize("district,source", [(False, 65536), (True, 53)])
@pytest.mark.parametrize(
    "state", ["", "modifier=6", "visible=false", "blocked=true", "spent=true"]
)
def test_native_command_targets_match_the_order(siege, district, source, state):
    vm, run = siege
    vm.execute(state)
    summary = run(
        STRIKE_TARGETS
        + f"""
        print(table.concat(listStrikes(city,0,{str(district).lower()}),";"))
        print("{lq.SENTINEL}")
    """
    )
    assert vm.globals().orders == 0
    assert ("id=2818048" in summary[0]) == (not state)
    rows = run(lq.build_city_attack(65536, 77, 40, district=district))
    if not state:
        kind = "DISTRICT" if district else "CITY"
        assert f"|shooter:210,0,{kind},{source}|defender:7,2818048" in rows[0]
        assert vm.globals().orders == 1 and vm.globals().shot == source
    else:
        assert vm.globals().orders == 0 and rows[0].startswith("ERR:")


@pytest.mark.parametrize("district", [False, True])
@pytest.mark.parametrize(
    "change,confirmed",
    [
        ("damage=32", True),
        ("Map.GetUnitsAt=nil;damage=32", True),
        ("uid=0;damage=32", False),
        ("owner=2;damage=32", False),
        ("visible=false;damage=32", False),
        ("turn=211;damage=32", False),
        ("damage=0", False),
    ],
)
def test_post_strike_ui_lag_never_resends(siege, district, change, confirmed):
    vm, run = siege
    conn = AsyncMock()
    conn.execute_write.side_effect = run

    def read(query):
        vm.execute(change)
        assert "RequestCommand" not in query
        return run(query)

    conn.execute_read.side_effect = read
    game = GameState(conn)
    game.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    report = asyncio.run(game.city_attack(65536, 77, 40, district=district))
    assert vm.globals().orders == 1
    assert ("damage dealt:32|defender_hp:68/100" in report) == confirmed, report
    assert ("COMBAT_UNCONFIRMED" in report) != confirmed
    assert "killed" not in report.lower()


@pytest.mark.parametrize("district", [False, True])
@pytest.mark.parametrize(
    "signal,expected",
    [
        ("loss.fn(7,2818048,100,89);gone.fn(7,2818048)", "DEFENDER_DEFEATED"),
        (
            "death.fn({playerID=7,componentID=2818048,componentType=3})",
            "DEFENDER_DEFEATED",
        ),
        ("loss.fn(7,2818048,94,89)", "defender_hp:6/100"),
        ("gone.fn(7,2818048)", "TARGET_CLEARED"),
        ("loss.fn(4,2818048,100,89);gone.fn(7,2818048)", "TARGET_CLEARED"),
        ("loss.fn(7,0,100,89);gone.fn(7,2818048)", "TARGET_CLEARED"),
        ("loss.fn(7,2818048,100,10);gone.fn(7,2818048)", "TARGET_CLEARED"),
        ("turn=213;loss.fn(7,2818048,100,89);gone.fn(7,2818048)", "COMBAT_UNCONFIRMED"),
        ("visible=false", "COMBAT_UNCONFIRMED"),
        ("turnEnd.fn()", "TARGET_CLEARED"),
        ("", "TARGET_CLEARED"),
    ],
)
def test_last_hp_defender_disappears(siege, district, signal, expected):
    vm, run = siege
    vm.execute("""
        local function event()
            local ev={}
            ev.Add=function(f)ev.fn=f end
            ev.Remove=function(f)assert(f==ev.fn);ev.fn=nil end
            return ev
        end
        loss,gone,death,turnEnd,anim=event(),event(),event(),event(),event()
        ComponentType={UNIT=3}
        Events={UnitDamageChanged=loss,UnitRemovedFromMap=gone,UnitKilledInCombat=death,
            LocalPlayerTurnEnd=turnEnd,CombatVisBegin=anim}
        damage=89
    """)
    conn = AsyncMock()

    def in_game(script):
        rows = run(script)
        if "CityManager.RequestCommand" in script:
            vm.execute(signal)
            vm.execute("""
                Map.GetUnitsAt=function()end
                Players[7].GetUnits=function()return {Members=function()return ipairs({})end}end
            """)
        return rows

    conn.execute_write.side_effect = in_game
    conn.execute_read.side_effect = run
    game = GameState(conn)
    game.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    result = asyncio.run(game.city_attack(65536, 77, 40, district=district))
    assert expected in result, result
    assert ("DEFENDER_DEFEATED" in result) == (expected == "DEFENDER_DEFEATED")
    if expected in {"TARGET_CLEARED", "COMBAT_UNCONFIRMED"}:
        assert "damage dealt" not in result
    assert vm.globals().orders == 1
    assert vm.eval(
        "not loss.fn and not death.fn and not gone.fn and not turnEnd.fn and not anim.fn and not __civmcp_attack"
    )
