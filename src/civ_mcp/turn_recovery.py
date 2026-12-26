"""Foreground recovery with no code path to a new turn or gameplay order."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from civ_mcp import lua as lq
from civ_mcp import world_congress as congress
from civ_mcp.binding import BindingError
from civ_mcp.connection import LuaError
from civ_mcp.diplomacy_overview import diplomacy_overview
from civ_mcp.end_turn import _world_popup
from civ_mcp.game_lifecycle import dismiss_popup
from civ_mcp.leader_speech import finish_speech, inspect_leader
from civ_mcp.lua.congress_ui import CONGRESS_PANELS
from civ_mcp.lua.popup import NOTICE_POPUPS
from civ_mcp.settings import simplified_chinese
from civ_mcp.turn_observation import (
    TurnReading,
    _turn_returned,
    describe_turn_status,
    inspect_turn,
)
from civ_mcp.turn_panels import LEADER_PANELS, panel_guidance

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState


# Repeated UI switches during a long AI turn can delay the game. Allow a
# couple of frames for controls to settle, then back off and give control
# to the caller. The MCP middleware also bounds slow or missing Lua replies.
_DELAYS = (0.0, 0.5, 1.0, 2.5, 4.0)


async def _leader(gs: GameState, turn: int, name: str) -> tuple[str, bool]:
    """(guidance, close requested). Choices, offers and hidden sessions are untouched."""
    if name == "DiplomacyDealView":
        return "", False
    if name == "DiplomacyActionView":
        result = await diplomacy_overview(gs.conn, close=True, expected_turn=turn)
        if result:
            return result, result.startswith("DIPLOMACY_OVERVIEW_CLOSED")
    sessions = await gs.get_diplomacy_sessions()
    if len(sessions) != 1:
        return "", False
    session = sessions[0]
    if (
        name == "DiplomacyActionView"
        and session.phase == "WAIT"
        and not session.buttons
        and not session.deal_summary
        and not session.panels_hidden
        and not session.choices
    ):
        stage, seen = await inspect_leader(gs.conn, session)
        if stage == "SPEECH" and seen == turn and await gs.get_core_turn() == turn:
            result = await finish_speech(gs.conn, session, turn)
            if result == "SPEECH_END_REQUESTED":
                await asyncio.sleep(0.65)
            return (
                result
                + " | Check get_pending_diplomacy for the current view. No answer sent.",
                False,
            )
    if (
        session.phase != "GOODBYE"
        or session.buttons != "GOODBYE"
        or session.choices
        or session.panels_hidden
        or session.deal_summary
    ):
        return "", False
    if await gs.get_pending_deals() or await gs.get_core_turn() != turn:
        return "", False
    script = lq.build_diplomacy_respond(
        session.other_player_id,
        "EXIT",
        expected_session_id=session.session_id,
        expected_turn=turn,
    )
    lines = await gs.conn.execute_write(script)
    if lines != ["OK:SESSION_CLOSED"]:
        return "DIPLOMACY_VIEW_CHANGED | " + panel_guidance("PANEL|" + name), False
    # A native CloseSession call is asynchronous. Verify the next visible state.
    return f"FAREWELL_REQUESTED | session={session.session_id}", True


def _show(history: list[str], message: str) -> str:
    # Stop codes must remain the first token, even after successful cleanups.
    if history and message.startswith("PANEL|"):
        prior = ", ".join(entry.partition(" | ")[0] for entry in history)
        return f"{message}\nPREVIOUS_SCREEN | {prior}. A different screen is active."
    return "\n".join([message, *history])


async def _recover(gs: GameState, history: list[str]) -> str:
    zh = simplified_chinese()
    over = gs._last_game_over or await gs.check_game_over()
    if over is not None:
        gs._last_game_over = over
        gs._pending_end_turn = False
        gs._pending_end_turn_from = None
        return "GAME OVER | " + (
            "对局已结束，请用 get_game_overview 查看结果。"
            if zh
            else "Review the result in get_game_overview."
        )
    pending = gs._pending_end_turn_from if gs._pending_end_turn else None
    previous: TurnReading | None = None
    attempted: set[tuple[int, str]] = set()
    for delay in _DELAYS:
        if delay:
            await asyncio.sleep(delay)
        reading = await inspect_turn(gs)
        core, ui, status = reading.core, reading.ui, reading.native
        if core is None or ui is None:
            previous = None
            continue
        if pending is not None and core < pending:
            return f"TURN_REGRESSED | {pending} -> {core}. Check get_game_overview and verify the loaded save."
        if gs._unreported_advance or (
            pending is not None and ui == core and core > pending
        ):
            return await describe_turn_status(gs, reading)
        # The only supported mismatch is a report on the previous UI turn.
        # Do not touch a leader, trade, or a screen belonging to the new turn.
        world = status in {"NATURAL_WONDER", "PANEL|NaturalDisasterPopup"}
        if ui != core and not (world and core == ui + 1):
            previous = None
            continue
        if pending is not None and ui != pending:
            return await describe_turn_status(gs, reading)
        if world or status.startswith("PANEL|"):
            name = status.split("|")[-1]
            key = (ui, name)
            if key in attempted:
                # A close animation may still be playing. Never invoke the same
                # callback again just because the panel has yet to disappear.
                previous = reading
                continue
            if world:
                attempted.add(key)
                result = await _world_popup(gs, ui, status)
                if result:
                    if not result.verified:
                        return result.message
                    history.append(result.kind + "_CLOSED | " + result.message)
            elif name in CONGRESS_PANELS:
                message = await congress.handle_panel(gs, ui, name, recover=True)
                if not message.startswith("WC_NOTICE_CLOSED"):
                    return f"{status} | {reading.details} | {message}"
                attempted.add(key)
                history.append(message)
            elif name in LEADER_PANELS:
                message, requested = await _leader(gs, ui, name)
                if not requested:
                    return (
                        message
                        or f"{status} | {reading.details} | {panel_guidance(status)}"
                    )
                attempted.add(key)
                history.append(message)
            elif name in NOTICE_POPUPS:
                attempted.add(key)
                notice = await dismiss_popup(
                    gs.conn, allow_overview=False, expected_notice=key
                )
                if notice.startswith("WAITING_FOR_USER|"):
                    return notice
                if notice.startswith("Dismissed:"):
                    history.append(notice)
            else:
                return f"{status} | {reading.details} | {panel_guidance(status)}"
            previous = None
            continue
        if status in {"RETURNED", "UNITS"}:
            if not gs._pending_end_turn:
                return await describe_turn_status(gs, reading)
            # Two independent same-turn observations and a final core check
            # are required before releasing the pending request.
            if (
                pending == core
                and previous is not None
                and previous.core == core
                and previous.ui == ui
                and previous.native in {"RETURNED", "UNITS"}
                and await gs.get_core_turn() == core
            ):
                message = _turn_returned(gs)
                actionable = await inspect_turn(gs)
                return message + "\n" + await describe_turn_status(gs, actionable)
        previous = reading
    if previous is None and (reading.ui, reading.native.split("|")[-1]) in attempted:
        # A report can appear on our very last sample. Do not report its
        # pre-close status as evidence that the panel is still open.
        reading = previous = await inspect_turn(gs)
    if previous and (previous.ui, previous.native.split("|")[-1]) in attempted:
        hint = (
            "屏幕仍可见，未重复点击。请核实当前窗口。"
            if zh
            else "The screen is still visible. Verify the UI before continuing. No repeat clicks."
        )
        return f"RECOVERY_UNCONFIRMED | {previous.native} | {hint}"
    return await describe_turn_status(gs, reading)


async def recover_turn(gs: GameState) -> str:
    """Advance the inspection only. Keep the original dispatch through uncertainty."""
    history: list[str] = []
    try:
        result = await _recover(gs, history)
    except BindingError:
        raise
    except (LuaError, OSError, EOFError):
        result = "TURN_UNCONFIRMED | " + (
            "恢复检查中断。请用 get_turn_status 核实当前状态，未重发指令。"
            if simplified_chinese()
            else "Recovery check interrupted. Use get_turn_status. No orders resent."
        )
    return _show(history, result)
