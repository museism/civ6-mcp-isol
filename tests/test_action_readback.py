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
