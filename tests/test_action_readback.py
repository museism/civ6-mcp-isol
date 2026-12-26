"""Receipts for asynchronous game orders. No game data, saves or socket."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp import lua as lq
from civ_mcp.binding import BindingError
from civ_mcp.connection import LuaError
from civ_mcp.game_state import GameState, _action_result
from civ_mcp.readback import check_attack


@pytest.fixture
def game(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    gs = GameState(AsyncMock())
    gs.dismiss_popup = AsyncMock(return_value="No popups to dismiss.")
    return gs


@pytest.mark.parametrize(
    "reply", [[], ["OK:"], ["UI noise"], ["OK:x", "ERR:y"], ["OK:a", "OK:b"]]
)
def test_no_receipt_is_not_success(reply):
    assert _action_result(reply).startswith("Error: ACTION_UNCONFIRMED")


@pytest.mark.parametrize(
    "method,args",
    [
        ("move_unit", (3, 7, 9)),
        ("attack_unit", (3, 7, 9)),
        ("found_city", (3,)),
        ("city_attack", (2, 7, 9)),
    ],
)
@pytest.mark.parametrize(
    "message",
    [
        "WAITING_FOR_USER|NATURAL_DISASTER",
        "DIPLOMACY_OVERVIEW_CLOSED",
        "Screen left open for review: WorldCongressPopup",
        "Popup closure unconfirmed: HistoricMoments",
        "Trade view active. Check get_pending_trades before replying.",
    ],
)
def test_no_order_after_a_blocking_popup(game, method, args, message):
    game.dismiss_popup.return_value = message
    assert message in asyncio.run(getattr(game, method)(*args))
    game.conn.execute_write.assert_not_called()


@pytest.mark.parametrize(
    "method,args",
    [
        ("move_unit", (3, 7, 9)),
        ("attack_unit", (3, 7, 9)),
        ("found_city", (3,)),
    ],
)
def test_protected_game_change_is_never_swallowed(game, method, args):
    game.dismiss_popup.side_effect = BindingError("game changed")
    with pytest.raises(BindingError):
        asyncio.run(getattr(game, method)(*args))
    game.conn.execute_write.assert_not_called()


def test_delayed_move_reports_observed_position_and_only_sends_once(game):
    game.conn.execute_write.return_value = ["OK:MOVING_TO|6,10|from:6,8|unit:131075"]
    game.conn.execute_read.side_effect = [["POS|6|8|3"], ["POS|6|9|2"], ["POS|6|10|1"]]
    result = asyncio.run(game.move_unit(131075, 6, 10))
    assert (
        "now_at:6,10|moves_left:1" in result
        and "dy:+2" in result
        and "ARRIVED" in result
    )
    assert game.conn.execute_read.await_count == 3
    game.conn.execute_write.assert_awaited_once()


@pytest.mark.parametrize(
    "observed, expected",
    [
        (["POS|6|8|3"], "NO_DISPLACEMENT"),
        (["POS|6|9|1"], "PARTIAL_MOVE (check get_units"),
        (["POS|6|9|0"], "PARTIAL_MOVE (moves exhausted)"),
        (["POS|GONE"], "MOVE_UNCONFIRMED"),
        (["POS|-9999|-9999|0"], "MOVE_UNCONFIRMED"),
        (["POS|6|10|2", "POS|6|9|3"], "MOVE_UNCONFIRMED"),
        (["ERR:STALE_UNIT"], "STALE_UNIT"),
        ([], "MOVE_UNCONFIRMED"),
    ],
)
def test_unfinished_movement_never_becomes_arrival(game, observed, expected):
    game.conn.execute_write.return_value = ["OK:MOVING_TO|6,10|from:6,8|unit:131075"]
    game.conn.execute_read.return_value = observed
    result = asyncio.run(game.move_unit(131075, 6, 10))
    assert expected in result and "ARRIVED" not in result
    game.conn.execute_write.assert_awaited_once()


def test_settler_consumed_only_once(game):
    game.conn.execute_write.return_value = ["OK:FOUNDED|5,7"]
    game.conn.execute_read.side_effect = [
        ["OK:NO_CITY"],
        ["OK:NO_CITY"],
        ["OK:CITY_EXISTS"],
    ]
    assert asyncio.run(game.found_city(65536)) == "FOUNDED|5,7"
    game.conn.execute_write.assert_awaited_once()
    game.dismiss_popup.assert_awaited_once()


@pytest.mark.parametrize(
    "rows", [[], ["OK:NO_CITY"], ["NOT_CITY_EXISTS"], ["OK:CITY_EXISTS", "ERR:X"]]
)
def test_missing_city_never_reissues_founding_order(game, rows):
    game.conn.execute_write.return_value = ["OK:FOUNDED|5,7"]
    game.conn.execute_read.return_value = rows
    assert "FOUND_UNCONFIRMED" in asyncio.run(game.found_city(65536))
    game.conn.execute_write.assert_awaited_once()


def test_combat_uses_matching_owner_and_id_and_ignores_stacked_civilian(game):
    receipt = "RANGE_ATTACK|target:UNIT_ARCHER|pre_hp:80/100|defender:12,8"
    game.conn.execute_write.side_effect = [
        ["UNIT|UNIT_ARCHER|80/100|owner:12|id:8"],
        [
            "UNIT|UNIT_WARRIOR|99/100|owner:1|id:8",
            "UNIT|UNIT_BUILDER|9/100|owner:12|id:7",
            "UNIT|UNIT_ARCHER|54/100|owner:12|id:8",
            "CITY_DEF|wall:50/100|garrison:99/200",
        ],
    ]
    result = asyncio.run(check_attack(game.conn, receipt, 4, 7))
    assert "damage dealt:26" in result and "defender_hp:54/100" in result
    assert "city walls:50/100" in result and game.conn.execute_write.await_count == 2


@pytest.mark.parametrize(
    "rows",
    [
        [],
        ["EMPTY"],
        ["UNSEEN"],
        ["UNIT|UNIT_BUILDER|1/100|owner:1|id:8"],
        ["UNIT|UNIT_ARCHER|80/100|owner:12|id:8"],
        ["UNIT|UNIT_ARCHER|21/100|owner:12|id:9"],
        ["UNIT|UNIT_ARCHER|30/100|owner:12|id:8", "EMPTY"],
        TimeoutError(),
        LuaError("unavailable"),
    ],
)
def test_failed_attack_observation_never_claims_a_kill(game, rows):
    receipt = "OK:CITY_RANGE_ATTACK|example|pre_hp:80/100|defender:12,8"
    game.conn.execute_write.side_effect = [[receipt], *([rows] * 4)]
    report = asyncio.run(game.city_attack(1, 4, 7))
    assert "COMBAT_UNCONFIRMED" in report
    assert all(
        k not in report.lower() for k in ("eliminated", "killed", "damage dealt")
    )
    assert (
        sum(
            "CityManager.RequestCommand" in c.args[0]
            for c in game.conn.execute_write.await_args_list
        )
        == 1
    )


@pytest.mark.parametrize("initial", ["OK", "MAYBE"])
def test_production_changed_after_the_first_frame(game, initial):
    game.conn.execute_write.return_value = [f"{initial}:PRODUCING|UNIT_ARCHER|10 turns"]
    game.conn.execute_read.side_effect = [
        ["NOT_SET|current=nil"],
        ["CONFIRMED|5 turns"],
    ]
    result = asyncio.run(game.set_city_production(1, "UNIT", "UNIT_ARCHER"))
    assert result == "PRODUCING|UNIT_ARCHER|5 turns"
    game.conn.execute_write.assert_awaited_once()


@pytest.mark.parametrize(
    "rows",
    [[], ["UNCONFIRMED|5 turns"], ["NOT_CONFIRMED"], ["CONFIRMED|1", "NOT_SET|X"]],
)
def test_production_requires_one_exact_confirmation(game, rows):
    game.conn.execute_write.return_value = ["OK:PRODUCING|UNIT_ARCHER|10 turns"]
    game.conn.execute_read.return_value = rows
    assert "PRODUCTION_UNCONFIRMED" in asyncio.run(
        game.set_city_production(1, "UNIT", "UNIT_ARCHER")
    )


@pytest.mark.parametrize(
    "verify",
    [
        [
            [],
        ],
        [["MISMATCH:1~=2"], ["MATCH"]],
        [["MISMATCH:1~=2"], ["MISMATCH:3~=2"], ["MISMATCH:3~=2"]],
        [["MISMATCH:nil~=2"]],
        [LuaError("bad state")],
    ],
)
def test_research_only_falls_back_for_a_stable_previous_choice(game, verify):
    game.conn.execute_write.return_value = ["OK:RESEARCHING|TECH_POTTERY"]
    game.conn.execute_read.side_effect = verify
    report = asyncio.run(game.set_research("TECH_POTTERY"))
    if verify[-1] == ["MATCH"]:
        assert report == "RESEARCHING|TECH_POTTERY"
    else:
        assert "RESEARCH_UNCONFIRMED" in report
    assert not any(
        "SetResearchingTech" in a.args[0]
        for a in game.conn.execute_read.await_args_list
    )


def test_envoy_verifies_both_balances_after_dispatch(game):
    game.conn.execute_write.side_effect = [
        ["OK:ENVOY_REQUESTED|city state|before:2,0"],
        ["ENVOYS|2|0"],
        ["ENVOYS|1|2"],
    ]
    report = asyncio.run(game.send_envoy(3))
    assert report == "ENVOY_SENT|city state|remaining:1|received:2"
    assert (
        sum(
            "RequestPlayerOperation" in c.args[0]
            for c in game.conn.execute_write.await_args_list
        )
        == 1
    )


@pytest.mark.parametrize(
    "script",
    [
        lq.build_delete_unit(131075),
        lq.build_move_unit(131075, 5, 7),
        lq.build_skip_unit(131075, 11),
        lq.build_fortify_unit(131075),
        lq.build_promote_unit(131075, "PROMOTION_EXAMPLE"),
        lq.build_unit_position_query(131075),
        lq.build_found_city(131075),
        lq.build_produce_item(131075, "UNIT", "UNIT_WARRIOR"),
        lq.build_verify_production(131075, "UNIT_WARRIOR"),
    ],
)
def test_lua_rejects_reused_unit_and_city_slots_before_dispatch(script):
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        actions=0
        local function action() actions=actions+1 end
        Game={GetLocalPlayer=function() return 0 end, GetCurrentGameTurn=function() return 11 end}
        local function recycled(_,i) assert(i==3);return {GetID=function() return 196611 end} end
        local function roster() return {FindID=recycled} end
        Players={[0]={GetUnits=roster,GetCities=roster,IsTurnActive=function() return true end}}
        UnitManager={GetUnit=recycled,RequestCommand=action,RequestOperation=action,FinishMoves=action}
        CityManager={GetCity=recycled,RequestOperation=action}
    """)
    vm.execute(script)
    assert lines[-1] == lq.SENTINEL and lines[0].startswith(
        ("ERR:STALE_UNIT", "ERR:STALE_CITY")
    )
    assert vm.globals().actions == 0


