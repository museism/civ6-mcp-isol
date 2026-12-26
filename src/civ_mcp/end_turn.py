"""End-turn state machine — snapshot, blocker resolution, turn advancement."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import civ_mcp.narrate as nr
from civ_mcp import lua as lq
from civ_mcp import world_congress as congress
from civ_mcp.binding import BindingError, strict_mode
from civ_mcp.connection import LuaError
from civ_mcp.diplomacy_overview import diplomacy_overview
from civ_mcp.game_lifecycle import cleanup_old_autosaves, save_game
from civ_mcp.lua.congress_ui import CONGRESS_PANELS
from civ_mcp.lua.turn_diplomacy import (
    background_candidate,
    build_checked_end_turn,
    build_turn_probe,
)
from civ_mcp.lua.turn_status import build_turn_screen_query, parse_turn_screen
from civ_mcp.natural_wonder import (
    WonderResult,
    handle_natural_disaster,
    handle_natural_wonder,
)
from civ_mcp.settings import auto_recover_enabled, simplified_chinese
from civ_mcp.turn_blockers import _resolve_local_blockers
from civ_mcp.turn_observation import (
    TurnReading,
    _pending_status,
    _turn_returned,
    describe_turn_status,
    inspect_turn,
    request_state,
)
from civ_mcp.turn_panels import panel_guidance
from civ_mcp.turn_warnings import (
    _check_empire_warnings,
    _check_save_scumming,
    _check_victory_proximity,
)

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState

__all__ = [
    "TurnReading",
    "describe_turn_status",
    "execute_end_turn",
    "inspect_turn",
    "request_state",
]

log = logging.getLogger(__name__)


async def _check_mid_turn_diplomacy(
    gs: GameState,
    turn_before: int | None,
) -> tuple[str | None, int | None]:
    """Return a blocker or the observed new turn. Never resubmit ACTION_ENDTURN."""
    try:
        sessions = await gs.get_diplomacy_sessions()

        # Hidden inquiry panels can outlive the exchange. Let native control
        # checks run instead of pausing for a response that does not exist.
        def visible_encounters(
            rows: list[lq.DiplomacySession],
        ) -> list[lq.DiplomacySession]:
            return [
                s for s in rows if not (s.panels_hidden and background_candidate(s))
            ]

        sessions = visible_encounters(sessions)
        if any(not s.buttons and not s.deal_summary for s in sessions):
            await asyncio.sleep(0.5)
            sessions = await gs.get_diplomacy_sessions()
            sessions = visible_encounters(sessions)
        if not sessions:
            # A pending flag without visible, valid terms is diagnostic only.
            pending = await gs.get_pending_deals()
            if pending:
                return (
                    "Turn paused — unresolved trade.\n"
                    + nr.narrate_pending_deals(pending)
                    + "\nUse end_turn to resume waiting.",
                    None,
                )
            return None, None

        # A delayed farewell can appear after respond_to_diplomacy returned.
        # War status, unchanging text and an empty UI do not authorize closing.
        current = sessions[0]
        if (
            len(sessions) == 1
            and current.buttons == "GOODBYE"
            and not current.deal_summary
        ):
            close_lua = lq.build_diplomacy_respond(
                current.other_player_id, "EXIT", expected_session_id=current.session_id
            )
            reply = await gs.conn.execute_write(close_lua)
            if "OK:SESSION_CLOSED" not in reply:
                return (
                    "Turn paused — diplomacy changed. Recheck get_pending_diplomacy before replying.",
                    None,
                )
            long_wait = auto_recover_enabled()
            for _ in range(10 if long_wait else 2):
                await asyncio.sleep(2 if long_wait else 0.5)
                turn_after = await gs.get_core_turn()
                if (
                    turn_before is not None
                    and turn_after is not None
                    and turn_after > turn_before
                ):
                    return None, turn_after
            return (
                f"Turn paused — closed the farewell from {current.other_civ_name}. The turn is still in progress. "
                "Check get_pending_diplomacy and get_pending_trades, then resume with end_turn."
            ), None

        return (
            "Turn paused — diplomacy pending.\n"
            + nr.narrate_diplomacy_sessions(sessions)
            + "\nAfter resolving it, call end_turn to resume waiting."
        ), None
    except BindingError:
        raise
    except Exception:
        log.debug("Mid-turn diplomacy check failed", exc_info=True)
        return None, None


async def _turn_screen(gs: GameState) -> tuple[int | None, str]:
    try:
        return parse_turn_screen(await gs.conn.execute_write(build_turn_screen_query()))
    except (ConnectionError, TimeoutError, LuaError):
        log.debug("UI turn unavailable", exc_info=True)
        return None, "UNKNOWN"


async def _world_popup(gs: GameState, turn: int, panel: str) -> WonderResult | None:
    """Only an identified informational screen can unlock a turn in progress."""
    if panel == "NATURAL_WONDER":
        return await handle_natural_wonder(gs.conn, turn, visible_hint=True)
    if panel in {"NATURAL_DISASTER", "PANEL|NaturalDisasterPopup"}:
        return await handle_natural_disaster(gs.conn, turn, visible_hint=True)
    return None


async def _turn_changed(
    gs: GameState, expected: int, observed: int | None, source: str = "GameCore"
) -> str:
    """Never apply an earlier request to a newer turn, even after a popup closes."""
    ui_turn, panel = await _turn_screen(gs)
    details = (
        f"expected={expected}, {source}={observed}, InGame={ui_turn}, screen={panel}"
    )
    popup = None
    # The engine may have advanced one turn while the UI is still showing
    # the old turn's cinematic. Never close anything on an unrelated turn.
    if (
        source == "GameCore"
        and ui_turn is not None
        and observed == ui_turn + 1
        and expected in (ui_turn, observed)
    ):
        popup = await _world_popup(gs, ui_turn, panel)
    if popup and not popup.verified:
        return f"Turn paused — {popup.message}\nTURN_CHANGED | {details}"
    guidance = (
        "回合读数不一致，未提交结算。请用 get_game_overview 核对回合。"
        "若已推进，按新回合行动；若仍不一致，暂停并请用户核实画面。不要反复提交或读档。"
        if simplified_chinese()
        else "The turn has changed. No end-turn action submitted. Check get_game_overview. "
        "If advanced, play the new turn. If still inconsistent, pause and ask the player. Do not retry or reload."
    )
    extra = f"\n{popup.message}" if popup else ""
    return f"Cannot end turn — TURN_CHANGED | {details} | {guidance}{extra}"


async def _turn_guard_message(
    gs: GameState, lines: list[str], turn: int | None = None
) -> str:
    """Report an engine blocker without inventing a reply to a hidden session."""
    reason = next(
        (s.split("|", 1)[1] for s in lines if s.startswith("TURN_BLOCKED|")),
        "UNKNOWN",
    )
    if reason == "GAME_OVER":
        return (
            await _official_result(gs)
            or "RESULT_UNCONFIRMED | Game ended during the request. Check get_game_overview. No turn submitted."
        )
    if reason == "TURN_CHANGED" and turn is not None:
        return await _turn_changed(gs, turn, await gs.get_core_turn())
    if reason == "DECISION" and turn is not None:
        current, screen = await _turn_screen(gs)
        name = screen.removeprefix("PANEL|")
        if current == turn and name == "ChooseArtifact":
            return f"Turn paused — {screen} | " + panel_guidance(screen)
        if current == turn and name in CONGRESS_PANELS:
            return (
                f"Turn paused — decision screen {screen} | "
                + await congress.handle_panel(gs, turn, name)
            )
    if reason == "DIPLOMACY_VIEW" and turn is not None:
        outcome = await diplomacy_overview(gs.conn, close=True, expected_turn=turn)
        if outcome:
            return "Turn paused — " + outcome
        return (
            "Cannot end turn: DiplomacyActionView visible. "
            "Check get_pending_diplomacy and get_pending_trades. "
            "If no choice is visible, inspect dismiss_popup once. No action submitted."
        )
    if reason == "UNITS":
        return (
            "Cannot end turn — UNITS_NEED_ORDERS | 游戏确认仍有单位在等命令。"
            "请用 get_turn_status 定位首个待命单位，核对 get_units 并逐个下令。本次未提交结算，不要批量跳过。"
            if simplified_chinese()
            else "Cannot end turn — UNITS_NEED_ORDERS | The game has units awaiting orders. "
            "Check get_turn_status for the first ready unit, then get_units. Give individual orders. No turn submitted."
        )
    if reason in {"NATURAL_WONDER", "NATURAL_DISASTER"} and turn is not None:
        popup = await _world_popup(gs, turn, reason)
        if popup:
            return await _after_world_popup(gs, turn, popup)
        return (
            "Turn paused — screen changed. Check get_game_overview. No turn submitted."
        )
    if reason in lq.BLOCKING_TOOL_MAP:
        return f"Cannot end turn — {reason} | {lq.BLOCKING_TOOL_MAP[reason]} No turn submitted."
    if reason == "NOT_READY":
        report = "Cannot end turn: UI.CanEndTurn() did not confirm readiness."
        try:
            notes = await gs.conn.execute_write(lq.build_end_turn_blocking_query())
            for key, text in lq.parse_end_turn_blocking(notes):
                hint = lq.BLOCKING_TOOL_MAP.get(key, "Check get_notifications.")
                report += f"\n  - {key} {text} — {hint}"
        except (ConnectionError, LuaError, TimeoutError):
            log.debug("Unable to check turn blockers", exc_info=True)
        return report + "\nNo confirmed diplomatic choice. Do not respond or resend."
    detail = {
        "REFUSED": "TURN_REFUSED | Native action declined. Check get_turn_status and get_notifications before any new request.",
        "DECISION": "A decision screen is visible. Use dismiss_popup to identify the panel without answering it.",
        "ALREADY_SENT": "The game still has an end-turn request. Check get_turn_status and recover_turn before continuing.",
        "PROCESSING": "The game is processing messages. Check get_turn_status and recover_turn before continuing.",
        "INACTIVE": "Local turn inactive. Wait for the next turn.",
        "QUEUED": "Diplomacy queue not clear. Check get_pending_diplomacy.",
        "INCOMING": "Possible incoming request. Check get_pending_diplomacy and get_pending_trades.",
        "PANEL": "Diplomacy panels are visible or unverified. Recheck get_pending_diplomacy.",
        "QUICK_DEALS": "The Quick Deals window is open. Close the window before retrying.",
        "CHANGED": "Diplomacy changed. Recheck get_pending_diplomacy and get_pending_trades.",
    }.get(reason, "Could not verify the active player and diplomacy state.")
    return f"Cannot end turn: {detail} No action submitted."


async def _after_world_popup(gs: GameState, turn: int, result: WonderResult) -> str:
    """Closing a report can advance the game or return control to us."""
    if not result.verified:
        return "Turn paused — " + result.message
    for _ in range(3):
        await asyncio.sleep(0.5)
        current = await gs.get_core_turn()
        if current is not None and current > turn:
            report = await _finish_turn(gs, turn, current, gs._last_snapshot, [])
            return report + "\n" + result.message
    if gs._pending_end_turn and await _pending_status(gs, current) in {
        "RETURNED",
        "UNITS",
    }:
        return _turn_returned(gs) + "\n" + result.message
    guidance = (
        "请先用 get_game_overview 核对回合。若仍是原回合，调用 end_turn 继续处理。未重发结算请求。"
        if simplified_chinese()
        else "Check get_game_overview first. If still on the same turn use end_turn to continue. Nothing was resent."
    )
    return f"Turn paused — {result.kind}_CLOSED | {result.message} {guidance}"


async def _pending_decision(gs: GameState, turn: int | None) -> tuple[str, str | None]:
    status = await _pending_status(gs, turn)
    if status in {"RETURNED", "UNITS"}:
        message = _turn_returned(gs)
        if status == "UNITS":
            message += "\nUNITS_NEED_ORDERS | " + (
                "仍有单位在等命令。用 get_units 核实并逐个下令，不要批量跳过。"
                if simplified_chinese()
                else "Check get_units and give individual orders before ending the turn."
            )
        return status, message
    if turn is not None:
        popup = await _world_popup(gs, turn, status)
        if popup:
            message = await _after_world_popup(gs, turn, popup)
            if not popup.verified:
                message += f"\n{status}"
            return status, message
    if status.startswith("PANEL|"):
        name = status.split("|", 1)[1]
        if name in CONGRESS_PANELS and turn is not None:
            return status, f"Turn paused — {status} | " + await congress.handle_panel(
                gs, turn, name
            )
        if name == "DiplomacyActionView" and turn is not None:
            outcome = await diplomacy_overview(gs.conn, close=True, expected_turn=turn)
            if outcome:
                return status, "Turn paused — " + outcome
        return status, f"Turn paused — {status} | {panel_guidance(status)}"
    return status, None


def _processing_message(status: str) -> str:
    prompt = (
        "保留原结算请求，未重发。请先用 get_turn_status 核实行动权，"
        "勿跳过单位、读档或重启。"
        if simplified_chinese()
        else "The outstanding request is preserved. Check get_turn_status. "
        "Do not skip units, reload or restart."
    )
    if status == "UNKNOWN":
        prompt = (
            "请用 get_turn_status 核对原结算。勿清空移动队列、重发或关闭未经确认的弹窗。"
            if simplified_chinese()
            else "Check get_turn_status. Preserve existing orders. No resubmission or unverified dismissal."
        )
    return f"Turn paused — TURN_PROCESSING | {status} | {prompt}"


@dataclass(frozen=True)
class _Preflight:
    turn: int
    session: lq.DiplomacySession | None
    expected: str
    pending: bool


@dataclass(frozen=True)
class _Baseline:
    snapshot: lq.TurnSnapshot | None
    threats: list[lq.ThreatInfo]


async def execute_end_turn(gs: GameState, *, expected_turn: int | None = None) -> str:
    """One submission at most. A pending request can only be observed."""
    if gs._run_aborted:
        return "RUN ABORTED — evaluation stopped after repeated save loads. No orders submitted."
    if (over := await _official_result(gs)) is not None:
        return over
    entry = await gs.get_core_turn()
    if entry is None:
        return await _turn_guard_message(gs, [])
    if gs._pending_end_turn and type(gs._pending_end_turn_from) is not int:
        return (
            "TURN_CHECK_REQUIRED | Pending request has no source turn. Do not resubmit."
        )
    if (transition := await _earlier_request(gs, entry, expected_turn)) is not None:
        return transition
    preflight = await _preflight(gs, entry)
    if isinstance(preflight, str):
        return preflight
    baseline = await _capture_baseline(gs, entry)
    if isinstance(baseline, str):
        return baseline
    if (
        not preflight.pending
        and (blocked := await _submit_once(gs, preflight, baseline)) is not None
    ):
        return blocked
    observed = await _wait_for_result(gs, entry)
    if isinstance(observed, str):
        return observed
    return await _finish_turn(gs, entry, observed, baseline.snapshot, baseline.threats)


async def _official_result(gs: GameState) -> str | None:
    gameover = await gs.check_game_over()
    if gameover is None:
        return None
    gs._pending_end_turn = False
    gs._pending_end_turn_from = None
    gs._last_game_over = gameover
    return nr.narrate_result(gameover, zh=simplified_chinese())


async def _earlier_request(
    gs: GameState, turn_at_entry: int, expected_turn: int | None
) -> str | None:
    pending_from = gs._pending_end_turn_from if gs._pending_end_turn else None
    if pending_from is not None and turn_at_entry > pending_from:
        # A reconnect, a manual dismissal or a delayed AI action may already
        # have advanced the turn. Finalize that turn before any new orders.
        return await _finish_turn(
            gs, pending_from, turn_at_entry, gs._last_snapshot, []
        )
    if pending_from is not None and turn_at_entry < pending_from:
        if await gs.get_core_turn() == turn_at_entry:
            gs._pending_end_turn = False
            gs._pending_end_turn_from = None
            gs._last_snapshot = None
            gs._diary_written_turn = None
            return (
                f"Turn paused — TURN_REGRESSED | {pending_from} -> {turn_at_entry}. "
                "Check get_game_overview and verify the loaded save. No action submitted."
            )
        return await _turn_changed(gs, pending_from, turn_at_entry)
    if expected_turn is not None and turn_at_entry != expected_turn:
        return await _turn_changed(gs, expected_turn, turn_at_entry)
    return None


async def _preflight(gs: GameState, turn_at_entry: int) -> _Preflight | str:
    """Read active encounters, then resolve local prompts for new requests only."""
    background = None
    expected = "CLEAR"
    sessions = await gs.get_diplomacy_sessions()
    if sessions:
        if len(sessions) != 1 or not background_candidate(sessions[0]):
            return (
                "Cannot end turn: diplomacy encounter pending.\n"
                + nr.narrate_diplomacy_sessions(sessions)
            )
        if gs._pending_end_turn:
            _, decision = await _pending_decision(gs, turn_at_entry)
            if decision:
                return decision
            return (
                "Turn paused — end turn already requested. No confirmed diplomatic "
                "choice. Check get_game_overview before resuming with end_turn."
            )
        background = sessions[0]

    # 1b. Check for incoming trade offers. Delegations use normal dialogue.
    try:
        deals = await gs.get_pending_deals()
        if deals:
            return (
                "Cannot end turn: incoming trade deal pending.\n"
                + nr.narrate_pending_deals(deals)
            )
    except BindingError:
        raise
    except Exception:
        log.debug("Pending deal check failed", exc_info=True)
        if background is not None or strict_mode():
            return await _turn_guard_message(gs, [])

    if gs._pending_end_turn:
        # LocalPlayerTurnUnready can restore the human turn while a leader
        # encounter is still open. A follow-up call must first reconcile it.
        status, decision = await _pending_decision(gs, turn_at_entry)
        if decision:
            return decision
        if not auto_recover_enabled():
            current = await _follow_pending(gs, turn_at_entry, status)
            if isinstance(current, str):
                return current
            return await _finish_turn(gs, turn_at_entry, current, gs._last_snapshot, [])
    else:
        # After a server restart the in-memory pending flag is gone. Verify
        # control before resolving any units, policies or popups, too.
        check = await gs.conn.execute_write(build_turn_probe(turn_at_entry, background))
        results = [s for s in check if s.startswith(("BACKGROUND|", "TURN_BLOCKED|"))]
        if len(results) != 1 or not results[0].startswith("BACKGROUND|"):
            return await _turn_guard_message(gs, check, turn_at_entry)
        expected = results[0].split("|", 1)[1]
        blocker = await _resolve_local_blockers(gs, turn_at_entry)
        if blocker:
            return blocker
    return _Preflight(turn_at_entry, background, expected, gs._pending_end_turn)


async def _capture_baseline(gs: GameState, turn_at_entry: int) -> _Baseline | str:
    """A cached snapshot is a comparison baseline, never proof of control."""
    if gs._last_snapshot is not None and gs._last_snapshot.turn != turn_at_entry:
        gs._last_snapshot = None
    if gs._pending_end_turn:
        snap_before = gs._last_snapshot
    else:
        try:
            snap_before = await gs._take_snapshot()
        except BindingError:
            raise
        except Exception:
            log.debug("Pre-turn snapshot failed", exc_info=True)
            snap_before = gs._last_snapshot
        if snap_before is not None and snap_before.turn != turn_at_entry:
            return await _turn_changed(gs, turn_at_entry, snap_before.turn, "snapshot")

    # Pre-turn threat scan (for fog-of-war direction tracking)
    threats_before: list[lq.ThreatInfo] = []
    try:
        pre_threat_lines = await gs.conn.execute_read(lq.build_threat_scan_query())
        threats_before = lq.parse_threat_scan_response(pre_threat_lines)
    except BindingError:
        raise
    except Exception:
        log.debug("Pre-turn threat scan failed", exc_info=True)
    return _Baseline(snap_before, threats_before)


async def _submit_once(
    gs: GameState, plan: _Preflight, baseline: _Baseline
) -> str | None:
    """Reserve before writing. Only an explicit, unambiguous refusal releases it."""
    if plan.pending or gs._pending_end_turn or gs._unreported_advance is not None:
        return (
            "TURN_CHECK_REQUIRED | Outstanding request. No additional order submitted."
        )
    live = await gs.get_core_turn()
    if live is None:
        return "Cannot end turn — TURN_UNCONFIRMED | Check get_game_overview. No action submitted."
    if live != plan.turn:
        return await _turn_changed(gs, plan.turn, live)
    command = build_checked_end_turn(plan.turn, plan.session, plan.expected)
    gs._last_snapshot = baseline.snapshot
    gs.begin_turn_request(plan.turn)
    reply = await gs.conn.execute_write(command)
    receipts = [
        line for line in reply if line.startswith(("OK:", "ERR:", "TURN_BLOCKED|"))
    ]
    gs._turn_acknowledged = receipts == ["OK:TURN_ENDED"]
    if gs._turn_acknowledged:
        return None
    if len(receipts) == 1 and re.fullmatch(r"TURN_BLOCKED\|[A-Z_]+", receipts[0]):
        gs._pending_end_turn = False
        gs._pending_end_turn_from = None
        return await _turn_guard_message(gs, receipts, plan.turn)
    return "TURN_CHECK_REQUIRED | Ambiguous submission receipt. Check get_turn_status. Do not resubmit."


async def _follow_pending(gs: GameState, turn: int, status: str) -> int | str:
    """Give late AI processing time without driving the UI or changing orders."""
    delays = (0.0, 0.4, 0.8, 1.2, 1.6) if status == "UNKNOWN" else (0.0,)
    for delay in delays:
        if delay:
            await asyncio.sleep(delay)
        current = await gs.get_core_turn()
        if current is not None and current > turn:
            return current
        if current is not None and current < turn:
            break
    if status != "UNKNOWN" and (current is None or current == turn):
        return _processing_message(status)
    # Only one final InGame sample, paired with a fresh simulation turn.
    # A single local sample never clears a request or authorizes a resend.
    try:
        reading = await inspect_turn(gs)
    except (OSError, EOFError, LuaError):
        return f"{_processing_message(status)} | GameCore={current}, InGame=unavailable, MCP={request_state(gs)}"
    if reading.core is not None and reading.core > turn:
        return reading.core
    if (
        reading.native == "UNKNOWN"
        and reading.core == turn
        and reading.ui in (None, turn)
    ):
        return f"{_processing_message(status)} | {reading.details}"
    return await describe_turn_status(gs, reading)


async def _wait_for_result(gs: GameState, turn: int) -> int | str:
    """Only poll GameCore during initial AI processing. Never issue an action."""
    for _ in range(8):
        await asyncio.sleep(0.5)
        current = await gs.get_core_turn()
        if current is not None and current > turn:
            return current
    if current is not None and current < turn:
        return await _turn_changed(gs, turn, current)
    if (result := await _official_result(gs)) is not None:
        return result
    if current == turn:
        for handler in (handle_natural_wonder, handle_natural_disaster):
            popup = await handler(gs.conn, turn)
            if popup:
                return await _after_world_popup(gs, turn, popup)
    if not strict_mode() and auto_recover_enabled():
        return await _wait_for_evaluation(gs, turn)
    message, observed = await _check_mid_turn_diplomacy(gs, turn)
    if message is not None:
        return message
    if observed is not None and observed > turn:
        return observed
    status, decision = await _pending_decision(gs, current)
    if decision:
        return decision
    return await _follow_pending(gs, turn, status)


# Preserve the upstream batch runner's backoff. Interactive clients exit
# after the first bounded wait and leave a receipt available to recover_turn.
_EVALUATION_DELAYS = (2, 2, 3, 3, 5, 5) + (10,) * 6 + (15,) * 4 + (20,) * 4 + (30,) * 11


async def _wait_for_evaluation(gs: GameState, turn: int) -> int | str:
    elapsed = 4
    checked = False
    for delay in _EVALUATION_DELAYS:
        await asyncio.sleep(delay)
        elapsed += delay
        current = await gs.get_core_turn()
        if current is not None and current > turn:
            return current
        if current is not None and current < turn:
            return await _turn_changed(gs, turn, current)
        if delay >= 10 and (result := await _official_result(gs)) is not None:
            return result
        if not checked and elapsed >= 45:
            checked = True
            message, next_turn = await _check_mid_turn_diplomacy(gs, turn)
            if message:
                return message
            if next_turn is not None and next_turn > turn:
                return next_turn
            _, decision = await _pending_decision(gs, current)
            if decision:
                return decision

    # A final read after the wait can detect a new choice. Do not use a
    # timeout to authorize a restart over a live decision or an unknown turn.
    message, next_turn = await _check_mid_turn_diplomacy(gs, turn)
    if message:
        return message
    if next_turn is not None and next_turn > turn:
        return next_turn
    current = await gs.get_core_turn()
    if current is not None and current > turn:
        return current
    status, decision = await _pending_decision(gs, current)
    if decision:
        return decision
    if current != turn or status not in {"INACTIVE", "IN_FLIGHT", "BUSY"}:
        return _processing_message(status)
    if (result := await _official_result(gs)) is not None:
        return result
    from civ_mcp.autosave import get_autosave_for_turn

    return (
        f"HANG:{turn}:{get_autosave_for_turn(turn)}|AI turn processing did not finish."
    )


async def _finish_turn(
    gs: GameState,
    turn_before: int,
    turn_after: int,
    snap_before: lq.TurnSnapshot | None,
    threats_before: list[lq.ThreatInfo],
) -> str:
    """Finalize exactly the observed advance, without submitting an action."""
    # GameCore can move on before InGame finishes playing an event. A save
    # or snapshot taken during that gap can still belong to the old turn.
    note = ""
    if gs._pending_end_turn and turn_after > turn_before:
        ui_turn, panel = await _turn_screen(gs)
        if ui_turn in (turn_before, turn_after):
            popup = await _world_popup(gs, ui_turn, panel)
            if popup:
                if not popup.verified:
                    return "Turn paused — " + popup.message
                note = "\n" + popup.message
        if ui_turn != turn_after:
            await asyncio.sleep(0.5)
            ui_turn, panel = await _turn_screen(gs)
            if ui_turn != turn_after and await gs.check_game_over() is None:
                guidance = (
                    "界面和引擎尚未同步，保留原请求。先查 get_game_overview。"
                    "若仍未同步，请用户确认画面，不要循环提交。"
                    if simplified_chinese()
                    else "UI and engine are out of sync. Check get_game_overview. "
                    "If still out of sync, ask the player to check the screen. Do not resubmit."
                )
                return (
                    f"Turn paused — TURN_PROCESSING | GameCore={turn_after}, "
                    f"InGame={ui_turn}, screen={panel} | {guidance}{note}"
                )
        if ui_turn == turn_after and panel.startswith("PANEL|") and not note:
            note = "\n" + panel + " | " + panel_guidance(panel)
    report = await _report_advance(
        gs, turn_before, turn_after, snap_before, threats_before
    )
    return report if "GAME OVER" in report else report + note


async def _report_advance(
    gs: GameState,
    turn_before: int,
    turn_after: int,
    snap_before: lq.TurnSnapshot | None,
    threats_before: list[lq.ThreatInfo],
) -> str:
    # Keep a receipt through snapshot capture, autosave and logging. If the
    # client cancels during reporting, a retry must not end the next turn.
    gs._unreported_advance = (turn_before, turn_after)
    gs._pending_end_turn = False
    gs._pending_end_turn_from = None
    gs._last_snapshot = None
    if snap_before is not None and snap_before.turn != turn_before:
        snap_before = None

    if gs._high_water_turn and turn_after < gs._high_water_turn - 1:
        return (
            f"TURN_REGRESSED | {gs._high_water_turn} -> {turn_after}. "
            "Verify the loaded game before issuing any orders."
        )
    if turn_after > gs._high_water_turn:
        gs._advisor_calls_this_turn = 0
        gs._high_water_turn = turn_after

    if (over := await _official_result(gs)) is not None:
        return f"Turn {turn_before} -> {turn_after}\n{over}"

    # Take post-turn snapshot and diff
    snap_after = None
    try:
        snap_after = await gs._take_snapshot()
        if snap_after is not None and snap_after.turn != turn_after:
            log.warning("Ignoring T%s snapshot for T%s", snap_after.turn, turn_after)
            snap_after = None
        gs._last_snapshot = snap_after
    except BindingError:
        raise
    except Exception:
        log.warning("Post-turn snapshot failed — events will be limited", exc_info=True)

    # MCP per-turn autosave — fire-and-forget after successful turn advance.
    # On Linux (Aspyr port), Network.SaveGame silently fails for custom names.
    # We rely on the game's own AutoSave_NNNN instead.
    from .autosave import get_autosave_for_turn, saves_work_on_this_platform

    if turn_after is not None and saves_work_on_this_platform():
        try:
            result = await save_game(gs.conn, get_autosave_for_turn(turn_after))
            if result.startswith("Saved:"):
                cleanup_old_autosaves(keep=8)
            else:
                log.warning("MCP autosave skipped for T%s: %s", turn_after, result)
        except BindingError:
            raise
        except Exception:
            log.debug("MCP autosave failed for T%s", turn_after, exc_info=True)

    events: list[lq.TurnEvent] = []
    if snap_before and snap_after:
        events = gs._diff_snapshots(snap_before, snap_after)

    # Query active notifications
    notifications: list[lq.GameNotification] = []
    try:
        notif_lines = await gs.conn.execute_write(lq.build_notifications_query())
        notifications = lq.parse_notifications_response(notif_lines)
    except BindingError:
        raise
    except Exception:
        log.debug("Notification query failed", exc_info=True)

    # Check for pending trade deals (AI may propose during their turn)
    try:
        deals = await gs.get_pending_deals()
        if deals:
            events.append(
                lq.TurnEvent(
                    priority=2,
                    category="diplomacy",
                    message=nr.narrate_pending_deals(deals),
                )
            )
    except BindingError:
        raise
    except Exception:
        log.debug("Trade deal check failed", exc_info=True)

    # Threat scan — check for hostile units near cities
    threats: list[lq.ThreatInfo] = []
    try:
        threat_lines = await gs.conn.execute_read(lq.build_threat_scan_query())
        threats = lq.parse_threat_scan_response(threat_lines)
        for t in threats:
            rs_str = f" RS:{t.ranged_strength}" if t.ranged_strength > 0 else ""
            events.append(
                lq.TurnEvent(
                    priority=2,
                    category="unit",
                    message=f"THREAT: {t.owner_name} {t.unit_type} CS:{t.combat_strength}{rs_str} HP:{t.hp}/{t.max_hp} spotted {t.distance} tiles away at ({t.x},{t.y})",
                )
            )
    except BindingError:
        raise
    except Exception:
        log.debug("Threat scan failed", exc_info=True)

    # Fog-of-war direction tracking — diff pre/post threats
    if threats_before:
        try:
            disappeared, _, _ = lq.diff_threats(threats_before, threats)
            if disappeared:
                positions = [(t.x, t.y) for t in disappeared]
                fog_lines = await gs.conn.execute_read(
                    lq.build_fog_neighbor_query(positions)
                )
                fog_dirs = lq.parse_fog_neighbor_response(fog_lines)
                for t in disappeared:
                    dirs = fog_dirs.get((t.x, t.y), [])
                    if dirs:
                        dir_str = "/".join(dirs)
                        msg = (
                            f"LOST CONTACT: {t.owner_name} {t.unit_type} "
                            f"HP:{t.hp}/{t.max_hp} last seen at ({t.x},{t.y}) "
                            f"— likely moved {dir_str} into fog"
                        )
                    else:
                        msg = (
                            f"VANISHED: {t.owner_name} {t.unit_type} "
                            f"HP:{t.hp}/{t.max_hp} last at ({t.x},{t.y}) "
                            f"— no adjacent fog (killed or garrisoned?)"
                        )
                    events.append(
                        lq.TurnEvent(priority=1, category="unit", message=msg)
                    )
        except BindingError:
            raise
        except Exception:
            log.debug("Fog direction tracking failed", exc_info=True)

    events.sort(key=lambda e: e.priority)

    # Victory proximity check (every turn — lightweight)
    try:
        victory_events = await _check_victory_proximity(gs)
        events.extend(victory_events)
    except BindingError:
        raise
    except Exception:
        log.warning("Victory proximity check failed", exc_info=True)

    # Every 10 turns: full victory progress snapshot
    if turn_after is not None and turn_after % 10 == 0:
        try:
            vp = await gs.get_victory_progress()
            summary = nr.narrate_victory_progress(vp)
            events.append(
                lq.TurnEvent(
                    priority=3,
                    category="victory",
                    message=f"10-TURN VICTORY SNAPSHOT (T{turn_after}):\n{summary}",
                )
            )
        except BindingError:
            raise
        except Exception:
            log.debug("10-turn victory check failed", exc_info=True)

    # Growth alerts from post-turn city state
    if snap_after:
        for cs in snap_after.cities.values():
            if cs.food_surplus < 0:
                events.append(
                    lq.TurnEvent(
                        priority=1,
                        category="city",
                        message=f"STARVING: {cs.name} ({cs.food_surplus:+.1f} food/t) — will lose population!",
                    )
                )
            elif cs.food_surplus == 0 and cs.turns_to_grow <= 0:
                events.append(
                    lq.TurnEvent(
                        priority=2,
                        category="city",
                        message=f"STAGNANT: {cs.name} (0 food surplus) — needs farm, granary, or trade route",
                    )
                )
            elif cs.turns_to_grow > 15:
                events.append(
                    lq.TurnEvent(
                        priority=3,
                        category="city",
                        message=f"SLOW GROWTH: {cs.name} ({cs.turns_to_grow}t to next pop, {cs.food_surplus:+.1f}/t)",
                    )
                )

    # Empire-wide warnings (scoreboard, idle trade, loyalty, military, gold)
    game_score = None
    try:
        warning_events, game_score = await _check_empire_warnings(gs, snap_after)
        events.extend(warning_events)
    except BindingError:
        raise
    except Exception:
        log.debug("Empire warnings failed", exc_info=True)

    # Save scumming detection
    try:
        scum_events, hard_stop = _check_save_scumming(gs)
        events.extend(scum_events)
        if hard_stop:
            gs._run_aborted = True
    except BindingError:
        raise
    except Exception:
        log.debug("Save scumming check failed", exc_info=True)

    events.sort(key=lambda e: e.priority)
    return gs._build_turn_report(
        turn_before,
        turn_after,
        events,
        notifications,
        stockpiles=snap_after.stockpiles if snap_after else None,
        score=game_score,
    )
