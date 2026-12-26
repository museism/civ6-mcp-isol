"""Offline reproduction of an empty T181 ballot, including interrupted replies."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from congress_stubs import CongressGame

from civ_mcp import end_turn, world_congress
from civ_mcp import lua as lq
from civ_mcp.game_state import GameState
from civ_mcp.narrate import narrate_world_congress
from civ_mcp.turn_recovery import recover_turn

VOTES = [
    {"hash": -15, "option": 2, "target": 0, "votes": 1},
    {"hash": 18, "option": 1, "target": 1, "votes": 1},
]
PROP = {"sender": 1, "target": 7, "type": 8, "votes": -1}


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())


def test_empty_chinese_voting_page_is_read_only():
    g = CongressGame()
    status = g.query()
    assert status.page == "VOTING" and status.selected_votes == 0
    msg = narrate_world_congress(status, zh=True)
    assert all(
        text in msg
        for text in (
            "WC_NEEDS_REVIEW",
            "雇佣兵公司",
            "奢侈品政策",
            "-15:0,0;18:0,0",
            "144",
            "[target=1] 茶叶",
        )
    )
    for _ in range(2):
        assert "WC_NEEDS_REVIEW" in asyncio.run(recover_turn(g.gs))
    g.check("clicks==0 and accepts==0 and notices==0")
    g.check(
        "env.WorldCongressPopup.UpdateVotingWidget==env.WorldCongressPopup.originalWidget"
    )


def test_native_two_free_votes_and_confirmation_once():
    g = CongressGame()
    report = g.queue(VOTES)
    assert report.startswith("WC_VOTING_EXITED") and "cost=0" in report
    assert "WC_SUBMITTED" not in report
    g.check("clicks==2 and previews==1 and accepts==1 and favor==144")
    g.check("sentRows[-15].o==2 and sentRows[-15].v==1 and sentRows[-15].t==0")
    g.check("sentRows[18].o==1 and sentRows[18].v==1 and sentRows[18].t==1")
    assert g.query().page == "WAITING"
    g.gs = GameState(g)
    assert not g.queue(VOTES).startswith("WC_VOTING_EXITED")
    g.check("accepts==1 and clicks==2")


def test_current_player_target_and_one_shot_budget():
    g = CongressGame(
        'agenda[0].TargetType="PlayerType";agenda[0].PossibleTargets={"1","9","7"};favor=24'
    )
    assert g.query().resolutions[0].possible_targets == [
        "1:本国",
        "9:Unmet Player",
        "7:刚果",
    ]
    result = g.queue([{**VOTES[0], "target": 7, "votes": 3}, {**VOTES[1], "votes": 4}])
    assert "cost=24" in result
    g.check(
        "sentRows[-15].t==2 and sentRows[-15].v==3 and sentRows[18].v==2 and favor==0"
    )


def test_legacy_is_neither_proof_nor_permission():
    g = CongressGame('legacy("SUBMITTED")')
    assert g.query().vote_status == "LEGACY_EMPTY"
    assert "WC_SUBMITTED" not in narrate_world_congress(g.query())
    assert "WC_LEGACY_EMPTY" in g.queue(VOTES)
    assert "WC_LEGACY_EMPTY" in g.queue(
        [], allow_free_defaults=True, confirm_empty_legacy=True
    )
    assert "WC_LEGACY_EMPTY" in g.queue(
        [{**VOTES[0], "votes": 2}, VOTES[1]], confirm_empty_legacy=True
    )
    g.check("clicks==0 and accepts==0")
    assert "WC_VOTING_EXITED" in g.queue(VOTES, confirm_empty_legacy=True)
    g.check("accepts==1 and clicks==2 and favor==144")


@pytest.mark.parametrize(
    "change",
    [
        'legacy("SUBMISSION_UNCONFIRMED")',
        'legacy("SUBMITTED");sent=true',
        'legacy("SUBMITTED");env.WorldCongressPopup.manual()',
        'legacy("SUBMITTED");page="CONFIRM"',
        'legacy("REGISTERED")',
        "stage=2",
        "",
    ],
)
def test_cannot_override_uncertain_or_ineligible_legacy(change):
    g = CongressGame()
    g.script(change)
    assert "WC_VOTING_EXITED" not in g.queue(VOTES, confirm_empty_legacy=True)
    g.check("clicks==0 and accepts==0")


def test_live_blank_ballot_must_stay_blank(monkeypatch):
    g = CongressGame('legacy("SUBMITTED")')

    async def change(_):
        g.script("env.WorldCongressPopup.manual()")

    monkeypatch.setattr(asyncio, "sleep", change)
    assert "WC_CHANGED" in g.queue(VOTES, confirm_empty_legacy=True)
    g.check("clicks==0 and accepts==0")


@pytest.mark.parametrize(
    "bad",
    [
        [VOTES[0]],
        [VOTES[0], {**VOTES[1], "hash": 9}],
        [VOTES[0], {**VOTES[1], "target": 2}],
        VOTES + [{"hash": 66, "option": 2, "target": 1}],
    ],
)
def test_incomplete_ballot_is_reviewed_before_any_vote(bad):
    g = CongressGame()
    assert "WC_NEEDS_REVIEW" in g.queue(bad)
    g.check("clicks==0 and accepts==0")
    assert "WC_VOTING_EXITED" in g.queue(VOTES)


def test_defaults_only_take_one_free_vote_if_explicit():
    g = CongressGame()
    assert "WC_NEEDS_REVIEW" in g.queue([VOTES[0]])
    assert "WC_VOTING_EXITED" in g.queue([], allow_free_defaults=True)
    g.check("clicks==2 and sentRows[-15].o==1 and sentRows[18].t==0 and favor==144")


def test_pre_registration_intro_and_pending_end_turn():
    g = CongressGame('stage=0;visible="NONE"')
    assert "WC_REGISTERED" in g.queue(VOTES)
    assert g.query().vote_status == "REGISTERED"
    g.check("accepts==0 and clicks==0")
    g.script('stage=1;visible="WorldCongressIntro"')
    g.gs.begin_turn_request(181)
    assert "WC_INTRO" in asyncio.run(recover_turn(g.gs))
    g.check("notices==0")
    report = asyncio.run(end_turn.execute_end_turn(g.gs))
    assert "WC_VOTING_EXITED" in report
    g.check("notices==1 and previews==1 and clicks==2 and accepts==1")
    assert g.gs._pending_end_turn


def test_legacy_armed_requires_replacement_before_turn():
    g = CongressGame('stage=0;visible="NONE";legacy("REGISTERED")')
    assert g.query().vote_status == "LEGACY_ARMED"
    assert "WC_REGISTERED" in g.queue(VOTES)
    g.check("env.InGame.__civmcp_wc_handler==nil and clicks==0")


@pytest.mark.parametrize("change", ["turn=182", "mapseed=8", "seed=13", "stage=2"])
def test_stale_plans_never_send_votes(change):
    g = CongressGame('stage=0;visible="NONE"')
    assert "WC_REGISTERED" in g.queue(VOTES)
    g.script('stage=1;visible="WorldCongressPopup";' + change)
    assert "WC_VOTING_EXITED" not in asyncio.run(
        world_congress.handle_panel(g.gs, g.lua.globals().turn, "WorldCongressPopup")
    )
    g.check("accepts==0 and clicks==0")


def test_no_event_listener_required_for_existing_intro():
    g = CongressGame('visible="WorldCongressIntro"')
    assert "WC_VOTING_EXITED" in g.queue(VOTES)
    g.check("notices==1 and previews==1 and accepts==1")


def test_recovery_never_applies_plan():
    g = CongressGame('stage=0;visible="NONE"')
    assert "WC_REGISTERED" in g.queue(VOTES)
    g.script('stage=1;visible="WorldCongressPopup"')
    assert "WC_REGISTERED" in asyncio.run(recover_turn(g.gs))
    g.check("clicks==0 and accepts==0")


@pytest.mark.parametrize(
    "setup",
    [
        'stage=0;remaining=5;visible="NONE"',
        "stage=3",
        "paused=true",
        "network=true",
        'page="CONFIRM"',
        'overlay="DeclareWarPopup"',
        'overlay="NaturalDisasterPopup"',
        'page="EMERGENCY"',
        "env.WorldCongressPopup.manual()",
        "env.WorldCongressPopup.missingRow()",
        "broken=true",
        "rejectVote=true",
        "disallow=true",
        "mapseed=nil",
    ],
)
def test_unsupported_or_manually_changed_page_waits_for_review(setup):
    g = CongressGame()
    g.script(setup)
    assert "WC_VOTING_EXITED" not in g.queue(VOTES)
    g.check("clicks==0 and accepts==0 and notices==0")
    g.check(
        "env.WorldCongressPopup.UpdateVotingWidget==env.WorldCongressPopup.originalWidget"
    )


@pytest.mark.parametrize(
    "change",
    [
        "env.WorldCongressPopup.changeTarget()",
        "turn=182",
        "paused=true",
        "mapseed=42",
        "stage=2",
        "favor=8",
        'overlay="PopupDialog"',
        'page="EMERGENCY"',
        "disabledAccept=true",
        "refuseSubmit=true",
        'agenda[1].PossibleTargets[2]="钻石"',
        "costs[0]=2",
    ],
)
def test_changed_confirmation_never_commits_or_replays(change):
    g = CongressGame()
    g.before_accept = change
    assert "WC_VOTING_EXITED" not in g.queue(VOTES)
    g.check("clicks==2 and previews==1 and accepts==0")
    g.before_accept = ""
    assert "WC_VOTING_EXITED" not in g.queue(VOTES)
    g.check("accepts==0 and clicks==2")


@pytest.mark.parametrize(
    "setup",
    ["interrupt=2", "ignored=true", "disabledNext=true", "blockNext=true", "stay=true"],
)
def test_interrupted_edit_never_replays_or_submits(setup):
    g = CongressGame(setup)
    assert "WC_VOTING_EXITED" not in g.queue(VOTES)
    n = g.lua.eval("clicks")
    assert "WC_VOTING_EXITED" not in g.queue(VOTES)
    g.check(
        "env.WorldCongressPopup.UpdateResolutionChoice==env.WorldCongressPopup.originalChoice"
    )
    g.check("accepts==0")
    assert g.lua.eval("clicks") == n


@pytest.mark.parametrize("setup", ["failAccept=true", "stuck=true", ""])
def test_lost_confirmation_or_stalled_screen_is_not_success(setup):
    g = CongressGame(setup)
    g.lose_reply = not setup
    assert "UNCONFIRMED" in g.queue(VOTES)
    g.check("accepts==1 and previews==1")
    g.lose_reply = False
    g.gs = GameState(g)
    assert "WC_VOTING_EXITED" not in g.queue(VOTES)
    g.check("accepts==1 and previews==1")


def test_ambiguous_context_and_mismatched_core_are_rejected():
    g = CongressGame()
    g.lua_states = {**g.lua_states, 99: "WorldCongressPopup"}
    assert "WC_CONTEXT_UNAVAILABLE" in g.queue(VOTES)
    del g.lua_states[99]
    g.gs.get_core_turn = AsyncMock(return_value=182)
    assert "WC_CHANGED" in g.queue(VOTES)
    g.check("clicks==0 and accepts==0")


def test_vote_on_special_proposal_and_blocked_direction():
    g = CongressGame("stage=2;setProposal(1)")
    s = g.query()
    assert not s.resolutions
    assert s.proposals[0].allow_for and not s.proposals[0].allow_against
    assert "WC_NEEDS_REVIEW" in g.queue([], proposal_votes=[PROP])
    g.check("clicks==0")
    assert "WC_VOTING_EXITED" in g.queue([], proposal_votes=[{**PROP, "votes": 1}])
    g.check("sentRows[8]==1 and favor==144 and accepts==1")


def test_unlisted_proposal_never_receives_a_default():
    g = CongressGame("setProposal()")
    assert "WC_NEEDS_REVIEW" in g.queue([], allow_free_defaults=True)
    g.check("clicks==0")
    assert "WC_VOTING_EXITED" in g.queue(VOTES, proposal_votes=[PROP])
    g.check("sentRows[8]==-1 and favor==144 and accepts==1")


def test_fully_ineligible_proposal():
    g = CongressGame("setProposal(2)")
    assert "WC_VOTING_EXITED" in g.queue(VOTES)
    g.check("not sentRows[8] and clicks==2 and accepts==1")


def test_read_last_votes_and_only_close_confirmed_results():
    g = CongressGame()
    g.script(
        'stage=0;remaining=28;page="RESULTS";review.Resolutions={{Type=6,TargetType="YieldType",PlayerSelections={{PlayerID=1,OptionChosen=2,Votes=1,ResolutionTarget="生产力"},{PlayerID=7,OptionChosen=1,Votes=6}}}}'
    )
    s = g.query()
    assert s.page == "RESULTS" and s.last_votes == ["雇佣兵公司 [-15] B ×1 生产力"]
    g.check("notices==0")
    assert "WC_NOTICE_CLOSED" in asyncio.run(
        world_congress.handle_panel(g.gs, 181, "WorldCongressPopup", recover=True)
    )
    g.check("notices==1 and accepts==0")
    g.script('visible="WorldCongressPopup";page="EMERGENCY"')
    assert "WC_REVIEW" in asyncio.run(recover_turn(g.gs))
    g.check("notices==1 and accepts==0")


def test_waiting_lock_only_after_ready_and_stopped():
    g = CongressGame('visible="WorldCongressBetweenTurns";ready=true;stopped=false')
    assert "WC_WAITING" in asyncio.run(recover_turn(g.gs))
    g.check("notices==0")
    g.script("stopped=true")
    result = asyncio.run(
        world_congress.handle_panel(
            g.gs, 181, "WorldCongressBetweenTurns", recover=True
        )
    )
    assert result.startswith("WC_NOTICE_CLOSED")
    g.check("notices==1 and accepts==0")


@pytest.mark.parametrize(
    "bad",
    [
        [{**VOTES[0], "target": None}],
        [{"hash": 1, "option": 2}],
        [{**VOTES[0], "option": True}],
        [{**VOTES[0], "extra": 1}],
        [VOTES[0], {**VOTES[1], "votes": 0.5}],
    ],
)
def test_reject_bad_request_even_with_defaults(bad):
    g = CongressGame()
    with pytest.raises(ValueError):
        g.queue(bad, allow_free_defaults=True)
    g.check("clicks==0 and accepts==0")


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


def test_t186_special_uses_native_proposal_name_without_category_row():
    g = CongressGame("""
        stage=2;turn=186;remaining=25;favor=174;visible="WorldCongressIntro"
        setProposal()
        local p=proposals.Proposals[8].ProposalsOfType[1]
        p.Type=nil;p.TypeName="WC_EMERGENCY_REQUEST_AID";p.Name="请求援助";p.Sender=nil
        GameInfo.ProposalTypes={[8]={Hash=666,ProposalType="PROPOSAL_EMERGENCY"}}
    """)
    status = g.query()
    item = status.proposals[0]
    assert status.page == "INTRO" and status.stage == 2
    assert item.sender_id == -1 and item.proposal_type == "WC_EMERGENCY_REQUEST_AID"
    assert "请求援助" in item.description and "刚果" in narrate_world_congress(
        status, zh=True
    )
    g.check("notices==0 and clicks==0 and accepts==0")
    result = g.queue(
        [],
        proposal_votes=[
            {"sender": -1, "target": 7, "type": item.proposal_type, "votes": -1}
        ],
    )
    assert "WC_VOTING_EXITED" in result
    g.check(
        "sentRows.WC_EMERGENCY_REQUEST_AID==-1 and notices==1 and accepts==1 and favor==174"
    )


@pytest.mark.parametrize(
    "type_field", ["WC_EMERGENCY_MILITARY", "WC_EMERGENCY_REQUEST_AID"]
)
def test_type_name_prevents_wrong_emergency_on_same_player(type_field):
    g = CongressGame("""stage=2;setProposal()
        local p=proposals.Proposals[8].ProposalsOfType[1]
        p.Type=nil;p.TypeName="WC_EMERGENCY_REQUEST_AID"
        GameInfo.ProposalTypes=nil""")
    assert g.query().proposals[0].proposal_type == "WC_EMERGENCY_REQUEST_AID"
    msg = g.queue([], proposal_votes=[{**PROP, "type": type_field}])
    if type_field == "WC_EMERGENCY_REQUEST_AID":
        assert "WC_VOTING_EXITED" in msg
    else:
        assert "WC_NEEDS_REVIEW" in msg
        g.check("clicks==0 and accepts==0")


def test_unknown_proposal_keeps_other_choices_readable_and_never_sends():
    g = CongressGame(
        "setProposal(); proposals.Proposals[8].ProposalsOfType[1].Type=nil"
    )
    status = g.query()
    assert len(status.resolutions) == 2 and status.unknown_proposals == 1
    assert "WC_PROPOSAL_UNCONFIRMED" in narrate_world_congress(status)
    assert "WC_VOTING_EXITED" not in g.queue(VOTES)
    g.check("clicks==0 and accepts==0")


@pytest.mark.parametrize("name", ['A"=1', "X|Y", "\\n", "-", "X:1:2", True, None])
def test_proposal_identifier_cannot_change_lookup(name):
    g = CongressGame("stage=2;setProposal()")
    with pytest.raises(ValueError):
        g.queue([], proposal_votes=[{**PROP, "type": name}])
    g.check("clicks==0 and accepts==0")


def test_intro_only_never_chooses_and_cannot_confirm_anything():
    g = CongressGame('stage=2;visible="WorldCongressIntro";setProposal(2)')
    assert "open_only=True" in narrate_world_congress(g.query())
    assert "Error" in g.queue([], open_only=True, allow_free_defaults=True)
    assert "Error" in g.queue(VOTES, open_only=True)
    g.check("notices==0")
    assert "WC_INTRO_CLOSED" in g.queue([], open_only=True)
    assert "WC_CHANGED" in g.queue([], open_only=True)
    g.check("notices==1 and clicks==0 and accepts==0")
