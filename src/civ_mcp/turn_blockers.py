"""Resolve local turn prompts once, before reserving a settlement.

The player's decisions have priority. A reminder can only be acknowledged
when the engine still presents that exact notification on the same turn.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from civ_mcp import lua as lq
from civ_mcp.binding import BindingError, strict_mode
from civ_mcp.connection import LuaError
from civ_mcp.lua.notifications import UNIT_BLOCKERS
from civ_mcp.lua.turn_prompts import (
    read_empty_queues,
    read_research,
    read_tokens,
    verify_prompt,
)
from civ_mcp.readback import observe

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState

log = logging.getLogger(__name__)
_UNVERIFIED = (
    "Turn paused — turn blockers could not be verified. No end-turn action submitted."
)
_CITY = {
    "ENDTURN_BLOCKING_CONSIDER_DISLOYAL_CITY",
    "ENDTURN_BLOCKING_CONSIDER_RAZE_CITY",
}
_STUDY = {"ENDTURN_BLOCKING_RESEARCH", "ENDTURN_BLOCKING_CIVIC"}
_ADVISORIES = {
    "ENDTURN_BLOCKING_CONSIDER_GOVERNMENT_CHANGE",
    "ENDTURN_BLOCKING_GOVERNOR_IDLE",
    "ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK",
    "ENDTURN_BLOCKING_SPY_CHOOSE_ESCAPE_ROUTE",
}


async def _city_decision(gs: GameState) -> str:
    rows = await gs.conn.execute_write(lq.build_pending_city_query())
    current = (
        re.fullmatch(r"CITY_DECISION\|([0-9]+)\|(captured|rebelled)\|(.+)", rows[0])
        if len(rows) == 1
        else None
    )
    if current:
        cid, source, name = current.groups()
        choices = (
            "keep/reject"
            if source == "rebelled"
            else "keep/raze/liberate_founder/liberate_previous"
        )
        return (
            f"CITY_DECISION | {source} {name} city_id={cid}. "
            f"Check get_cities and use city_action(city_id={cid}, action=...). Options {choices}."
        )
    return (
        ""
        if rows == ["CITY_DECISION|NONE"]
        else "CITY_UNCONFIRMED | Check get_cities and get_turn_status."
    )


def _hint(kind: str, msg: str) -> str:
    hint = lq.BLOCKING_TOOL_MAP.get(
        kind, "Review get_notifications and get_turn_status."
    )
    return f"{kind} | {msg} {hint}"


async def _inspect(gs: GameState, kind: str, msg: str) -> tuple[str, bool]:
    """Return (decision, reminder). This pass is strictly observational."""
    if kind in _CITY:
        return await _city_decision(gs), False
    if kind == "ENDTURN_BLOCKING_PRODUCTION":
        rows = await gs.conn.execute_write(read_empty_queues())
        if rows == ["CLEAN"]:
            return "", False
        if len(rows) == 1 and rows[0].startswith("EMPTY|"):
            return (
                (
                    f"{kind} | Empty queue in {rows[0][6:]}. "
                    "Review get_city_production, then set_city_production."
                ),
                False,
            )
        return "CITY_UNCONFIRMED | Check get_cities and get_turn_status.", False
    if kind == "ENDTURN_BLOCKING_UNIT_PROMOTION":
        eligible = [u.unit_id for u in await gs.get_units() if u.needs_promotion]
        if eligible:
            return (
                (
                    "UNIT_PROMOTION | "
                    f"unit_id={', '.join(map(str, eligible))}. "
                    "Check get_unit_promotions for each unit, then promote_unit."
                ),
                False,
            )
        return "", False
    if kind in UNIT_BLOCKERS:
        # Same-frame unit readiness is mandatory again in build_checked_end_turn.
        # Standing orders can leave a stale command-units notification.
        return "", False
    if kind in _STUDY:
        selected = await gs.conn.execute_write(read_research(kind))
        if selected == ["SELECTED"]:
            return "", True
    if kind == "ENDTURN_BLOCKING_GIVE_INFLUENCE_TOKEN":
        rows = await gs.conn.execute_write(read_tokens())
        if rows == ["TOKENS|0"]:
            return "", True
    if kind in _ADVISORIES:
        return "", True
    return _hint(kind, msg), False


async def _review(gs: GameState, turn: int) -> str | None:
    acknowledged: set[str] = set()
    probe = lq.build_end_turn_blocking_query()
    for _ in range(3):
        if acknowledged:
            rows = await observe(
                lambda: gs.conn.execute_write(probe),
                lambda r: any(
                    key in acknowledged for key, _ in lq.parse_end_turn_blocking(r)
                ),
            )
        else:
            rows = await gs.conn.execute_write(probe)
        if rows == ["NONE"]:
            return None
        if not rows or not all(s.startswith("BLOCKING|") for s in rows):
            return _UNVERIFIED
        choices = []
        reminders = []
        stale = []
        for kind, msg in lq.parse_end_turn_blocking(rows):
            text, reminder = await _inspect(gs, kind, msg)
            if text:
                choices.append(text)
            elif reminder:
                reminders.append((kind, msg))
            else:
                stale.append((kind, msg))
        if choices:
            return "Cannot end turn — " + "\n".join(choices) + " No turn submitted."
        if not reminders:
            # Only stale or unsupported unit notifications remain. The
            # same-frame dispatch guard checks readiness and CanEndTurn.
            if stale:
                lines = await gs.conn.execute_write(
                    'print(UI.CanEndTurn()==true and "CAN_END" or "CANNOT_END"); '
                    f'print("{lq.SENTINEL}")'
                )
                if lines != ["CAN_END"]:
                    return "Cannot end turn — " + "\n".join(
                        _hint(*item) for item in stale
                    )
            return None
        # Handle at most one prompt, then observe the next native screen.
        # Never fire the same callback twice if it has not cleared yet.
        if await gs.get_core_turn() != turn:
            return "TURN_CHANGED | Verify get_game_overview. No turn submitted."
        acknowledged_now = False
        for kind, msg in reminders:
            if kind in acknowledged:
                continue
            rows = await gs.conn.execute_write(verify_prompt(turn, kind))
            if rows == ["NOT_CURRENT"]:
                continue
            if rows in (["REVIEW_PENDING"], ["REVIEW_REFUSED"]):
                return "WC_LOOK_UNCONFIRMED | Review get_world_congress. No vote or turn submitted. Do not resend."
            if rows == ["ACKNOWLEDGED"] or (
                len(rows) == 1 and rows[0].startswith("OK:ESCAPE_ROUTE|")
            ):
                acknowledged.add(kind)
                acknowledged_now = True
                break
            return "Cannot end turn — " + _hint(kind, msg) + " No turn submitted."
        if not acknowledged_now:
            return "Cannot end turn — " + "\n".join(_hint(*item) for item in reminders)
    return "TURN_CHECK_REQUIRED | Review remaining decisions with get_turn_status. No turn submitted."


async def _resolve_local_blockers(
    gs: GameState, turn_at_entry: int | None
) -> str | None:
    if turn_at_entry is None or gs._pending_end_turn is True:
        return "TURN_CHECK_REQUIRED | Verify get_turn_status. No turn submitted."
    try:
        warning = await _screen(gs)
        if warning:
            return warning
        return await _review(gs, turn_at_entry)
    except BindingError:
        raise
    except (LuaError, OSError, EOFError, ValueError, IndexError):
        log.debug("Cannot verify turn prompts", exc_info=True)
        return _UNVERIFIED


async def _screen(gs: GameState) -> str | None:
    # Pre-dismiss any ExclusivePopupManager popups (wonder, disaster, era)
    # that may hold engine locks blocking turn advancement.
    try:
        pre_dismiss = await gs.dismiss_popup()
        if "WAITING_FOR_USER|" in pre_dismiss or pre_dismiss.startswith(
            ("DIPLOMACY_OVERVIEW_CLOSED", "DIPLOMACY_VIEW_CHANGED")
        ):
            return "Turn paused — " + pre_dismiss
        if strict_mode() and "Popup closure unconfirmed" in pre_dismiss:
            return (
                "Turn paused — "
                + pre_dismiss
                + ". Verify the panel before ending the turn."
            )
        if strict_mode() and pre_dismiss.startswith(
            (
                "Screen left open for review:",
                "Trade view active.",
            )
        ):
            return "Turn paused — " + pre_dismiss
        if "Dismissed" in pre_dismiss:
            log.info("Pre-turn popup dismissed: %s", pre_dismiss)
    except BindingError:
        raise
    except Exception:
        log.debug("Pre-turn dismiss failed", exc_info=True)
        if strict_mode():
            return (
                "Turn paused — pre-turn popup state unavailable. No action submitted."
            )

    # A future agenda can still contain last session's results. Never force
    # defaults in order to enter Congress. Once visible the native page
    # either consumes a registered ballot or pauses for the agent's choices.
    try:
        wc_status = await gs.get_world_congress()
        if getattr(wc_status, "vote_status", "") == "LEGACY_ARMED":
            return (
                "Turn paused — WC_LEGACY_ARMED | Review get_world_congress and replace "
                "the old handler with queue_wc_votes before submitting."
            )
        if wc_status.is_in_session:
            return (
                "Turn paused — WC_IN_SESSION | Check get_world_congress and get_turn_status. "
                "No ordinary turn submitted."
            )
    except ValueError:
        log.debug("World Congress unavailable for this ruleset", exc_info=True)

    return None
