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


@pytest.mark.parametrize(
    "script,turns,tiles,current,native",
    [
        ("", 1, 2, 1, True),
        ("path.plots={2,3};path.turns={1,2}", 1, 2, 1, True),
        ("path.turns={1,1,1}", 0, 2, 2, True),
        ("path.turns={1,2,3}", 2, 2, 0, True),
        ("path.plots={1,2}", -1, 0, 0, False),
        ("path.plots={}", -1, 0, 0, False),
        ("path=nil", -3, 0, 0, False),
        ("unit.GetMovesRemaining=function()return 0 end", -2, 0, 0, False),
        ("path.turns={1,2}", 1, 2, 1, False),
        ("path.turns={1,2,1}", 1, 2, 1, False),
        (
            "UnitManager.GetMoveToPathEx=nil; UnitManager.GetMoveToPath=function()return {1,2,3} end",
            1,
            2,
            1,
            False,
        ),
    ],
)
def test_preview_is_read_only_and_excludes_start(
    world, script, turns, tiles, current, native
):
    vm, run = world
    vm.execute("""
        Map.GetPlotByIndex=function(i)
            return {GetX=function()return i==2 and 92 or 104 end,
                    GetY=function()return i==2 and 37 or 40 end}
        end
        UnitManager.GetReachableMovement=function()return {1,2} end
    """)
    vm.execute(script)
    summary = lq.parse_pathing_estimate(
        run(lq.build_pathing_estimate_query(4456463, 104, 40))
    )
    assert (
        summary.turns,
        summary.total_tiles,
        summary.reachable_this_turn,
        summary.native,
    ) == (turns, tiles, current, native)
    assert summary.waypoints == (["(92,37)", "(104,40)"] if tiles else [])
    assert vm.globals().actions == 0


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["PATH|0|1|1"],
        ["PATH|0|1|2", "WAYPOINTS|(2,3)"],
        ["PATH|0|1|0", "WAYPOINTS|(2,3)"],
        ["PATH|1|1|0", "WAYPOINTS|bad"],
        ["PATH|0|0|0", "PATH|0|0|0"],
        ["ERR:INVALID_TARGET|Outside the map."],
    ],
)
def test_bad_readbacks_never_report_arrival(lines):
    with pytest.raises(ValueError):
        lq.parse_pathing_estimate(lines)


def test_queued_order_is_never_overwritten(world):
    vm, run = world
    vm.execute("""
        UnitManager.GetQueuedDestination=function()return 3 end
        Map.GetPlotByIndex=function()return {GetX=function()return 104 end, GetY=function()return 40 end} end
    """)
    assert run(lq.build_move_unit(4456463, 104, 40))[0].startswith("OK:ROUTE_QUEUED")
    assert vm.globals().actions == 0


@pytest.mark.parametrize(
    "queued,outcome",
    [
        ("9", "ROUTE_QUEUED"),
        ("nil", "NO_DISPLACEMENT"),
        ("10", "NO_DISPLACEMENT"),
    ],
)
def test_coast_move_only_reports_the_matching_native_destination(
    queued, outcome, monkeypatch
):
    import asyncio
    from unittest.mock import AsyncMock

    from civ_mcp.readback import check_move

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    vm = lua51.LuaRuntime()
    vm.execute("""
        Game={GetLocalPlayer=function()return 0 end,GetCurrentGameTurn=function()return 205 end}
        unit={GetID=function()return 1572873 end,GetX=function()return 33 end,GetY=function()return 34 end,
            GetMovesRemaining=function()return 1 end}
        Players={[0]={GetUnits=function()return {FindID=function()return unit end} end}}
        UnitManager={GetUnit=function()return unit end,GetQueuedDestination=function()return route end}
        Map={GetPlotByIndex=function(i)return {GetX=function()return i==9 and 34 or 39 end,GetY=function()return 27 end} end,
             GetPlot=function()return {GetIndex=function()return 9 end} end}
        PlayersVisibility={[0]={IsRevealed=function()return false end}}
    """)
    vm.execute("route=" + queued)

    def read(script):
        lines = []
        assert "RequestOperation" not in script
        vm.globals().print = lines.append
        vm.execute(script)
        assert lines.pop() == lq.SENTINEL
        return lines

    conn = AsyncMock()
    conn.execute_read.side_effect = conn.execute_write.side_effect = read
    receipt = "MOVING_TO|34,27|frame:205,0|from:33,34|unit:1572873"
    result, point = asyncio.run(check_move(conn, receipt, 1572873, 34, 27))
    assert point is None and "now_at:33,34|moves_left:1" in result and outcome in result
    assert "ARRIVED" not in result
    conn.execute_write.assert_awaited_once()
    vm.execute("Game.GetCurrentGameTurn=function()return 206 end")
    result, _ = asyncio.run(check_move(conn, receipt, 1572873, 34, 27))
    assert "MOVE_FRAME_CHANGED" in result and "ROUTE_QUEUED" not in result
    conn.execute_write.assert_awaited_once()


