"""The post-combat roster must not roll a confirmed attack back to the UI frame."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp import lua as lq
from civ_mcp.binding import BindingError
from civ_mcp.connection import LuaError
from civ_mcp.game_state import GameState
from civ_mcp.narrate import narrate_units

lua51 = pytest.importorskip("lupa.lua51")

_KNIGHT = "2490384|16|骑士|UNIT_KNIGHT|119,52|4/4|49/100|50|0|0|UNIT_SLINGER@118,53(100hp)|1|1|UNIT_TANK|140|FORT||118,51,1|false"
_UI = [_KNIGHT, "UI_ROSTER|203|0"]
_CORE = ["CORE_UNIT|2490384|118|53|44|0|0", "CORE_ROSTER|203|0|1"]


def test_post_combat_ui_cannot_restore_attack_or_old_position():
    vm = lua51.LuaRuntime()
    vm.execute("""
        Game={GetCurrentGameTurn=function()return 203 end,GetLocalPlayer=function()return 0 end}
        local knight={GetID=function()return 2490384 end,GetX=function()return 118 end,
            GetY=function()return 53 end,GetMaxDamage=function()return 100 end,
            GetDamage=function()return 56 end,GetMovesRemaining=function()return 0 end,
            GetAttacksRemaining=function()return 0 end}
        Players={[0]={GetUnits=function()return {Members=function()return ipairs({knight}) end} end}}
    """)

    def core(script):
        lines = []
        vm.globals().print = lines.append
        vm.execute(script)
        assert lines.pop() == lq.SENTINEL and lines == _CORE
        return lines

    conn = AsyncMock()
    conn.execute_write.return_value = [
        _KNIGHT,
        _KNIGHT.replace("2490384", "1111"),
        _UI[-1],
    ]
    conn.execute_read.side_effect = core
    units = asyncio.run(GameState(conn).get_units())
    assert len(units) == 1 and units[0].unit_id == 2490384
    for zh in [False, True]:
        text = narrate_units(units, zh=zh)
        assert "(118,53)" in text and "44/100" in text and "moves 0/4" in text
        assert "CAN ATTACK" not in text and "UNIT_SLINGER" not in text
        assert "CAN UPGRADE" not in text and "PROMOTION" not in text
        assert "119,52" not in text and "118,51" not in text
        assert ("模拟层" if zh else "GameCore") in text
    assert conn.execute_write.await_count == conn.execute_read.await_count == 1
    assert "RequestOperation" not in conn.execute_write.await_args.args[0]
    assert "RequestOperation" not in conn.execute_read.await_args.args[0]


@pytest.mark.parametrize("attacks,can_attack", [(0, False), (1, True), (-1, True)])
def test_unchanged_source_respects_native_attack_budget(attacks, can_attack):
    conn = AsyncMock()
    conn.execute_write.return_value = _UI
    conn.execute_read.return_value = [
        f"CORE_UNIT|2490384|119|52|49|4|{attacks}",
        _CORE[1],
    ]
    result = asyncio.run(GameState(conn).get_units())[0]
    assert bool(result.targets) is can_attack
    assert not result.from_simulation and result.needs_promotion
    assert result.nearby_goody_huts == [(118, 51, 1)]


@pytest.mark.parametrize(
    "rows",
    [
        ["CORE_ROSTER|204|0|0"],
        ["CORE_ROSTER|203|1|0"],
        _CORE[:1],
        [_CORE[1]],
        _CORE + _CORE[:1],
        ["ERR:unavailable", *_CORE],
        ["CORE_UNIT|bad", _CORE[1]],
        [*_CORE, _CORE[1]],
    ],
)
def test_incompatible_frames_do_not_publish_orders(rows):
    conn = AsyncMock()
    conn.execute_write.return_value = _UI
    conn.execute_read.return_value = rows
    with pytest.raises(LuaError, match="UNIT_FRAME_UNCONFIRMED|TURN_CHANGED"):
        asyncio.run(GameState(conn).get_units())


def test_missing_unit_with_reused_slot_never_inherits_coordinates():
    conn = AsyncMock()
    conn.execute_write.return_value = _UI
    conn.execute_read.return_value = [_CORE[0].replace("2490384", "16"), _CORE[1]]
    assert not asyncio.run(GameState(conn).get_units())


def test_roster_does_not_swallow_binding_failure():
    conn = AsyncMock()
    conn.execute_write.return_value = _UI
    conn.execute_read.side_effect = BindingError("bound elsewhere")
    with pytest.raises(BindingError):
        asyncio.run(GameState(conn).get_units())


@pytest.mark.parametrize(
    "goal,expected",
    [
        ("74,43", "ROUTE_QUEUED → (74,43)"),
        ("NONE", "队列已核实为空"),
        ("", "QUEUE_UNKNOWN"),
        ("?", "QUEUE_UNKNOWN"),
    ],
)
def test_turn_227_queue_does_not_depend_on_the_old_ui_position(goal, expected):
    conn = AsyncMock()
    stale = "4980748|12|弩手|UNIT_CROSSBOWMAN|76,42|3/3|100/100|30|40|0|UNIT_KNIGHT@74,43(79hp)|0|0||0||||false|11,12"
    conn.execute_write.return_value = [stale, "UI_ROSTER|227|0"]
    conn.execute_read.return_value = [
        "CORE_UNIT|4980748|75|42|100|2|1",
        f"CORE_QUEUE|4980748|{goal}",
        "CORE_ROSTER|227|0|1",
    ]
    units = asyncio.run(GameState(conn).get_units())
    msg = narrate_units(units, zh=True)
    assert "(75,42)" in msg and "moves 2/3" in msg and expected in msg
    assert "11,12" not in msg and "74,43(79hp)" not in msg
    assert "CAN ATTACK" not in msg
    assert not any(
        "RequestOperation" in c.args[0] for c in conn.execute_write.await_args_list
    )


@pytest.mark.parametrize(
    "update,expected",
    [
        ("", "ROUTE_QUEUED"),
        ("goal=nil", "队列已核实为空"),
        ("x=76", "QUEUE_UNKNOWN"),
        ("uid=12", "QUEUE_UNKNOWN"),
        ("UnitManager.GetQueuedDestination=nil", "QUEUE_UNKNOWN"),
        ("hp=59", "QUEUE_UNKNOWN"),
    ],
)
def test_ui_queue_requires_a_matching_second_frame(update, expected):
    vm = lua51.LuaRuntime()
    vm.execute("""
        goal,x,uid,hp=9,75,4980748,100
        Game={GetCurrentGameTurn=function()return 227 end,GetLocalPlayer=function()return 0 end}
        local u={GetID=function()return uid end,GetX=function()return x end,
            GetY=function()return 42 end,GetMaxDamage=function()return 100 end,
            GetDamage=function()return 100-hp end,GetMovesRemaining=function()return 2 end}
        Players={[0]={GetUnits=function()return {Members=function()return ipairs({u})end}end}}
        UnitManager={GetQueuedDestination=function()return goal end}
        Map={GetPlotByIndex=function(i)return {GetX=function()return 74 end,GetY=function()return 43 end}end}
    """)
    vm.execute(update)
    stale = "4980748|12|弩手|UNIT_CROSSBOWMAN|76,42|3/3|100/100|30|40|0||0|0||0||||false|NONE"

    def ui(script):
        if "UI_ROSTER" in script:
            return [stale, "UI_ROSTER|227|0"]
        rows = []
        vm.globals().print = rows.append
        vm.execute(script)
        assert rows.pop() == lq.SENTINEL
        return rows

    conn = AsyncMock()
    conn.execute_write.side_effect = ui
    conn.execute_read.return_value = [
        "CORE_UNIT|4980748|75|42|100|2|1",
        "CORE_ROSTER|227|0|1",
    ]
    units = asyncio.run(GameState(conn).get_units())
    msg = narrate_units(units, zh=True)
    assert expected in msg
    assert conn.execute_write.await_count == 2
    assert not any(
        "RequestOperation" in c.args[0] for c in conn.execute_write.await_args_list
    )


@pytest.mark.parametrize(
    "ui,core,confirm,ready,goal,expected",
    [
        (3.5, 3, 3.5, "true", None, "[READY]"),
        (2.75, 3, 2.75, "true", None, "[READY]"),
        (0.5, 0, 0.5, "true", None, "[READY]"),
        (3.5, 3, 3.5, "false", None, "[not ready]"),
        (3.5, 3, 3.5, "true", 11, "ROUTE_QUEUED"),
        (3.5, 3, 3.25, "true", None, "QUEUE_UNKNOWN"),
        (3.5, 1, 3.5, "true", None, "QUEUE_UNKNOWN"),
        (4, 3, 4, "true", None, "QUEUE_UNKNOWN"),
        (4, 3, 3, "true", None, "[READY]"),
    ],
)
def test_t238_road_moves_keep_native_ready_state(
    ui, core, confirm, ready, goal, expected
):
    vm = lua51.LuaRuntime()
    vm.globals().remaining = confirm
    vm.globals().goal = goal
    vm.execute("""
        Game={GetCurrentGameTurn=function()return 238 end,GetLocalPlayer=function()return 0 end}
        local u={GetID=function()return 6553603 end,GetX=function()return 102 end,
            GetY=function()return 44 end,GetMaxDamage=function()return 100 end,
            IsReadyToMove=function()return ready end,
            GetDamage=function()return 0 end,GetMovesRemaining=function()return remaining end}
        Players={[0]={GetUnits=function()return {Members=function()return ipairs({u})end}end}}
        UnitManager={GetQueuedDestination=function()return goal end}
        Map={GetPlotByIndex=function()return {GetX=function()return 104 end,GetY=function()return 44 end}end}
    """)
    vm.execute("ready=" + ready)

    def execute(script):
        if "UI_ROSTER" in script:
            return [
                f"6553603|3|使徒|UNIT_APOSTLE|102,44|{ui}/4|100/100|0|0|7||0|0||0||RELIGION_ZOROASTRIANISM||{ready}|NONE",
                "UI_ROSTER|238|0",
            ]
        rows = []
        vm.globals().print = rows.append
        vm.execute(script)
        assert rows.pop() == lq.SENTINEL
        return rows

    conn = AsyncMock()
    conn.execute_write.side_effect = execute
    conn.execute_read.return_value = [
        f"CORE_UNIT|6553603|102|44|100|{core}|1",
        "CORE_ROSTER|238|0|1",
    ]
    units = asyncio.run(GameState(conn).get_units())
    msg = narrate_units(units, zh=True)
    assert expected in msg, msg
    if expected == "[READY]":
        assert "队列已核实为空" in msg and "同步" not in msg
        assert f"moves {confirm}/4" in msg
    else:
        assert "[READY]" not in msg


@pytest.mark.parametrize(
    "state,expected",
    [
        ("", "ROUTE_QUEUED → (59,32)"),
        ("UnitManager.GetQueuedDestination=nil", "orders unverified"),
        ("goal=nil; ready=false", "not ready"),
        ("goal=nil; moves=0", "no moves"),
    ],
)
def test_queued_builder_at_center_is_not_recommended_for_other_work(state, expected):
    from civ_mcp.narrate import narrate_builder_tasks

    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        goal,ready,moves=100,true,2
        Game={GetLocalPlayer=function()return 0 end}
        GameInfo={Units={[1]={UnitType="UNIT_BUILDER"}}, Improvements={[3]={ImprovementType="IMPROVEMENT_MINE"}}}
        Locale={Lookup=function(v)return v end}
        local function worker(id,x)
            return {GetID=function()return id end,GetType=function()return 1 end,GetX=function()return x end,
                GetY=function()return 33 end,GetBuildCharges=function()return 2 end,
                GetMovesRemaining=function()return x==57 and moves or 0.75 end,
                IsReadyToMove=function()if x==57 then return ready end return true end}
        end
        local center=worker(7012380,57)
        local idle=worker(131075,55)
        local city={GetX=function()return 57 end,GetY=function()return 33 end,GetName=function()return "波尔西帕" end}
        Players={[0]={GetUnits=function()return {Members=function()return ipairs({center,idle})end}end,
            GetCities=function()return {Members=function()return ipairs({city})end}end}}
        local tile={GetOwner=function()return 0 end,IsWater=function()return false end,
           IsMountain=function()return false end,GetDistrictType=function()return -1 end,
           GetImprovementType=function()return 3 end,GetResourceType=function()return -1 end,IsImprovementPillaged=function()return true end}
        Map={GetPlotByIndex=function()return {GetX=function()return 59 end,GetY=function()return 32 end}end,
            GetPlot=function(x,y) if x==58 and y==33 then return tile end end,
            GetPlotDistance=function(x,y,px,py)return math.abs(px-x)end}
        UnitManager={GetQueuedDestination=function(u) if u==center then return goal end end}
    """)
    vm.execute(state)
    script = lq.build_builder_tasks_query()
    assert "RequestOperation" not in script and "FinishMoves" not in script
    vm.execute(script)
    assert lines.pop() == lq.SENTINEL
    tasks, builders = lq.parse_builder_tasks(lines)
    assert len(tasks) == 1 and not builders[0].idle
    text = narrate_builder_tasks(tasks, builders)
    assert expected in text and "0.75 moves" in text
    assert tasks[0].nearest_builder_id == (
        -1 if state.startswith("UnitManager") else 131075
    )
    assert "nearest builder id:7012380" not in text


