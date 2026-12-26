"""Native path and move checks for the T199 missionary."""

import pytest
from lupa import lua51

from civ_mcp import lua as lq


@pytest.fixture()
def world():
    vm = lua51.LuaRuntime()
    out = []
    vm.globals().print = out.append
    vm.execute("""
        actions=0
        Game={GetLocalPlayer=function()return 0 end}
        unit={
            GetType=function()return 1 end,
            GetID=function()return 4456463 end,
            GetX=function()return 91 end,GetY=function()return 37 end,
            GetMovesRemaining=function()return 4 end,
        }
        Players={[0]={GetUnits=function()return {FindID=function()return unit end} end}}
        PlayersVisibility={[0]={IsRevealed=function()return true end}}
        GameInfo={Units={[1]={UnitType="UNIT_MISSIONARY",FormationClass="FORMATION_CLASS_CIVILIAN"}}}
        UnitOperationTypes={MOVE_TO=1,PARAM_X=2,PARAM_Y=3}
        path={plots={1,2,3},turns={1,1,2}}
        UnitManager={
            GetUnit=function()return unit end,
            CanStartOperation=function()return true end,
            GetMoveToPathEx=function()return path end,
            RequestOperation=function(_,_,p)
                assert(p[2]==104 and p[3]==40)
                actions=actions+1
            end
        }
        Map={
            GetUnitsAt=function()return nil end,
            GetPlot=function(x,y) return {
                GetIndex=function()return x==91 and 1 or 3 end,
                IsMountain=function()return false end,IsWater=function()return false end,
                GetOwner=function()return 6 end} end,
        }
    """)

    def run(code):
        out.clear()
        vm.execute(code)
        assert out.pop() == lq.SENTINEL
        return out.copy()

    return vm, run


@pytest.mark.parametrize(
    "path,expected",
    [
        ("path.plots={}", "NO_PATH"),
        ("path.plots={1,2}", "NO_PATH"),
        ("path.turns={1,2,2}", "NO_STEP_THIS_TURN"),
        ("", "MOVING_TO"),
    ],
)
def test_missionary_native_path_only(world, path, expected):
    vm, run = world
    vm.execute(path)
    assert expected in run(lq.build_move_unit(4456463, 104, 40))[0]
    assert vm.globals().actions == int(expected == "MOVING_TO")
    readback = " ".join(run(lq.build_unit_position_query(4456463, 104, 40)))
    assert "UNIT_MISSIONARY" in readback and "Open Borders" not in readback
    assert "propose_trade" not in readback