@pytest.mark.parametrize(
    "x,turns,marker",
    [
        (39, -1, "NO_PATH"),
        (31, 0, "Reachable this turn"),
        (27, -3, "PATH_UNCONFIRMED"),
        (20, 2, "NO_STEP_THIS_TURN"),
    ],
)
def test_preview_always_identifies_the_exact_unit_and_target(
    monkeypatch, x, turns, marker
):
    import asyncio
    from unittest.mock import AsyncMock

    from civ_mcp.tools import map as maps

    fake = AsyncMock()
    fake.get_pathing_estimate.return_value = lq.PathingEstimate(
        turns, 3, 3 if turns == 0 else 0, native=True
    )

    async def passthrough(ctx, name, params, fn):
        return await fn()

    monkeypatch.setattr(maps, "_get_game", lambda _: fake)
    monkeypatch.setattr(maps, "_logged", passthrough)
    result = asyncio.run(maps.get_pathing_estimate(None, 1572873, x, 32))
    assert f"unit_id=1572873 target=({x},32)" in result and marker in result
    assert ("NO_PATH" in result) == (turns == -1)
    fake.get_pathing_estimate.assert_awaited_once_with(1572873, x, 32)
    fake.move_unit.assert_not_awaited()


@pytest.mark.parametrize(
    "status,reason",
    [
        ("", None),
        ("allowed=false", "MOVE_NOT_AVAILABLE"),
        ("visible=true;forcesWar=true", "WAR_CONFIRMATION_REQUIRED"),
        ("visible=true;occupied=true", "STACKING_CONFLICT"),
        ("visible=true;enemy=true", "ATTACK_REQUIRED"),
        ("visible=true", None),
    ],
)
def test_preview_and_move_use_the_same_destination_parameters(world, status, reason):
    vm, run = world
    vm.execute("""
        UnitOperationTypes.PARAM_MODIFIERS=4
        UnitOperationMoveModifiers={NONE=0,ATTACK=1,MOVE_IGNORE_UNEXPLORED_DESTINATION=2}
        allowed=true; visible=false; tested=0
        unit.GetComponentID=function()return {} end
        CombatManager={IsAttackChangeWarState=function(_,x,y)
            assert(visible and x==104 and y==40)
            return forcesWar and {1} or {}
        end}
        PlayersVisibility[0].IsVisible=function()return visible end
        Map.GetUnitsAt=function()
            assert(visible,"queried hidden units")
            if not occupied and not enemy then return nil end
            local once=true
            return {Units=function()return function()
                if once then once=false;return {
                    GetType=function()return enemy and 2 or 1 end,
                    GetOwner=function()return enemy and 63 or 0 end} end
            end end}
        end
        Map.GetPlotByIndex=function(i)return {GetX=function()return i==2 and 92 or 104 end,
                    GetY=function()return i==2 and 37 or 40 end}end
        GameInfo.Units[2]={UnitType="UNIT_WARRIOR",Combat=20}
        UnitManager.CanStartOperation=function(u,op,_,p)
            assert(u==unit and op==1 and p[2]==104 and p[3]==40 and p[4]==2)
            tested=tested+1
            return allowed
        end
        UnitManager.RequestOperation=function(u,op,p)
            assert(u==unit and op==1 and p[2]==104 and p[3]==40 and p[4]==2)
            actions=actions+1
        end
    """)
    vm.execute(status)
    estimate = lq.parse_pathing_estimate(
        run(lq.build_pathing_estimate_query(4456463, 104, 40))
    )
    assert vm.globals().actions == 0
    result = run(lq.build_move_unit(4456463, 104, 40))
    if reason:
        assert estimate.turns == -4 and estimate.blocked_by == reason
        assert result[0].startswith("ERR:" + reason + "|") and vm.globals().actions == 0
    else:
        assert estimate.turns == 1 and estimate.reachable_this_turn == 1
        assert result[0].startswith("OK:MOVING_TO|104,40|")
        assert vm.globals().tested == 2 and vm.globals().actions == 1


def test_missionary_late_departure_observed_without_replaying_or_redirecting(
    monkeypatch,
):
    import asyncio
    from unittest.mock import AsyncMock

    from civ_mcp.readback import check_move

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    conn = AsyncMock()
    conn.execute_write.return_value = ["MOVE_QUEUE|NONE"]
    origin = ["POS|105|39|4"]
    conn.execute_read.side_effect = [origin] * 6 + [["POS|106|41|0"]]
    result, position = asyncio.run(
        check_move(
            conn,
            "MOVING_TO|112,49|frame:212,0|from:105,39|unit:4456463",
            4456463,
            112,
            49,
        )
    )
    assert "PARTIAL_MOVE" in result and (position.x, position.y) == (106, 41)
    assert "ARRIVED" not in result
    conn.execute_write.assert_awaited_once()
    assert all(
        "RequestOperation" not in call.args[0]
        for call in conn.execute_write.await_args_list
        + conn.execute_read.await_args_list
    )


@pytest.mark.parametrize(
    "goal,expected",
    [
        ("8", "ERR:ROUTE_QUEUED|Preserved route to 43,24"),
        ("error('unavailable')", "ERR:QUEUE_UNKNOWN"),
        ("99", "ERR:QUEUE_UNKNOWN"),
    ],
)
def test_new_move_does_not_overwrite_a_live_route(world, goal, expected):
    vm, run = world
    vm.execute("UnitManager.GetQueuedDestination=function()return " + goal + " end")
    vm.execute("""
       Map.GetPlotByIndex=function(i)
          if i==8 then return {GetX=function()return 43 end,GetY=function()return 24 end}end
       end
    """)
    assert run(lq.build_move_unit(4456463, 104, 40))[0].startswith(expected)
    assert vm.globals().actions == 0