@pytest.mark.parametrize(
    "update,expected",
    [
        ("", "moves_left:2.5|"),
        ("uiMoves=2", "moves_left:2|"),
        ("uiMoves=2.75", "moves_left:2.75|"),
        ("uiMoves=3.75", "moves_left:pending"),
        ("wrongTile=true", "moves_left:pending"),
        ("hurt=true", "moves_left:pending"),
        ("stale=true", "moves_left:pending"),
        ("newTurn=true", "TURN_CHANGED"),
        ("route=19", "QUEUE_CHANGED"),
        ("changing=true", "moves_left:pending"),
        ("route=nil; ready=true", "check get_units for remaining orders"),
        ("arrived=true; route=nil; ready=true", "ARRIVED"),
    ],
)
def test_t244_movement_uses_the_same_fractional_queue_as_units(
    monkeypatch, update, expected
):
    from civ_mcp.readback import check_move

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    vm = lua51.LuaRuntime()
    vm.execute("""
        uiMoves,route,ready,queries=2.5,11,false,0
        Game={GetLocalPlayer=function()return 0 end,
            GetCurrentGameTurn=function()return ui and newTurn and 245 or 244 end}
        local unit={GetID=function()return ui and stale and 34 or 7405602 end,
            GetX=function()return arrived and 39 or ui and wrongTile and 56 or 55 end,
            GetY=function()return arrived and 27 or 35 end,
            GetMaxDamage=function()return 100 end,
            GetDamage=function()return ui and hurt and 1 or 0 end,
            GetMovesRemaining=function()
                if not ui then return 2 end
                queries=queries+1
                return uiMoves+(changing and queries%2==1 and 0.25 or 0)
            end,
            IsReadyToMove=function()return ready end}
        local roster={FindID=function(_,id)assert(id==34);return unit end,
            Members=function()return ipairs({unit})end}
        Players={[0]={GetUnits=function()return roster end}}
        UnitManager={GetQueuedDestination=function()return route end}
        Map={GetPlotByIndex=function(i)return {GetX=function()return i==11 and 39 or 40 end,GetY=function()return 27 end}end}
    """)
    vm.execute(update)

    def run(script, ui):
        assert "RequestOperation" not in script and "FinishMoves" not in script
        rows = []
        vm.globals().ui = ui
        vm.globals().print = rows.append
        vm.execute(script)
        assert rows.pop() == lq.SENTINEL
        return rows

    conn = AsyncMock()
    conn.execute_read.side_effect = lambda script: run(script, False)
    conn.execute_write.side_effect = lambda script: run(script, True)
    order = "MOVING_TO|39,27|frame:244,0|from:57,35|unit:7405602"
    report, pos = asyncio.run(check_move(conn, order, 7405602, 39, 27))
    assert expected in report, report
    assert conn.execute_write.await_count <= 3
    if not update:
        assert pos and pos.moves == 2.5
        assert (
            "now_at:55,35" in report and "PARTIAL_MOVE|ROUTE_QUEUED → (39,27)" in report
        )
        assert "check get_units for remaining orders" not in report
        assert vm.eval("queries==2")
    if expected == "moves_left:pending":
        assert "moves exhausted" not in report and "ROUTE_QUEUED" not in report


