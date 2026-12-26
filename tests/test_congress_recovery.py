"""A delayed congress callback cannot spend favor on another vote or game."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from lupa import lua51

from civ_mcp import lua as lq
from civ_mcp.game_state import GameState
from civ_mcp.narrate import narrate_world_congress

VOTES = [
    {"hash": -15, "option": 2, "target": 7, "votes": 3},
    {"hash": 18, "option": 1, "target": 1, "votes": 2},
]


@pytest.fixture
def congress():
    vm = lua51.LuaRuntime()
    lines = []
    vm.globals().print = lines.append
    vm.execute("""
        turn, player, mapseed, session=200,1,-3,false
        plans, accepted={},0
        GameConfiguration={GetValue=function() return 99 end}
        MapConfiguration={GetValue=function() return mapseed end}
        Players={[1]={GetFavor=function() return 31 end}}
        resolutions={{Type=-15,TargetType="PlayerType",PossibleTargets={2,4,7}},
            {Type=18,TargetType="ResourceType",PossibleTargets={"Tea","Wine"}}}
        wc={IsInSession=function()return session end, GetResolutions=function()return resolutions end,
            GetVotesandFavorCost=function(_,pid)assert(pid==1);return {MaxVotes=3,[1]=10,[2]=30} end}
        Game={GetWorldCongress=function()return wc end,GetCurrentGameTurn=function()return turn end,
            GetLocalPlayer=function()return player end}
        PlayerOperations={PARAM_RESOLUTION_TYPE="kind", PARAM_WORLD_CONGRESS_VOTES="votes",
            PARAM_RESOLUTION_OPTION="option", PARAM_RESOLUTION_SELECTION="target",
            WORLD_CONGRESS_RESOLUTION_VOTE=10, WORLD_CONGRESS_SUBMIT_TURN=20}
        Events={WorldCongressStage1={
            Add=function(fn) callback=fn end,
            Remove=function(fn) if fn==callback then removed=true end end,
        }}
        UI={RequestPlayerOperation=function(pid,op,params)
            assert(pid==1)
            if op==10 then
                table.insert(plans,params)
                if interrupt and #plans==1 then error("receipt lost") end
            elseif op==20 then accepted=accepted+1
            else error("unexpected command") end
        end}
    """)

    def register(votes=VOTES, *, defaults=False):
        lines.clear()
        vm.execute(lq.build_register_wc_voter(votes, allow_free_defaults=defaults))
        assert lines.pop() == lq.SENTINEL
        return lines[0]

    return vm, register


def test_current_player_target_and_one_shot_budget(congress):
    vm, register = congress
    assert register() == "OK:WC_VOTER_REGISTERED"
    vm.execute("session=true; callback(2)")
    assert vm.eval("#plans==0 and accepted==0 and not removed")
    vm.execute("callback(player);callback(player)")
    assert vm.eval("plans[1].target==2 and plans[1].option==2 and plans[1].votes==3")
    assert vm.eval("plans[2].target==1 and plans[2].votes==1")
    assert vm.eval("removed and #plans==2 and accepted==1")
    assert "ALREADY_ATTEMPTED" in register()


@pytest.mark.parametrize("change", ["turn=201", "mapseed=4", "player=0"])
def test_stale_plans_never_send_votes(congress, change):
    vm, register = congress
    register()
    vm.execute("session=true;" + change + ";callback(1)")
    assert vm.eval("#plans==0 and accepted==0")


@pytest.mark.parametrize(
    "bad",
    [
        [VOTES[0]],
        [VOTES[0], {**VOTES[1], "target": 2}],
        [{**VOTES[0], "target": 0}, VOTES[1]],
    ],
)
def test_incomplete_ballot_is_reviewed_before_any_vote(congress, bad):
    vm, register = congress
    register(bad)
    vm.execute("session=true;callback(1)")
    assert vm.eval(
        '#plans==0 and accepted==0 and __civmcp_wc_plan.status=="NEEDS_REVIEW"'
    )
    assert "WC_SUBMITTED" in register()
    assert vm.eval("#plans==2 and accepted==1")


def test_defaults_only_take_one_free_vote_if_explicit(congress):
    vm, register = congress
    register([], defaults=True)
    vm.execute("session=true;callback(1)")
    assert vm.eval(
        "#plans==2 and plans[1].votes==1 and plans[2].votes==1 and accepted==1"
    )


def test_interrupted_vote_never_replays_or_submits(congress):
    vm, register = congress
    register()
    vm.execute("session=true;interrupt=true;callback(1);callback(1)")
    assert vm.eval(
        '#plans==1 and accepted==0 and __civmcp_wc_plan.status=="SUBMISSION_UNCONFIRMED"'
    )
    assert "ALREADY_ATTEMPTED" in register()
    assert vm.eval("#plans==1 and accepted==0")


def test_unsupported_stage_waits_for_review(congress):
    vm, register = congress
    vm.execute("session=true")
    assert "WC_STAGE_UNCONFIRMED" in register()
    assert vm.eval("#plans==0 and accepted==0")


@pytest.mark.parametrize(
    "bad",
    [
        [],
        None,
        {},
        [{}],
        [VOTES[0], VOTES[0]],
        [{**VOTES[1], "votes": 0}],
        [{**VOTES[1], "option": 3}],
    ],
)
def test_no_invalid_authorization(bad):
    conn = AsyncMock()
    try:
        result = asyncio.run(GameState(conn).queue_wc_votes(bad))
    except ValueError:
        pass
    else:
        assert result.startswith("Error:")
    conn.execute_write.assert_not_called()


def test_uninitialized_congress_is_not_imminent():
    status = lq.parse_world_congress_response(["WC_STATUS|false|-1|0|0|0"])
    assert "FIRES THIS TURN" not in narrate_world_congress(status)
    active = lq.parse_world_congress_response(
        ["WC_STATUS|true|0|0|0|0", "WC_PLAN|NEEDS_REVIEW"]
    )
    assert "WC_NEEDS_REVIEW" in narrate_world_congress(active)
