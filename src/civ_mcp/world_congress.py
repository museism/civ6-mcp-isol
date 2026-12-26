"""Drive one native World Congress page at a time.

The popup owns the selections, preview token and one-shot receipt. The Python
process may restart between requests. Only a live, authorized ballot can reach
the game's Accept callback, and read-only tools never advance the page.
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING

from civ_mcp.connection import LuaError
from civ_mcp.lua import congress_ui as ui
from civ_mcp.lua._helpers import raise_if_unsupported
from civ_mcp.lua.congress import (
    build_world_congress_query,
    parse_world_congress_response,
)
from civ_mcp.lua.models import WorldCongressStatus

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState

INTRO, POPUP, WAITING = ui.CONGRESS_PANELS
CHECK = "WC_UNCONFIRMED | Check get_world_congress and get_turn_status. Do not repeat a vote."
HOLD = "WC_SUBMISSION_UNCONFIRMED | Check get_world_congress and get_turn_status. Do not resend."
REVIEW = "WC_NEEDS_REVIEW | Review the live agenda in get_world_congress. Use queue_wc_votes with a complete ballot."
EXISTING = "WC_EXISTING_BALLOT | Leave the selected votes and confirmation page intact. Check get_world_congress. Do not resubmit."
LEGACY = "WC_LEGACY_EMPTY | The old tool reported an attempt but the native ballot is empty. Check get_world_congress. Only after verifying zero choices, explicitly authorize the free ballot with confirm_empty_legacy=True."
STALE = "WC_CHANGED | Page, player, game or turn changed. Check get_turn_status and get_world_congress before continuing."
RECEIPTS = {"SENDING", "REQUESTED", "SUBMISSION_UNCONFIRMED"}
INCOMPLETE = {"EDITING", "PREVIEW", "EXISTING_BALLOT", "CONFIRM"}


@dataclass(frozen=True)
class Frame:
    turn: int
    player: int
    stage: int
    panel: str
    legacy: str
    session: bool
    remaining: int
    favor: int

    @property
    def args(self) -> tuple[int, int, int]:
        return self.turn, self.player, self.stage

    @property
    def active(self) -> bool:
        return self.session and self.stage in (1, 2)


@dataclass(frozen=True)
class Ballot:
    page: str
    status: str = "NONE"
    count: int = 0
    total: int | None = None
    summary: str = ""

    @property
    def empty(self) -> bool:
        return self.page == "VOTING" and self.count > 0 and self.total == 0


def _frame(lines: list[str]) -> Frame | None:
    raise_if_unsupported(lines)
    rows = [line.split("|") for line in lines if line.startswith("WC_FRAME|")]
    if len(rows) != 1 or len(rows[0]) != 9:
        return None
    _, turn, player, stage, panel, old, active, remaining, favor = rows[0]
    if (
        active not in {"true", "false"}
        or old not in {"NONE", "ARMED", "SUBMITTED", "SUBMISSION_UNCONFIRMED"}
        or panel not in (*ui.CONGRESS_PANELS, "NONE", "OVERLAY")
        or not turn.isdigit()
        or not player.isdigit()
        or stage not in {"0", "1", "2", "3"}
    ):
        return None
    try:
        return Frame(
            int(turn),
            int(player),
            int(stage),
            panel,
            old,
            active == "true",
            int(remaining),
            int(favor),
        )
    except ValueError:
        return None


async def read_frame(gs: GameState) -> Frame | None:
    return _frame(await gs.conn.execute_write(ui.build_congress_frame(), timeout=2.5))


def _index(gs: GameState, name: str) -> int | None:
    matches = [i for i, n in gs.conn.lua_states.items() if n == name]
    return matches[0] if len(matches) == 1 else None


async def _call(gs: GameState, index: int, code: str) -> list[str]:
    lines = await gs.conn.execute_in_state(
        index, code, timeout=3.0, retry_on_disconnect=False
    )
    rows = [line.split("|")[1:] for line in lines if line.startswith("WC_UI|")]
    return rows[0] if len(rows) == 1 else ["UNCONFIRMED"]


async def _inspect(gs: GameState, f: Frame, index: int) -> Ballot:
    row = await _call(gs, index, ui.build_congress_inspect(*f.args))
    if (
        len(row) == 5
        and row[0] in {"VOTING", "CONFIRM"}
        and row[2].isdigit()
        and row[3].isdigit()
    ):
        return Ballot(row[0], row[1], int(row[2]), int(row[3]), row[4])
    if len(row) == 2 and row[0] in {
        "HIDDEN",
        "REVIEW",
        "TRANSITION",
        "RESULTS",
        "EMERGENCY",
    }:
        return Ballot(*row)
    return Ballot("UNCONFIRMED")


def _status(f: Frame, b: Ballot) -> str:
    if b.page == "UNCONFIRMED" or (b.page == "HIDDEN" and f.panel == POPUP):
        return "UNCONFIRMED"
    if b.status in RECEIPTS:
        return "SUBMISSION_UNCONFIRMED" if b.page in {"VOTING", "CONFIRM"} else b.status
    if b.status in INCOMPLETE:
        return b.status
    if f.legacy == "SUBMISSION_UNCONFIRMED":
        return f.legacy
    if f.legacy == "SUBMITTED" and f.stage == 1:
        return "LEGACY_EMPTY" if b.empty else "SUBMISSION_UNCONFIRMED"
    if f.legacy == "ARMED":
        return "LEGACY_ARMED"
    if b.page == "CONFIRM" or (b.page == "VOTING" and b.total):
        return "EXISTING_BALLOT"
    if b.status == "REGISTERED":
        return b.status
    if b.page == "VOTING":
        return "NEEDS_REVIEW"
    return b.page if b.page != "HIDDEN" else ""


async def query(gs: GameState) -> WorldCongressStatus:
    lines = await gs.conn.execute_write(build_world_congress_query())
    status = parse_world_congress_response(lines)
    f = _frame(lines)
    if f is None or (f.session, f.remaining, f.favor) != (
        status.is_in_session,
        status.turns_until_next,
        status.favor,
    ):
        status.vote_status = "UNCONFIRMED"
        return status
    status.stage = f.stage
    status.page = {INTRO: "INTRO", WAITING: "WAITING", "OVERLAY": "OVERLAY"}.get(
        f.panel, ""
    )
    if f.panel == "NONE" and not f.session and f.remaining != 0 and f.legacy == "NONE":
        return status
    index = _index(gs, POPUP)
    if index is None:
        status.vote_status = "CONTEXT_UNAVAILABLE"
        return status
    b = await _inspect(gs, f, index)
    if b.page != "HIDDEN":
        status.page = b.page
    status.ballot_summary = b.summary
    status.selected_votes = b.total
    status.vote_status = (
        "PROPOSAL_UNCONFIRMED" if status.unknown_proposals else _status(f, b)
    )
    return status


async def _unchanged(gs: GameState, f: Frame, index: int, name: str = POPUP) -> bool:
    return (
        await gs.get_core_turn() == f.turn
        and await read_frame(gs) == f
        and _index(gs, name) == index
    )


async def _notice(gs: GameState, f: Frame) -> Frame | None:
    index = _index(gs, f.panel)
    if index is None or not await _unchanged(gs, f, index, f.panel):
        return None
    reply = await _call(gs, index, ui.build_congress_notice(*f.args, f.panel))
    if reply == ["WAITING"] or reply == ["REVIEW"]:
        return f
    if reply != ["CLOSE_REQUESTED"]:
        return None
    for delay in (0.08, 0.2, 0.4, 0.7):
        await asyncio.sleep(delay)
        now = await read_frame(gs)
        if (
            now
            and now.player == f.player
            and now.panel not in {f.panel, "OVERLAY"}
            and (
                f.panel != INTRO
                or now.panel in (POPUP, WAITING)
                or now.stage != f.stage
            )
        ):
            return now
    return None


async def _submit(gs: GameState, f: Frame, index: int) -> str:
    if not await _unchanged(gs, f, index):
        return STALE
    token = secrets.token_hex(16)
    preview = await _call(gs, index, ui.build_congress_prepare(*f.args, token))
    if preview == ["NEEDS_REVIEW"]:
        return REVIEW
    if len(preview) == 1 and preview[0] in INCOMPLETE:
        return EXISTING
    if (
        len(preview) != 4
        or preview[0] != "PREVIEW"
        or preview[3] != token
        or not preview[1].isdigit()
        or not preview[2].isdigit()
        or int(preview[1]) < 1
    ):
        return CHECK
    if not await _unchanged(gs, f, index):
        return STALE
    reply = await _call(gs, index, ui.build_congress_confirm(*f.args, token))
    if reply == ["CHANGED"]:
        return STALE
    if reply != ["REQUESTED", *preview[1:3]]:
        return HOLD
    for delay in (0.08, 0.2, 0.45, 0.9, 1.2):
        await asyncio.sleep(delay)
        now = await read_frame(gs)
        if not now or now.player != f.player or now.turn < f.turn:
            return HOLD
        if now.panel == "OVERLAY":
            continue
        if now.panel == WAITING or now.stage != f.stage or now.turn > f.turn:
            if now.panel == POPUP and now.stage == f.stage:
                continue
            return (
                f"WC_VOTING_EXITED | Native preview votes={preview[1]}, cost={preview[2]}. "
                f"Now stage={now.stage}, panel={now.panel}, favor={now.favor}. "
                "Final tally pending. Check get_turn_status and get_world_congress. Do not repeat the ballot."
            )
    return HOLD


async def _drive(
    gs: GameState,
    *,
    turn: int | None = None,
    panel: str | None = None,
    recover: bool = False,
    votes: list[dict] | None = None,
    proposals: list[dict] | None = None,
    defaults: bool = False,
    legacy: bool = False,
    open_only: bool = False,
) -> str:
    f = await read_frame(gs)
    if not f or (turn is not None and f.turn != turn) or (panel and f.panel != panel):
        return STALE
    if open_only and f.panel != INTRO:
        return STALE
    explicit = votes is not None
    if f.panel == "OVERLAY":
        return CHECK
    if f.panel == INTRO:
        if not f.active or recover or legacy:
            return "WC_INTRO | Read get_world_congress and use queue_wc_votes for the active session."
        opened = await _notice(gs, f)
        if opened and (opened.stage != f.stage or opened.panel == WAITING):
            return "WC_INTRO_CLOSED | The game advanced without a ballot from MCP. Check get_turn_status."
        if not opened or opened.args != f.args or opened.panel != POPUP:
            return CHECK
        if open_only:
            return "WC_INTRO_CLOSED | Review get_world_congress. No votes cast by MCP."
        f = opened
    if f.panel == WAITING or (f.panel == POPUP and not f.active):
        if explicit:
            return STALE
        if f.panel == POPUP and (f.stage not in (0, 3) or f.session):
            return "WC_TRANSITION | Wait for get_turn_status. Do not vote again."
        after = await _notice(gs, f)
        if after is None:
            return CHECK
        if after.panel != f.panel:
            return f"WC_NOTICE_CLOSED | {f.panel} closed. Check get_turn_status."
        if f.panel == WAITING:
            return "WC_WAITING | The game is resolving Congress. Wait and check get_turn_status. Do not vote again."
        return "WC_REVIEW | Check get_world_congress. Leave proposals and confirmations open for review."
    before = f.panel == "NONE" and f.stage == 0 and not f.session and f.remaining == 0
    if not before and not (f.panel == POPUP and f.active):
        return STALE
    index = _index(gs, POPUP)
    if index is None:
        return "WC_CONTEXT_UNAVAILABLE | No unique native voting context. Check get_world_congress. No new vote."
    b = await _inspect(gs, f, index)
    status = _status(f, b)
    if status in RECEIPTS:
        return HOLD
    if status in INCOMPLETE:
        return EXISTING
    if status == "UNCONFIRMED":
        return CHECK
    if not before and not b.empty:
        return CHECK
    if recover:
        if status == "LEGACY_EMPTY":
            return LEGACY
        if status == "REGISTERED":
            return "WC_REGISTERED | Ballot awaiting the next end_turn check. No new vote from recover_turn."
        return REVIEW
    if status == "LEGACY_ARMED":
        if not explicit or not before or not await _unchanged(gs, f, index):
            return "WC_LEGACY_ARMED | Replace the old pre-session plan with queue_wc_votes before end_turn."
        reply = await gs.conn.execute_write(ui.build_disarm_legacy(f.turn, f.player))
        if reply != ["WC_DISARMED"]:
            return CHECK
        f2 = await read_frame(gs)
        if (
            not f2
            or f2.args != f.args
            or f2.legacy != "NONE"
            or f2.panel != "NONE"
            or f2.session
            or f2.remaining != 0
        ):
            return STALE
        f = f2
    if status == "LEGACY_EMPTY":
        if not explicit or not legacy:
            return LEGACY
        if (
            defaults
            or proposals
            or not votes
            or any(int(v.get("votes", v.get("num_votes", 1))) != 1 for v in votes)
        ):
            return "WC_LEGACY_EMPTY | Supply one explicit free vote per resolution. No defaults or paid votes."
        await asyncio.sleep(0.35)
        if not await _unchanged(gs, f, index) or await _inspect(gs, f, index) != b:
            return STALE
    elif legacy:
        return STALE
    if explicit:
        if not await _unchanged(gs, f, index):
            return STALE
        reply = await _call(
            gs,
            index,
            ui.build_register_wc_voter(
                votes,
                allow_free_defaults=defaults,
                proposal_votes=proposals,
                turn=f.turn,
                player=f.player,
                stage=f.stage,
                legacy_empty=legacy,
            ),
        )
        if reply != ["REGISTERED"]:
            return EXISTING if reply[0] in INCOMPLETE else CHECK
        if before:
            return "WC_REGISTERED | Plan stored for this turn only. No votes cast. Resume end_turn when ready."
    elif status != "REGISTERED" or before:
        return REVIEW
    return await _submit(gs, f, index)


async def _bounded(gs: GameState, **kwargs) -> str:
    try:
        async with asyncio.timeout(28):
            return await _drive(gs, **kwargs)
    except (LuaError, TimeoutError, ConnectionError, EOFError, ValueError):
        return CHECK


async def queue(
    gs: GameState,
    votes: list[dict],
    *,
    allow_free_defaults: bool = False,
    proposal_votes: list[dict] | None = None,
    confirm_empty_legacy: bool = False,
    open_only: bool = False,
) -> str:
    """Handle an existing voting page or register a regular pre-session ballot."""
    props = proposal_votes if proposal_votes is not None else []
    ui.ballot_preferences(votes, props, allow_free_defaults)
    if type(confirm_empty_legacy) is not bool:
        raise ValueError("confirm_empty_legacy must be a boolean")
    if open_only:
        if (
            open_only is not True
            or votes
            or props
            or allow_free_defaults
            or confirm_empty_legacy
        ):
            return "Error: open_only requires empty arrays without default votes or recovery flags."
        return await _bounded(gs, open_only=True)
    if not votes and not props and not allow_free_defaults:
        return "Error: Review get_world_congress. Supply choices or explicitly enable allow_free_defaults."
    return await _bounded(
        gs,
        votes=votes,
        proposals=props,
        defaults=allow_free_defaults,
        legacy=confirm_empty_legacy,
    )


async def handle_panel(
    gs: GameState, turn: int, panel: str, *, recover: bool = False
) -> str:
    """Only the end-turn path may apply a previously registered plan."""
    return await _bounded(gs, turn=turn, panel=panel, recover=recover)