@pytest.mark.parametrize(
    "ui,core,marker",
    [
        ("NONE", None, "QUEUE_EMPTY 队列已核实为空 T244 InGame"),
        ("NONE", "NONE", "QUEUE_EMPTY 队列已核实为空 T244 InGame+GameCore"),
        ("43,24", None, "ROUTE_QUEUED → (43,24)"),
        (
            "43,24",
            "NONE",
            "QUEUE_UNKNOWN 队列未确认，勿覆盖 T244 InGame=43,24 GameCore=NONE",
        ),
        (
            "NONE",
            "43,24",
            "QUEUE_UNKNOWN 队列未确认，勿覆盖 T244 InGame=NONE GameCore=43,24",
        ),
        ("", None, "QUEUE_UNKNOWN"),
    ],
)
def test_t244_unmodified_ready_unit_shows_actual_queue_source(ui, core, marker):
    conn = AsyncMock()
    row = (
        "7274505|9|使徒|UNIT_APOSTLE|54,32|5/5|100/100|0|0|4||0|0||0||RELIGION_ZOROASTRIANISM||true|"
        + ui
        + "||EMBARKED"
    )
    conn.execute_write.return_value = [row, "UI_ROSTER|244|0"]
    lines = ["CORE_UNIT|7274505|54|32|100|5|1", "CORE_ROSTER|244|0|1"]
    if core is not None:
        lines.insert(1, "CORE_QUEUE|7274505|" + core)
    conn.execute_read.return_value = lines
    units = asyncio.run(GameState(conn).get_units())
    view = narrate_units(units, zh=True)
    assert marker in view, view
    assert "已登船" in view
    if "QUEUE_UNKNOWN" in view:
        assert "QUEUE_EMPTY" not in view
    if core and core != ui or ui == "43,24":
        assert "[READY]" not in view
    assert conn.execute_write.await_count == conn.execute_read.await_count == 1