@pytest.mark.parametrize(
    "lines,expected",
    [
        (["SLOT|0|SLOT_ECONOMIC|POLICY_A|A"], "POLICIES_SET"),
        (["SLOT|0|SLOT_ECONOMIC|POLICY_OTHER|Other"], "POLICIES_UNCONFIRMED"),
        ([], "POLICIES_UNCONFIRMED"),
    ],
)
def test_policy_verification_waits_without_resubmitting(monkeypatch, lines, expected):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    game = GameState(AsyncMock())
    game.conn.execute_write.side_effect = [
        ["OK:POLICIES_SET|submitted"],
        ["SLOT|0|SLOT_ECONOMIC|NONE|Empty"],
        lines,
        lines,
        lines,
    ]
    result = asyncio.run(game.set_policies({0: "POLICY_A"}))
    assert result.startswith(expected)
    assert (
        sum(
            "RequestPolicyChanges(" in c.args[0]
            for c in game.conn.execute_write.await_args_list
        )
        == 1
    )


def test_policy_clear_requires_slot_to_exist(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    game = GameState(AsyncMock())
    game.conn.execute_write.side_effect = [
        ["OK:POLICIES_SET|submitted"],
        ["GOV|STATE|State|1"],
    ]
    assert asyncio.run(game.set_policies({1: "NONE"})).startswith(
        "POLICIES_UNCONFIRMED"
    )


def test_delayed_governor_readback_never_spends_a_second_title(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    game = GameState(AsyncMock())
    game.conn.execute_write.side_effect = [
        ["OK:PROMOTED|sent"],
        ["ERR:PROMOTION_FAILED|pending"],
        ["VERIFIED"],
    ]
    assert asyncio.run(
        game.promote_governor("GOVERNOR_THE_DEFENDER", "PROMOTION_A")
    ).startswith("PROMOTED|")
    assert (
        sum(
            "RequestPlayerOperation" in call.args[0]
            for call in game.conn.execute_write.await_args_list
        )
        == 1
    )


@pytest.mark.parametrize(
    "after,confirmed",
    [
        (["ATTACKS_LEFT|88|1|65537|0", "EMPTY"], True),
        (["ATTACKS_LEFT|88|1|65537|0", "UNSEEN"], True),
        (["ATTACKS_LEFT|88|1|65537|0", "UNIT|UNIT_ARCHER|70/100|owner:7|id:123"], True),
        (["ATTACKS_LEFT|88|1|65537|1", "EMPTY"], False),
        (["ATTACKS_LEFT|89|1|65537|0", "EMPTY"], False),
        (["ATTACKS_LEFT|88|2|65537|0", "EMPTY"], False),
        (["ATTACKS_LEFT|88|1|131073|0", "EMPTY"], False),
        (["ATTACKS_LEFT|88|1|65537|0"] * 2, False),
        (["ATTACKS_LEFT|88|1|65537|0", "COMBAT_CHANGED"], False),
        (["EMPTY"], False),
    ],
)
def test_combat_tracks_the_action_separately_from_unit_damage(game, after, confirmed):
    order = "RANGE_ATTACK|target:UNIT_ARCHER|pre_hp:70/100|attacker:88,1,65537,1|defender:7,123"
    game.conn.execute_write.return_value = after
    report = asyncio.run(check_attack(game.conn, order, 5, 6))
    assert ("ATTACK_USED" if confirmed else "COMBAT_UNCONFIRMED") in report
    assert all(
        s not in report.lower() for s in ("killed", "eliminated", "damage dealt:")
    )
    assert all(
        "RequestOperation" not in c.args[0]
        for c in game.conn.execute_write.await_args_list
    )


def test_followup_is_read_only_and_tracks_same_generation():
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        turn,id=88,65537
        Game={GetCurrentGameTurn=function()return turn end,GetLocalPlayer=function()return 1 end}
        UnitManager={GetUnit=function(owner,slot)
            assert(owner==1 and slot==1)
            return {GetID=function()return id end,GetAttacksRemaining=function()return 0 end}
        end}
        Map={GetPlot=function() return nil end}
    """)
    query = lq.build_attack_followup_query(5, 6, attacker=(88, 1, 65537))
    vm.execute(query)
    assert lines == ["ATTACKS_LEFT|88|1|65537|0", "UNSEEN", lq.SENTINEL]
    lines.clear()
    vm.execute("id=131073")
    vm.execute(query)
    assert lines == ["UNSEEN", lq.SENTINEL]
    lines.clear()
    vm.execute("turn=89")
    vm.execute(query)
    assert lines == ["COMBAT_CHANGED", lq.SENTINEL]


@pytest.mark.parametrize(
    "select", ["full", "enumerate", "unavailable", "stale", "gone"]
)
def test_shared_lookup_handles_full_ids_without_acting_on_reused_slots(select):
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.globals().selectCase = select
    vm.execute("""
        Game={GetLocalPlayer=function() return 0 end}
        local first={GetID=function()return 65539 end}
        local original={GetID=function()return 327683 end,
            GetX=function()return 24 end,GetY=function()return 3 end,
            GetMovesRemaining=function()return 2 end}
        local roster={
            FindID=function(_,id)
                if selectCase=="unavailable" then error("unsupported FindID") end
                if id==3 and selectCase=="stale" then return first end
                if id==327683 and selectCase=="full" then return original end
            end,
            Members=function()
                if selectCase=="gone" then return ipairs({first}) end
                return ipairs({original})
            end
        }
        Players={[0]={GetUnits=function()return roster end}}
    """)
    vm.execute(lq.build_unit_position_query(327683))
    assert lines[-1] == lq.SENTINEL
    if select in {"full", "enumerate", "unavailable"}:
        assert lines[0] == "POS|24|3|2"
    else:
        assert lines[0].startswith(
            "ERR:STALE_UNIT" if select == "stale" else "ERR:UNIT_NOT_FOUND"
        )


def test_t191_knight_late_result_never_repeats_the_attack(game):
    old = [
        "ATTACKS_LEFT|191|0|2490384|1",
        "UNIT|UNIT_WARRIOR|100/100|owner:63|id:6488151",
    ]
    consumed = ["ATTACKS_LEFT|191|0|2490384|0", "EMPTY"]
    order = "MELEE_ATTACK|target:UNIT_WARRIOR at (111,59)|pre_hp:100/100|your pre_hp:100 CS:50|attacker:191,0,2490384,1|defender:63,6488151"
    game.conn.execute_write.side_effect = [old, old, old, old, consumed]
    report = asyncio.run(check_attack(game.conn, order, 111, 59))
    assert "ATTACK_USED" in report and "COMBAT_UNCONFIRMED" not in report
    assert "killed" not in report.lower()
    assert all(
        "RequestOperation" not in call.args[0]
        for call in game.conn.execute_write.await_args_list
    )


@pytest.mark.parametrize(
    "change,expected",
    [
        ("enemy_hp=0;px=118;py=51;left=0", "ATTACK_USED"),
        ("enemy_hp=13", "damage dealt:13"),
        ("myhp=81", "damage taken:8"),
        ("px=118;py=51", "UNIT_ADVANCED"),
        ("player=1;left=0", "COMBAT_UNCONFIRMED"),
        ("turn=202;enemy_hp=1", "COMBAT_UNCONFIRMED"),
        ("visible=false;enemy_hp=1", "COMBAT_UNCONFIRMED"),
        ("uid=16;left=0", "COMBAT_UNCONFIRMED"),
        ("left=1", "COMBAT_UNCONFIRMED"),
    ],
)
def test_t201_ui_precombat_frame_and_independent_core(game, change, expected):
    vm = lua51.LuaRuntime()
    vm.execute("""
        turn,player,uid,left,px,py=201,0,2490384,1,118,52
        enemy_hp,myhp,visible=26,89,true
        Game={GetLocalPlayer=function()return player end,GetCurrentGameTurn=function()return turn end}
        local u={GetID=function()return uid end,GetAttacksRemaining=function()return left end,
            GetX=function()return px end,GetY=function()return py end,GetMovesRemaining=function()return 0 end,
            GetMaxDamage=function()return 100 end,GetDamage=function()return 100-myhp end}
        Players={[0]={GetUnits=function()return {Members=function()return ipairs({u}) end} end}}
        PlayersVisibility={[0]={IsVisible=function()return visible end}}
        Map={GetPlot=function()return {GetIndex=function()return 9 end} end,
            GetUnitsAt=function()
                assert(visible)
                if enemy_hp==0 then return nil end
                local once=true
                return {Units=function()return function()
                    if not once then return end
                    once=false
                    return {GetID=function()return 4063288 end,GetOwner=function()return 63 end,
                        GetMaxDamage=function()return 100 end,GetDamage=function()return 100-enemy_hp end}
                end end}
            end}
    """)
    vm.execute(change)

    def read(script):
        lines = []
        vm.globals().print = lines.append
        vm.execute(script)
        assert lines.pop() == lq.SENTINEL
        return lines

    game.conn.execute_read.side_effect = read
    game.conn.execute_write.return_value = [
        "ATTACKS_LEFT|201|0|2490384|1",
        "UNIT|UNIT_WARRIOR|26/100|owner:63|id:4063288",
    ]
    order = "MELEE_ATTACK|target:UNIT_WARRIOR at (118,51)|pre_hp:26/100|source:118,52,89,1|attacker:201,0,2490384,1|defender:63,4063288"
    report = asyncio.run(check_attack(game.conn, order, 118, 51))
    assert expected in report and "killed" not in report.lower()
    for method in [game.conn.execute_read, game.conn.execute_write]:
        assert all("RequestOperation" not in c.args[0] for c in method.await_args_list)


@pytest.mark.parametrize(
    "pos,stamp,marker",
    [
        ("76|42|100|2|0", "227|0", "SHOOTER_STATIONARY"),
        ("75|42|100|2|1", "227|0", "UNEXPECTED_DISPLACEMENT"),
        ("74|43|89|0|0", "227|0", "UNEXPECTED_DISPLACEMENT"),
        ("75|42|100|2|1", "228|0", "SHOOTER_POSITION_UNCONFIRMED"),
        ("75|42|100|2|1", "227|1", "SHOOTER_POSITION_UNCONFIRMED"),
    ],
)
def test_ranged_attack_checks_position_even_when_hp_changed(game, pos, stamp, marker):
    order = "RANGE_ATTACK|target:UNIT_KNIGHT at (74,43)|pre_hp:79/100|your pre_hp:100|source:76,42,100,3|attacker:227,0,4980748,1|defender:7,3801089"
    game.conn.execute_write.return_value = [
        "UNIT|UNIT_KNIGHT|47/100|owner:7|id:3801089",
        "ATTACKS_LEFT|227|0|4980748|0",
    ]
    game.conn.execute_read.return_value = [
        f"CORE_ATTACKER|227|0|4980748|{pos}",
        f"COMBAT_FRAME|{stamp}",
    ]
    result = asyncio.run(check_attack(game.conn, order, 74, 43))
    assert marker in result and "damage dealt:32" in result
    if marker == "UNEXPECTED_DISPLACEMENT":
        assert result.startswith(marker) and "Do not retry" in result
    else:
        assert "UNEXPECTED_DISPLACEMENT" not in result
    game.conn.execute_read.assert_awaited_once()
    game.conn.execute_write.assert_awaited_once()
    for conn in (game.conn.execute_read, game.conn.execute_write):
        assert "RequestOperation" not in conn.await_args.args[0]


@pytest.mark.parametrize("moves", ["0.5", "1.25", "2.75", "3.5", "3.3333333333333"])
def test_fractional_road_move_does_not_lose_receipt(game, moves):
    game.conn.execute_write.return_value = ["OK:MOVING_TO|6,10|from:6,8|unit:131075"]
    game.conn.execute_read.return_value = [f"POS|6|10|{moves}"]
    result = asyncio.run(game.move_unit(131075, 6, 10))
    assert "ARRIVED" in result and f"moves_left:{float(moves):g}" in result
    game.conn.execute_write.assert_awaited_once()
    game.conn.execute_read.assert_awaited_once()


@pytest.mark.parametrize(
    "row", ["6.5|10|1", "6|10.5|1", "6|10|inf", "6|10|-1", "6|10|NaN", "6|10|1abc"]
)
def test_fractional_moves_do_not_relax_tile_or_receipt_validation(game, row):
    game.conn.execute_write.return_value = ["OK:MOVING_TO|6,10|from:6,8|unit:131075"]
    game.conn.execute_read.return_value = [f"POS|{row}"]
    result = asyncio.run(game.move_unit(131075, 6, 10))
    assert "MOVE_UNCONFIRMED" in result
    game.conn.execute_write.assert_awaited_once()


@pytest.mark.parametrize(
    "before,after,stamp,expected",
    [
        ("3.5", "76|42|100|2|0", "227|0", "SHOOTER_STATIONARY"),
        ("3", "76|42|100|2.25|0", "227|0", "SHOOTER_STATIONARY"),
        ("3.75", "75|42|100|2.5|1", "227|0", "UNEXPECTED_DISPLACEMENT"),
        ("3.75", "75|42|100|2.5|1", "228|0", "SHOOTER_POSITION_UNCONFIRMED"),
        ("3.75", "75.5|42|100|2.5|1", "227|0", "SHOOTER_POSITION_UNCONFIRMED"),
        ("3.75", "75|42|100|2.5|0.5", "227|0", "SHOOTER_POSITION_UNCONFIRMED"),
        ("?", "75|42|100|2.5|0", "227|0", "SHOOTER_POSITION_UNCONFIRMED"),
    ],
)
def test_fractional_attack_keeps_shooter_verification(
    game, before, after, stamp, expected
):
    order = f"RANGE_ATTACK|target:UNIT_KNIGHT|pre_hp:79/100|source:76,42,100,{before}|attacker:227,0,4980748,1|defender:7,3801089"
    game.conn.execute_write.return_value = [
        "UNIT|UNIT_KNIGHT|47/100|owner:7|id:3801089"
    ]
    game.conn.execute_read.return_value = [
        f"CORE_ATTACKER|227|0|4980748|{after}",
        f"COMBAT_FRAME|{stamp}",
    ]
    report = asyncio.run(check_attack(game.conn, order, 74, 43))
    assert expected in report and "damage dealt:32" in report
    assert game.conn.execute_read.await_count <= 1
    game.conn.execute_write.assert_awaited_once()
    if expected == "UNEXPECTED_DISPLACEMENT":
        assert report.startswith(expected) and "moves_left=2.5" in report


def test_spy_fractional_movement_is_preserved():
    from civ_mcp.lua.espionage import parse_spies_response

    units = parse_spies_response(["123|无名|3|1|0|0|0.75|A|0||none|idle"])
    assert len(units) == 1 and units[0].moves == 0.75
