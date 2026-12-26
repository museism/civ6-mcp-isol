"""Congress sessions and their separate follow-up emergencies."""

import json

from mcp.server.mcpserver import Context

from civ_mcp import narrate as nr
from civ_mcp import world_crisis
from civ_mcp.settings import simplified_chinese
from civ_mcp.tools.runtime import _get_game, _logged


async def get_world_congress(ctx: Context) -> str:
    """Read Congress stage, native page, selected counts, costs, targets and last published votes.

    On WorldCrisisPopup read the event, available actions and crisis ticket.
    Check the actual selected count. Unchanged favor cannot verify free votes.
    Never repeat a ballot after a submission attempt or an uncertain reply.
    """
    gs = _get_game(ctx)

    async def _run():
        # Long-lived clients may cache tool names. Keep the same public
        # entry point for a session and its subsequent emergency screen.
        current = await world_crisis.inspect_crisis(gs)
        if not current.startswith("NO_WORLD_CRISIS"):
            return current
        status = await gs.get_world_congress()
        return nr.narrate_world_congress(status, zh=simplified_chinese())

    return await _logged(ctx, "get_world_congress", {}, _run)


async def queue_wc_votes(
    ctx: Context,
    votes: str,
    allow_free_defaults: bool = False,
    proposal_votes: str = "[]",
    confirm_empty_legacy: bool = False,
    open_only: bool = False,
    crisis_ticket: str = "",
    crisis_action: str = "",
) -> str:
    """Select a Congress ballot, register a plan or respond to a separate World Crisis.

    Args:
        votes: JSON array, e.g. '[{"hash":-513644209,"option":1,"target":2,"votes":1}]'.
            Copy the hash and target from get_world_congress. Use 1 for A or 2 for B.
            Player targets use player IDs. Other targets use the displayed zero-based index.
            Votes is a maximum per resolution. One vote is free.
        allow_free_defaults: Explicitly allow one free A vote on the first target
            of each unlisted resolution. Never applies to proposals.
        proposal_votes: JSON array with sender, target, type and signed votes
            for each eligible proposal. Use the displayed type as an integer
            or a quoted native ID. Positive supports, negative opposes.
        open_only: With votes="[]" and no proposals, open a verified introduction
            without selecting anything. The game can advance an ineligible player.
        crisis_ticket: One-use ticket from get_world_congress for WorldCrisisPopup only.
        crisis_action: Use acknowledge for OK, or join/reject for an invitation.
            Requires votes="[]" with no other selections or flags. Cannot cast a vote.
        confirm_empty_legacy: Only after WC_LEGACY_EMPTY and verification of an
            empty native voting page. Requires one explicit free vote per resolution.

    WC_REGISTERED only stores intent. Resume end_turn when ready. WC_VOTING_EXITED
    verifies the page transition. Review results separately. On an uncertain
    submission or an existing selection, stop. Never send a second ballot.
    """
    gs = _get_game(ctx)

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate keys in vote entry")
        return obj

    invalid = "Error: votes and proposal_votes must be JSON arrays with unique keys. No vote submitted."
    try:
        vote_list = json.loads(votes, object_pairs_hook=unique)
        proposals = json.loads(proposal_votes, object_pairs_hook=unique)
    except (ValueError, TypeError, RecursionError):
        return invalid
    if not isinstance(vote_list, list) or not isinstance(proposals, list):
        return invalid

    if crisis_ticket or crisis_action:
        if (
            not crisis_ticket
            or not crisis_action
            or vote_list
            or proposals
            or allow_free_defaults
            or confirm_empty_legacy
            or open_only
        ):
            return "Error: supply crisis_ticket and crisis_action with empty votes and no other choices."
        return await _logged(
            ctx,
            "queue_wc_votes",
            {"crisis_action": crisis_action},
            lambda: world_crisis.respond(gs, crisis_ticket, crisis_action),
        )

    async def _run():
        return await gs.queue_wc_votes(
            vote_list,
            allow_free_defaults=allow_free_defaults,
            proposal_votes=proposals,
            confirm_empty_legacy=confirm_empty_legacy,
            open_only=open_only,
        )

    return await _logged(
        ctx,
        "queue_wc_votes",
        {
            "votes": vote_list,
            "allow_free_defaults": allow_free_defaults,
            "proposal_votes": proposals,
            "confirm_empty_legacy": confirm_empty_legacy,
            "open_only": open_only,
        },
        _run,
    )
