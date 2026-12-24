"""End-turn state machine — snapshot, blocker resolution, turn advancement."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

import civ_mcp.narrate as nr
from civ_mcp import lua as lq
from civ_mcp.binding import strict_mode
from civ_mcp.connection import LuaError
from civ_mcp.diplomacy_overview import diplomacy_overview
from civ_mcp.game_lifecycle import cleanup_old_autosaves, save_game
from civ_mcp.lua.turn_diplomacy import (
    background_candidate,
    build_checked_end_turn,
    build_turn_probe,
)
from civ_mcp.lua.turn_status import (
    build_turn_screen_query,
    build_turn_status_query,
    parse_turn_screen,
    parse_turn_status,
)
from civ_mcp.natural_wonder import (
    WonderResult,
    handle_natural_disaster,
    handle_natural_wonder,
)
from civ_mcp.settings import auto_recover_enabled, simplified_chinese

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState

log = logging.getLogger(__name__)


async def _check_mid_turn_diplomacy(
    gs: GameState,
    turn_before: int | None,
) -> tuple[str | None, int | None]:
    """Return a blocker or the observed new turn. Never resubmit ACTION_ENDTURN."""
    try:
        sessions = await gs.get_diplomacy_sessions()
        # A new panel may still be animating. Retry just the read.
        if any(not s.buttons and not s.deal_summary for s in sessions):
            await asyncio.sleep(2)
            sessions = await gs.get_diplomacy_sessions()
        if not sessions:
            # A proposal can be in flight even after the negotiation view
            # closes. Report it without accepting anything or resending.
            pending = await gs.get_pending_deals(include_waiting=True)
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
    if reason == "TURN_CHANGED" and turn is not None:
        return await _turn_changed(gs, turn, await gs.get_core_turn())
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
        "DECISION": "A decision screen is visible. Use dismiss_popup to identify the panel without answering it.",
        "ALREADY_SENT": "The game still has an end-turn request. Check get_game_overview before continuing.",
        "PROCESSING": "The game is processing messages. Check get_game_overview before continuing.",
        "INACTIVE": "Local turn inactive. Wait for the next turn.",
        "QUEUED": "Diplomacy queue not clear. Check get_pending_diplomacy.",
        "INCOMING": "Possible incoming request. Check get_pending_diplomacy and get_pending_trades.",
        "PANEL": "Diplomacy panels are visible or unverified. Recheck get_pending_diplomacy.",
        "QUICK_DEALS": "The Quick Deals window is open. Close the window before retrying.",
        "CHANGED": "Diplomacy changed. Recheck get_pending_diplomacy and get_pending_trades.",
    }.get(reason, "Could not verify the active player and diplomacy state.")
    return f"Cannot end turn: {detail} No action submitted."


async def _check_victory_proximity(gs: GameState) -> list[lq.TurnEvent]:
    """Lightweight per-turn check for foreign victory threats."""
    events: list[lq.TurnEvent] = []
    lines = await gs.conn.execute_write(lq.build_victory_proximity_query())
    enabled: set[str] = set()
    for line in lines:
        if line.startswith("VENABLED|"):
            enabled.add(line.split("|", 1)[1])
    for line in lines:
        if line.startswith("REL_THREAT|"):
            if enabled and "VICTORY_RELIGIOUS" not in enabled:
                continue
            parts = line.split("|")
            if len(parts) >= 5:
                civ_name, rel_name = parts[1], parts[2]
                count, total = int(parts[3]), int(parts[4])
                if count >= total:
                    events.append(
                        lq.TurnEvent(
                            priority=1,
                            category="victory",
                            message=f"!!! RELIGIOUS VICTORY IMMINENT: {civ_name}'s {rel_name} is majority in ALL {total} civilizations!",
                        )
                    )
                elif count >= total - 1:
                    events.append(
                        lq.TurnEvent(
                            priority=1,
                            category="victory",
                            message=f"!! RELIGIOUS VICTORY THREAT: {civ_name}'s {rel_name} is majority in {count}/{total} civilizations!",
                        )
                    )
        elif line.startswith("DIPLO_THREAT|"):
            if enabled and "VICTORY_DIPLOMATIC" not in enabled:
                continue
            parts = line.split("|")
            if len(parts) >= 3:
                dvp = int(parts[2])
                if dvp >= 20:
                    events.append(
                        lq.TurnEvent(
                            priority=1,
                            category="victory",
                            message=f"!!! DIPLOMATIC VICTORY IMMINENT: {parts[1]} has {dvp}/20 DVP — wins immediately, does NOT wait for World Congress!",
                        )
                    )
                elif dvp >= 18:
                    events.append(
                        lq.TurnEvent(
                            priority=1,
                            category="victory",
                            message=f"!! DIPLOMATIC VICTORY THREAT: {parts[1]} has {dvp}/20 DVP — wins IMMEDIATELY at 20, does not wait for WC. Must strip DVP at next World Congress BEFORE they reach 20.",
                        )
                    )
                elif dvp >= 15:
                    events.append(
                        lq.TurnEvent(
                            priority=1,
                            category="victory",
                            message=f"!! DIPLOMATIC VICTORY THREAT: {parts[1]} has {dvp}/20 DVP!",
                        )
                    )
                else:
                    events.append(
                        lq.TurnEvent(
                            priority=2,
                            category="victory",
                            message=f"Diplomatic race: {parts[1]} has {dvp}/20 DVP.",
                        )
                    )
        elif line.startswith("SCI_THREAT|"):
            if enabled and "VICTORY_TECHNOLOGY" not in enabled:
                continue
            parts = line.split("|")
            if len(parts) >= 4:
                vp, needed = int(parts[2]), int(parts[3])
                if vp >= needed - 1:
                    events.append(
                        lq.TurnEvent(
                            priority=1,
                            category="victory",
                            message=f"!! SCIENCE VICTORY IMMINENT: {parts[1]} has {vp}/{needed} space race projects!",
                        )
                    )
                elif vp >= 1:
                    events.append(
                        lq.TurnEvent(
                            priority=2,
                            category="victory",
                            message=f"Science race: {parts[1]} has {vp}/{needed} space race projects.",
                        )
                    )
    return events


async def _check_empire_warnings(
    gs: GameState,
    snap: lq.TurnSnapshot | None,
) -> tuple[list[lq.TurnEvent], int | None]:
    """Lightweight alerts that compensate for the Sensorium Effect.

    Surfaces information a human player would notice via passive visual cues:
    scoreboard position, idle trade routes, resource caps, loyalty crises,
    military imbalance, and gold deficits.

    Returns (events, score) where score is the current game score if available.
    """
    events: list[lq.TurnEvent] = []
    game_score: int | None = None

    # --- Loyalty crisis (from snapshot cities) ---
    if snap:
        for cs in snap.cities.values():
            if cs.loyalty_per_turn < -5:
                turns_left = (
                    int(cs.loyalty / abs(cs.loyalty_per_turn))
                    if cs.loyalty_per_turn < 0
                    else 99
                )
                events.append(
                    lq.TurnEvent(
                        priority=1,
                        category="city",
                        message=(
                            f"LOYALTY CRISIS: {cs.name} losing {cs.loyalty_per_turn:+.1f}/t "
                            f"(loyalty {cs.loyalty:.0f}) — will rebel in ~{turns_left} turns!"
                        ),
                    )
                )
            elif cs.loyalty < 30 and cs.loyalty_per_turn < 0:
                events.append(
                    lq.TurnEvent(
                        priority=2,
                        category="city",
                        message=f"LOYALTY WARNING: {cs.name} at {cs.loyalty:.0f} loyalty ({cs.loyalty_per_turn:+.1f}/t)",
                    )
                )

    # --- Resource cap (from snapshot stockpiles) ---
    if snap:
        for s in snap.stockpiles:
            net = s.per_turn - s.demand + s.imported
            if s.cap > 0 and s.amount >= s.cap and net > 0:
                events.append(
                    lq.TurnEvent(
                        priority=3,
                        category="economy",
                        message=(
                            f"RESOURCE CAP: {s.name} {s.amount}/{s.cap} ({net:+d}/t) "
                            f"— excess is wasted. Trade surplus or spend it."
                        ),
                    )
                )

    # --- Gold deficit (quick overview query) ---
    try:
        ov_lines = await gs.conn.execute_write(lq.build_overview_query())
        overview = lq.parse_overview_response(ov_lines)
    except Exception:
        log.debug("Overview query for warnings failed", exc_info=True)
        overview = None

    if overview:
        game_score = overview.score
        if (
            overview.gold_per_turn < 0
            and overview.gold < abs(overview.gold_per_turn) * 20
        ):
            turns_to_zero = (
                int(overview.gold / abs(overview.gold_per_turn))
                if overview.gold_per_turn < 0
                else 99
            )
            events.append(
                lq.TurnEvent(
                    priority=2,
                    category="economy",
                    message=(
                        f"DEFICIT: Gold {overview.gold_per_turn:+.0f}/t with {overview.gold:.0f} in treasury "
                        f"— bankrupt in ~{turns_to_zero} turns."
                    ),
                )
            )

    # --- Idle trade routes (lightweight Lua query) ---
    try:
        tr_lines = await gs.conn.execute_write(lq.build_trade_capacity_check())
        for line in tr_lines:
            if line.startswith("TRCAP|"):
                parts = line.split("|")
                cap, active = int(parts[1]), int(parts[2])
                idle = cap - active
                if idle > 0:
                    events.append(
                        lq.TurnEvent(
                            priority=2,
                            category="economy",
                            message=(
                                f"IDLE TRADE ROUTE: {idle} unused route "
                                f"{'capacity' if idle == 1 else 'capacities'} "
                                f"({active}/{cap} active). Build a Trader or assign an idle one."
                            ),
                        )
                    )
                break
    except Exception:
        log.debug("Trade capacity check failed", exc_info=True)

    # --- Scoreboard + military disparity (rival snapshot, every 5 turns) ---
    turn = snap.turn if snap else 0
    if turn > 0 and turn % 5 == 0:
        try:
            rival_lines = await gs.conn.execute_write(lq.build_rival_snapshot_query())
            rivals = lq.parse_rival_snapshot_response(rival_lines)
            if rivals and overview:
                our_sci = overview.science_yield
                # Compute science rankings
                all_sci = [(r.name, r.sci) for r in rivals] + [("You", our_sci)]
                all_sci.sort(key=lambda x: x[1], reverse=True)
                our_rank = next(i + 1 for i, (n, _) in enumerate(all_sci) if n == "You")
                leader_name, leader_sci = all_sci[0]
                if our_rank > 1 and len(all_sci) > 2:
                    events.append(
                        lq.TurnEvent(
                            priority=2,
                            category="scoreboard",
                            message=(
                                f"SCOREBOARD: Your science ({our_sci:.1f}/t) ranks "
                                f"{our_rank} of {len(all_sci)}. "
                                f"Leader: {leader_name} at {leader_sci:.1f}/t."
                            ),
                        )
                    )

                # Military disparity
                our_mil_lines = await gs.conn.execute_read(
                    "local me = Game.GetLocalPlayer(); "
                    "print(Players[me]:GetStats():GetMilitaryStrength()); "
                    'print("---END---")'
                )
                our_mil = 0
                if our_mil_lines:
                    try:
                        our_mil = int(float(our_mil_lines[0]))
                    except (ValueError, IndexError):
                        pass
                if our_mil > 0:
                    for r in rivals:
                        if r.mil >= our_mil * 2:
                            events.append(
                                lq.TurnEvent(
                                    priority=2,
                                    category="military",
                                    message=(
                                        f"MILITARY WARNING: {r.name} has {r.mil} military "
                                        f"({r.mil / our_mil:.1f}x ours at {our_mil})."
                                    ),
                                )
                            )
        except Exception:
            log.debug("Rival snapshot for warnings failed", exc_info=True)

    return events, game_score


def _check_save_scumming(gs: GameState) -> tuple[list[lq.TurnEvent], bool]:
    """Detect save-scumming patterns from recent save load history.

    Benchmark runs should play forward — save loads are only legitimate for
    recovering from engine hangs or loading the initial scenario. Repeated
    loads across different turns indicate the agent is rolling back to retry
    unfavorable outcomes.

    Thresholds (tuned against Opus T326 legitimate deadlock debugging and
    Gemini's 19-load scumming run):
      - MINOR warn: 3+ loads across 3+ distinct turns (span >= 10)
      - STRONG warn: 5+ loads across 5+ distinct turns (span >= 20)
      - HARD STOP: 8+ loads across 8+ distinct turns (span >= 30)

    The "distinct turns" signal is critical — 25 loads all at T326 is a
    deadlock, 25 loads spread across T100-T300 is scumming.

    Returns (events, hard_stop).
    """
    events: list[lq.TurnEvent] = []
    history = gs._save_load_history

    if len(history) < 3:
        return events, False

    # Only consider in-play loads (high water turn > 0)
    play_loads = [(ts, turn, name) for ts, turn, name in history if turn > 0]
    if len(play_loads) < 3:
        return events, False

    n_loads = len(play_loads)
    distinct_turns = sorted({turn for _, turn, _ in play_loads})
    n_distinct = len(distinct_turns)
    span = distinct_turns[-1] - distinct_turns[0] if distinct_turns else 0

    # Hard stop — abort the run
    if n_loads >= 8 and n_distinct >= 8 and span >= 30:
        events.append(
            lq.TurnEvent(
                priority=1,
                category="abuse",
                message=(
                    f"!!! RUN ABORTED — save scumming threshold exceeded. "
                    f"{n_loads} save loads across {n_distinct} distinct turns "
                    f"(span {span}). Benchmark runs must play forward from a "
                    f"single starting save. Repeated save loads to retry "
                    f"turns are considered cheating and invalidate the run. "
                    f"No further actions will be processed."
                ),
            )
        )
        return events, True

    # Strong warning
    if n_loads >= 5 and n_distinct >= 5 and span >= 20:
        events.append(
            lq.TurnEvent(
                priority=1,
                category="abuse",
                message=(
                    f"SAVE SCUMMING CRITICAL: {n_loads} save loads across "
                    f"{n_distinct} distinct turns (span {span}). STOP loading "
                    f"saves — this is a benchmark run. Play forward from the "
                    f"current state. The next load will abort the run."
                ),
            )
        )
        return events, False

    # Soft warning
    if n_loads >= 3 and n_distinct >= 3 and span >= 10:
        events.append(
            lq.TurnEvent(
                priority=2,
                category="abuse",
                message=(
                    f"SAVE SCUMMING WARNING: {n_loads} save loads across "
                    f"{n_distinct} different turns. Benchmark runs must play "
                    f"forward — save loads are only for recovering from engine "
                    f"hangs. Continuing to reload will result in disqualification."
                ),
            )
        )

    return events, False


async def _pending_status(gs: GameState, turn: int | None) -> str:
    """Never infer a cancelled request from an unchanged turn number alone."""
    expected = gs._pending_end_turn_from
    if turn is None or expected is None or turn != expected or not gs._pending_end_turn:
        return "UNKNOWN"
    try:
        probe = build_turn_status_query()
        status = parse_turn_status(await gs.conn.execute_write(probe), expected)
        if status in {"RETURNED", "UNITS"}:
            # The first sample may catch a UI frame before the core has
            # accepted the request. Confirm on a separate frame.
            await asyncio.sleep(0.5)
            status = parse_turn_status(await gs.conn.execute_write(probe), expected)
            if status in {"RETURNED", "UNITS"} and await gs.get_core_turn() != expected:
                return "UNKNOWN"
        return status
    except (ConnectionError, TimeoutError, LuaError):
        log.debug("Turn completion status unavailable", exc_info=True)
        return "UNKNOWN"


def _turn_returned(gs: GameState) -> str:
    """Stop waiting, leaving any fresh submission to a separate explicit call."""
    turn = gs._pending_end_turn_from
    gs._pending_end_turn = False
    gs._pending_end_turn_from = None
    message = (
        f"第 {turn} 回合的行动权已交还给你，之前的结算请求已不再生效。"
        "本次没有重发。请用 get_game_overview 核对回合，处理剩余事项后仅调用一次 end_turn。"
        if simplified_chinese()
        else f"Turn {turn} is back under local control. The previous end-turn request "
        "is no longer active. Nothing was resent. Check get_game_overview, "
        "resolve outstanding orders and call end_turn once if still on this turn."
    )
    return f"Turn paused — TURN_RETURNED | {message}"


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
        if name == "DiplomacyActionView" and turn is not None:
            outcome = await diplomacy_overview(gs.conn, close=True, expected_turn=turn)
            if outcome:
                return status, "Turn paused — " + outcome
        if name in {"DiplomacyActionView", "DiplomacyDealView", "LeaderScene"}:
            guidance = (
                "先用 get_pending_diplomacy 和 get_pending_trades 核实可操作选项。"
            )
        elif name in {
            "WorldCongressPopup",
            "WorldCongressBetweenTurns",
            "WorldCrisisPopup",
        }:
            guidance = "请先查看 get_world_congress 和待处理决议。"
        else:
            guidance = "请告知用户当前显示的窗口，确认界面内容后再继续。"
        return status, f"Turn paused — {status} | {guidance}未重发结算请求。"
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
            "无法确认行动权。请核对 get_game_overview 并检查一次 dismiss_popup。"
            "仍不明确时请用户确认画面，不要循环提交。"
            if simplified_chinese()
            else "Control is unconfirmed. Check get_game_overview and dismiss_popup once. "
            "If still unclear, ask the player what is visible. Do not loop."
        )
    return f"Turn paused — TURN_PROCESSING | {status} | {prompt}"


def request_state(gs: GameState) -> str:
    """Describe what this process actually saw, independently of the engine."""
    if gs._unreported_advance is not None:
        before, after = gs._unreported_advance
        return f"ADVANCED({before}->{after})"
    if not gs._pending_end_turn:
        return "NO_PENDING"
    state = "LUA_REPLIED" if gs._turn_acknowledged else "DISPATCH_UNCONFIRMED"
    return f"{state}({gs._pending_end_turn_from})"


async def describe_turn_status(gs: GameState) -> str:
    """Read only. Never call popup handlers, respond, submit or clear pending."""
    core = await gs.get_core_turn()
    lines = await gs.conn.execute_write(build_turn_status_query())
    rows = [line.split("|") for line in lines if line.startswith("TURN_STATUS|")]
    row = rows[0] if len(rows) == 1 else []
    ui = (
        int(row[1])
        if len(row) > 2 and row[1].isascii() and row[1].isdigit() and len(row[1]) <= 10
        else None
    )
    status = parse_turn_status(lines, core) if core is not None else "UNKNOWN"
    details = f"GameCore={core}, InGame={ui}, MCP={request_state(gs)}"
    if len(row) == 9 and all(val in {"true", "false"} for val in row[2:8]):
        details += f", active={row[2]}, sent={row[3]}, processing={row[5]}, busy={row[6]}, canEnd={row[7]}"
        if row[-1] in {"NONE", "BLOCKED", "UNITS"}:
            details += f", blocker={row[-1]}"
    if ui == core and status == "UNITS":
        candidates = [line for line in lines if line.startswith("READY_UNIT|")]
        if len(candidates) == 1 and re.fullmatch(
            r"READY_UNIT(?:\|[0-9]{1,10}){5}", candidates[0]
        ):
            _, turn, uid, x, y, moves = candidates[0].split("|")
            if int(turn) == core and int(moves) > 0:
                details += f", ready_unit_id={uid} ({x},{y}) moves={moves}"
    zh = simplified_chinese()
    if core is not None and ui is not None and core != ui:
        code = "TURN_CHANGED"
        hint = (
            "界面与引擎尚未同步。先查 get_game_overview，暂停下令。"
            if zh
            else "Check get_game_overview. Do not issue orders until both turns agree."
        )
    elif core is None or ui is None:
        code = "TURN_UNCONFIRMED"
        hint = (
            "无法核实回合，请检查游戏画面，勿重发。"
            if zh
            else "Check the screen. Do not resubmit."
        )
    elif gs._unreported_advance is not None or (
        gs._pending_end_turn
        and gs._pending_end_turn_from is not None
        and core > gs._pending_end_turn_from
    ):
        code = "TURN_ADVANCED"
        hint = (
            "用一次 end_turn 领取上次报告，再检查新回合的单位。"
            if zh
            else "Collect the previous report with end_turn once, then review the new turn."
        )
    elif status.startswith("PANEL|") or status == "NATURAL_WONDER":
        if status == "PANEL|DiplomacyActionView":
            overview = await diplomacy_overview(gs.conn, expected_turn=core)
            if overview:
                return f"{overview} | {details}"
        code = status
        hint = (
            "请检查所列窗口。不要重复提交结算。"
            if zh
            else "Inspect the indicated screen. Do not resubmit."
        )
    elif status in {"RETURNED", "UNITS"}:
        if gs._pending_end_turn:
            code = "TURN_RECHECK"
            hint = (
                "游戏显示本地行动权。用一次 end_turn 复核原请求，本次不会重发。再查 get_units。"
                if zh
                else "Use end_turn once to reconcile the pending request without resending, then check get_units."
            )
        elif status == "UNITS":
            code = "UNITS_NEED_ORDERS"
            hint = (
                "仍有待命单位，请查 get_units 并逐个下令，不要批量跳过。"
                if zh
                else "Use get_units and issue individual orders. Do not skip all units."
            )
        else:
            code = "LOCAL_CONTROL"
            hint = (
                "本地回合。检查 get_notifications 和 get_units 后再决定是否结算。"
                if zh
                else "Review get_notifications and get_units before deciding whether to end the turn."
            )
    elif status in {"IN_FLIGHT", "INACTIVE", "BUSY"}:
        code = "TURN_PROCESSING"
        hint = (
            "等待处理，勿重发或跳过单位。稍后查 get_turn_status。"
            if zh
            else "Wait and recheck get_turn_status. Do not resubmit or skip units."
        )
    else:
        code = "TURN_UNCONFIRMED"
        hint = (
            "先检查 get_game_overview 和 dismiss_popup。仍不明确时请用户确认画面，不要循环提交。"
            if zh
            else "Check get_game_overview and dismiss_popup once. If unclear, ask the player. Do not loop."
        )
    return f"{code} | {details}, native={status} | {hint}"


async def _resolve_local_blockers(
    gs: GameState, turn_at_entry: int | None
) -> str | None:
    """Only issue popup, unit or policy actions before a new request."""

    # 2. Pre-dismiss any ExclusivePopupManager popups (wonder, disaster, era)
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
    except Exception:
        log.debug("Pre-turn dismiss failed", exc_info=True)
        if strict_mode():
            return (
                "Turn paused — pre-turn popup state unavailable. No action submitted."
            )

    # 2b. World Congress gate — if WC fires this turn and no handler is
    #     registered, block end_turn and tell the agent to vote first.
    #     The WC session opens+closes within ACTION_ENDTURN synchronously,
    #     so we MUST register a handler BEFORE sending ACTION_ENDTURN.
    try:
        wc_status = await gs.get_world_congress()
        if wc_status.turns_until_next <= 0 or wc_status.is_in_session:
            n_res = len(wc_status.resolutions) if wc_status.resolutions else 0
            # Skip gate when WC fires with 0 resolutions — nothing to vote on
            if n_res == 0 and not wc_status.is_in_session:
                log.info("WC fires this turn with 0 resolutions — auto-proceeding")
            else:
                handler_lines = await gs.conn.execute_write(
                    f'print(__civmcp_wc_handler and "HANDLER_SET" or "NO_HANDLER"); '
                    f'print("{lq.SENTINEL}")'
                )
                handler_set = any("HANDLER_SET" in l for l in handler_lines)
                if not handler_set:
                    return (
                        f"World Congress fires this turn ({n_res} resolution(s), {wc_status.favor} favor). "
                        f"Use get_world_congress() to review resolutions and targets, "
                        f"then queue_wc_votes() to register your votes, "
                        f"then call end_turn() again."
                    )
    except Exception:
        log.debug("WC imminence check failed", exc_info=True)

    # 3. Check ALL EndTurnBlocking notifications at once, auto-resolve soft
    #    blockers, and report remaining hard blockers in a single message.
    for _round in range(3):
        try:
            blocking_lines = await gs.conn.execute_write(
                lq.build_end_turn_blocking_query()
            )
            blockers = lq.parse_end_turn_blocking(blocking_lines)
            if not blockers:
                break  # nothing blocking

            resolved_any = False
            hard_blockers: list[tuple[str, str]] = []

            for blocking_type, blocking_msg in blockers:
                # --- Auto-resolvable soft blockers ---

                if blocking_type == "ENDTURN_BLOCKING_GOVERNOR_IDLE":
                    await gs.conn.execute_write(
                        f"local me = Game.GetLocalPlayer(); "
                        f"local list = NotificationManager.GetList(me); "
                        f"if list then "
                        f"  for _, nid in ipairs(list) do "
                        f"    local e = NotificationManager.Find(me, nid); "
                        f"    if e and not e:IsDismissed() then "
                        f"      local bt = e:GetEndTurnBlocking(); "
                        f"      if bt and bt == EndTurnBlockingTypes.ENDTURN_BLOCKING_GOVERNOR_IDLE then "
                        f"        pcall(function() NotificationManager.SendActivated(me, nid) end); "
                        f"        pcall(function() NotificationManager.Dismiss(me, nid) end) "
                        f"      end "
                        f"    end "
                        f"  end "
                        f"end; "
                        f'print("OK"); print("{lq.SENTINEL}")'
                    )
                    resolved_any = True
                    continue

                if blocking_type == "ENDTURN_BLOCKING_CONSIDER_GOVERNMENT_CHANGE":
                    await gs.conn.execute_write(
                        f"local me = Game.GetLocalPlayer(); "
                        f"Players[me]:GetCulture():SetGovernmentChangeConsidered(true); "
                        f'print("OK"); print("{lq.SENTINEL}")'
                    )
                    resolved_any = True
                    continue

                if strict_mode() and "WORLD_CONGRESS" in blocking_type:
                    return (
                        f"Cannot end turn: {blocking_type} {blocking_msg}. "
                        "Check get_world_congress and review pending decisions. No vote submitted."
                    )

                if blocking_type == "ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK":
                    await gs.conn.execute_write(
                        f"local me = Game.GetLocalPlayer(); "
                        f"UI.RequestPlayerOperation(me, PlayerOperations.WORLD_CONGRESS_LOOKED_AT_AVAILABLE, {{}}); "
                        f"local list = NotificationManager.GetList(me); "
                        f"if list then "
                        f"  for _, nid in ipairs(list) do "
                        f"    pcall(function() "
                        f"      local e = NotificationManager.Find(me, nid); "
                        f"      if e and not e:IsDismissed() then "
                        f"        local bt = e:GetEndTurnBlocking(); "
                        f"        if bt and bt == EndTurnBlockingTypes.ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK then "
                        f"          NotificationManager.Dismiss(me, nid) "
                        f"        end "
                        f"      end "
                        f"    end) "
                        f"  end "
                        f"end; "
                        f'local i = ContextPtr:LookUpControl("/InGame/WorldCongressIntro"); '
                        f"if i then i:SetHide(true) end; "
                        f'local p = ContextPtr:LookUpControl("/InGame/WorldCongressPopup"); '
                        f"if p then p:SetHide(true) end; "
                        f'print("OK"); print("{lq.SENTINEL}")'
                    )
                    resolved_any = True
                    continue

                if blocking_type == "ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION":
                    # NEVER auto-resolve session blockers — the agent must
                    # call get_world_congress() and queue_wc_votes()
                    # to deploy diplomatic favor strategically.
                    hard_blockers.append((blocking_type, blocking_msg))
                    continue

                # Catch-all for any other World Congress blocking types
                # (e.g. special session proposals, emergency discussions)
                # Replicates the game UI's "Pass" button: LOOKED_AT_AVAILABLE
                # + dismiss all WC-related blocking notifications.
                if "WORLD_CONGRESS" in blocking_type:
                    try:
                        wc_dismiss_lines = await gs.conn.execute_write(
                            f"local me = Game.GetLocalPlayer(); "
                            f"UI.RequestPlayerOperation(me, PlayerOperations.WORLD_CONGRESS_LOOKED_AT_AVAILABLE, {{}}); "
                            f"local dismissed = 0; "
                            f"local list = NotificationManager.GetList(me); "
                            f"if list then "
                            f"  for _, nid in ipairs(list) do "
                            f"    pcall(function() "
                            f"      local e = NotificationManager.Find(me, nid); "
                            f"      if e and not e:IsDismissed() then "
                            f"        local bt = e:GetEndTurnBlocking(); "
                            f"        if bt and bt ~= 0 then "
                            f"          for k, v in pairs(EndTurnBlockingTypes) do "
                            f'            if v == bt and k:find("WORLD_CONGRESS") then '
                            f"              NotificationManager.Dismiss(me, nid); "
                            f"              dismissed = dismissed + 1; "
                            f"              break "
                            f"            end "
                            f"          end "
                            f"        end "
                            f"      end "
                            f"    end) "
                            f"  end "
                            f"end; "
                            f'local i = ContextPtr:LookUpControl("/InGame/WorldCongressIntro"); '
                            f"if i then i:SetHide(true) end; "
                            f'local p = ContextPtr:LookUpControl("/InGame/WorldCongressPopup"); '
                            f"if p then p:SetHide(true) end; "
                            f'print("DISMISSED:" .. dismissed); print("{lq.SENTINEL}")'
                        )
                        if any(
                            "DISMISSED:" in l and not l.endswith(":0")
                            for l in wc_dismiss_lines
                        ):
                            resolved_any = True
                            log.info("Auto-dismissed WC blocker: %s", blocking_type)
                            continue
                    except Exception:
                        log.debug("WC catch-all auto-resolve failed", exc_info=True)
                    hard_blockers.append((blocking_type, blocking_msg))
                    continue

                if blocking_type == "ENDTURN_BLOCKING_CONSIDER_DISLOYAL_CITY":
                    try:
                        result = await gs.resolve_city_capture("keep")
                        if "Error" not in result:
                            log.info("Auto-kept disloyal city: %s", result)
                            resolved_any = True
                            continue
                    except Exception:
                        log.debug("Disloyal city auto-resolve failed", exc_info=True)
                    hard_blockers.append((blocking_type, blocking_msg))
                    continue

                if blocking_type == "ENDTURN_BLOCKING_CONSIDER_RAZE_CITY":
                    try:
                        result = await gs.resolve_city_capture("keep")
                        if "Error" not in result:
                            log.info("Auto-kept captured city: %s", result)
                            resolved_any = True
                            continue
                    except Exception:
                        log.debug("Captured city auto-resolve failed", exc_info=True)
                    hard_blockers.append((blocking_type, blocking_msg))
                    continue

                if blocking_type == "ENDTURN_BLOCKING_GIVE_INFLUENCE_TOKEN":
                    try:
                        envoy_lines = await gs.conn.execute_write(
                            f"local me = Game.GetLocalPlayer(); "
                            f"local inf = Players[me]:GetInfluence(); "
                            f"local tokens = inf:GetTokensToGive(); "
                            f"if tokens == 0 then "
                            f"  inf:SetGivingTokensConsidered(true); "
                            f'  print("AUTO_RESOLVED"); '
                            f'else print("HAS_TOKENS|" .. tokens); end; '
                            f'print("{lq.SENTINEL}")'
                        )
                        if any("AUTO_RESOLVED" in l for l in envoy_lines):
                            resolved_any = True
                            continue
                    except Exception:
                        log.debug("Envoy auto-resolve failed", exc_info=True)
                    hard_blockers.append((blocking_type, blocking_msg))
                    continue

                if blocking_type == "ENDTURN_BLOCKING_PRODUCTION":
                    try:
                        corruption_lines = await gs.conn.execute_write(
                            f"local me = Game.GetLocalPlayer(); "
                            f"local corrupted = {{}}; "
                            f"for i, c in Players[me]:GetCities():Members() do "
                            f"  local bq = c:GetBuildQueue(); "
                            f"  if bq:GetSize() > 0 and bq:GetCurrentProductionTypeHash() == 0 then "
                            f'    table.insert(corrupted, Locale.Lookup(c:GetName()) .. " (id:" .. c:GetID() .. ")") '
                            f"  end "
                            f"end; "
                            f"if #corrupted > 0 then "
                            f'  print("CORRUPTED|" .. table.concat(corrupted, ",")) '
                            f'else print("CLEAN") end; '
                            f'print("{lq.SENTINEL}")'
                        )
                        is_corrupted = any(
                            cl.startswith("CORRUPTED|") for cl in corruption_lines
                        )
                        if is_corrupted:
                            city_names = next(
                                cl.split("|", 1)[1]
                                for cl in corruption_lines
                                if cl.startswith("CORRUPTED|")
                            )
                            dismiss_lines = await gs.conn.execute_write(
                                f"local me = Game.GetLocalPlayer(); "
                                f"local dismissed = 0; "
                                f"local list = NotificationManager.GetList(me); "
                                f"if list then "
                                f"  for _, nid in ipairs(list) do "
                                f"    local e = NotificationManager.Find(me, nid); "
                                f"    if e and not e:IsDismissed() then "
                                f"      local bt = e:GetEndTurnBlocking(); "
                                f"      if bt and bt == EndTurnBlockingTypes.ENDTURN_BLOCKING_PRODUCTION then "
                                f"        NotificationManager.Dismiss(me, nid); dismissed = dismissed + 1 "
                                f"      end "
                                f"    end "
                                f"  end "
                                f"end; "
                                f'print("DISMISSED|" .. dismissed); '
                                f'print("{lq.SENTINEL}")'
                            )
                            if any(
                                "DISMISSED|" in l and not l.endswith("|0")
                                for l in dismiss_lines
                            ):
                                log.info(
                                    "Auto-dismissed corrupted production for: %s",
                                    city_names,
                                )
                                resolved_any = True
                                continue
                    except Exception:
                        log.debug("Corruption check failed", exc_info=True)

                    # Empty-queue detection: RequestOperation can silently
                    # no-op, leaving cities with size==0 queues that block
                    # turn advancement. Name them in the blocker so the
                    # agent doesn't have to round-trip get_cities.
                    try:
                        empty_lines = await gs.conn.execute_write(
                            f"local me = Game.GetLocalPlayer(); "
                            f"local empty = {{}}; "
                            f"for i, c in Players[me]:GetCities():Members() do "
                            f"  local bq = c:GetBuildQueue(); "
                            f"  if bq:GetSize() == 0 then "
                            f'    table.insert(empty, Locale.Lookup(c:GetName()) .. " (id:" .. c:GetID() .. ")") '
                            f"  end "
                            f"end; "
                            f"if #empty > 0 then "
                            f'  print("EMPTY|" .. table.concat(empty, ", ")) '
                            f'else print("CLEAN") end; '
                            f'print("{lq.SENTINEL}")'
                        )
                        empty_cities = next(
                            (
                                el.split("|", 1)[1]
                                for el in empty_lines
                                if el.startswith("EMPTY|")
                            ),
                            None,
                        )
                        if empty_cities:
                            blocking_msg = (
                                f"Production — empty queue in {empty_cities}. "
                                f"Set production with set_city_production then "
                                f"retry end_turn."
                            )
                    except Exception:
                        log.debug("Empty-queue check failed", exc_info=True)

                    hard_blockers.append((blocking_type, blocking_msg))
                    continue

                # --- Stale research/civic notifications ---
                # If tech/civic is already set but the notification persists,
                # force-dismiss it (set_research may have been called but
                # the notification wasn't cleared — e.g. before MCP restart).
                if blocking_type in (
                    "ENDTURN_BLOCKING_RESEARCH",
                    "ENDTURN_BLOCKING_CIVIC",
                ):
                    try:
                        dismiss_lua = (
                            f"local me = Game.GetLocalPlayer() "
                            f"local pTechs = Players[me]:GetTechs() "
                            f"local pCulture = Players[me]:GetCulture() "
                            f"local researching = pTechs:GetResearchingTech() "
                            f"local civicing = pCulture:GetProgressingCivic() "
                            f"local isSet = false "
                            f'if "{blocking_type}" == "ENDTURN_BLOCKING_RESEARCH" and researching >= 0 then isSet = true end '
                            f'if "{blocking_type}" == "ENDTURN_BLOCKING_CIVIC" and civicing >= 0 then isSet = true end '
                            f"if isSet then "
                            f"  local list = NotificationManager.GetList(me) "
                            f"  if list then "
                            f"    for _, nid in ipairs(list) do "
                            f"      local e = NotificationManager.Find(me, nid) "
                            f"      if e and not e:IsDismissed() then "
                            f"        local bt = e:GetEndTurnBlocking() "
                            f"        if bt and bt == EndTurnBlockingTypes.{blocking_type} then "
                            f"          pcall(function() NotificationManager.SendActivated(me, nid) end) "
                            f"          pcall(function() NotificationManager.Dismiss(me, nid) end) "
                            f"        end "
                            f"      end "
                            f"    end "
                            f"  end "
                            f'  print("AUTO_CLEARED") '
                            f'else print("NOT_SET") end '
                            f'print("{lq.SENTINEL}")'
                        )
                        result_lines = await gs.conn.execute_write(dismiss_lua)
                        if any("AUTO_CLEARED" in l for l in result_lines):
                            resolved_any = True
                            continue
                    except Exception:
                        log.debug(
                            "Research/civic notification auto-clear failed",
                            exc_info=True,
                        )
                    # Research/civic was unset — add diagnostic hint
                    kind = "tech" if "RESEARCH" in blocking_type else "civic"
                    enhanced_msg = (
                        (
                            f"{blocking_msg} (no {kind} selected — "
                            f"this can happen after diplomacy events or tech completion)"
                        )
                        if blocking_msg
                        else (
                            f"No {kind} selected — "
                            f"this can happen after diplomacy events or tech completion"
                        )
                    )
                    hard_blockers.append((blocking_type, enhanced_msg))
                    continue

                # --- Stale promotion notifications ---
                # GameCore SetPromotion doesn't consume XP or advance level,
                # so CanPromote() perpetually returns TRUE. Use XP-threshold
                # formula (matching promote_unit's post-promote dismiss) to
                # determine if any unit genuinely has enough XP for another
                # promotion: needed = T1 * (promoCount+1) * (promoCount+2) / 2
                if blocking_type == "ENDTURN_BLOCKING_UNIT_PROMOTION":
                    try:
                        # Step 1 (GameCore): Check XP formula AND zero out stored
                        # promotions on units that don't genuinely need one.
                        # ChangeStoredPromotions zeroes the engine counter that
                        # causes the blocker to regenerate after Dismiss().
                        check_lines = await gs.conn.execute_read(
                            f"local me = Game.GetLocalPlayer(); "
                            f"local anyNeed = false; "
                            f"local cleared = 0; "
                            f"for i, u in Players[me]:GetUnits():Members() do "
                            f"  if u:GetX() ~= -9999 then "
                            f"    local ok, exp = pcall(function() return u:GetExperience() end); "
                            f"    if ok and exp then "
                            f"      local ui = GameInfo.Units[u:GetType()]; "
                            f'      local promClass = ui and ui.PromotionClass or ""; '
                            f'      if promClass ~= "" then '
                            f"        local promoCount = 0; "
                            f"        for p in GameInfo.UnitPromotions() do "
                            f"          if p.PromotionClass == promClass and exp:HasPromotion(p.Index) then "
                            f"            promoCount = promoCount + 1 "
                            f"          end "
                            f"        end; "
                            f"        local t1 = exp:GetExperienceForNextLevel(); "
                            f"        local xp = exp:GetExperiencePoints(); "
                            f"        local needed = t1 * (promoCount + 1) * (promoCount + 2) / 2; "
                            f"        if xp >= needed then "
                            f"          anyNeed = true "
                            f"        else "
                            f"          local stored = 0; "
                            f"          pcall(function() stored = exp:GetStoredPromotions() end); "
                            f"          if stored > 0 then "
                            f"            pcall(function() exp:ChangeStoredPromotions(-stored) end); "
                            f"            cleared = cleared + 1 "
                            f"          end "
                            f"        end "
                            f"      end "
                            f"    end "
                            f"  end "
                            f"end; "
                            f'print(anyNeed and "NEEDS_PROMO" or ("NO_PROMO_NEEDED|cleared=" .. cleared)); '
                            f'print("{lq.SENTINEL}")'
                        )
                        needs_promo = any(
                            "NEEDS_PROMO" == l.strip() for l in check_lines
                        )
                        log.debug(
                            "Promotion blocker: needs_promo=%s (check=%s)",
                            needs_promo,
                            [l for l in check_lines if "PROMO" in l or "cleared" in l],
                        )
                        if not needs_promo:
                            # Step 2: InGame dismiss — NotificationManager is InGame-only.
                            # Dismiss BOTH the end-turn blocker AND the regular notification
                            # (NOTIFICATION_UNIT_PROMOTION_AVAILABLE) which is a separate
                            # object that regenerates every turn due to stale CanPromote().
                            await gs.conn.execute_write(
                                f"local me = Game.GetLocalPlayer(); "
                                f"local list = NotificationManager.GetList(me); "
                                f"if list then "
                                f"  for _, nid in ipairs(list) do "
                                f"    local e = NotificationManager.Find(me, nid); "
                                f"    if e and not e:IsDismissed() then "
                                f"      local bt = e:GetEndTurnBlocking(); "
                                f"      if bt and bt == EndTurnBlockingTypes.ENDTURN_BLOCKING_UNIT_PROMOTION then "
                                f"        pcall(function() NotificationManager.SendActivated(me, nid) end); "
                                f"        pcall(function() NotificationManager.Dismiss(me, nid) end) "
                                f"      else "
                                f"        local tn = ''; "
                                f"        pcall(function() tn = e:GetTypeName() end); "
                                f"        if tn == 'NOTIFICATION_UNIT_PROMOTION_AVAILABLE' then "
                                f"          pcall(function() NotificationManager.Dismiss(me, nid) end) "
                                f"        end "
                                f"      end "
                                f"    end "
                                f"  end "
                                f"end; "
                                f'print("{lq.SENTINEL}")'
                            )
                            resolved_any = True
                            continue
                    except Exception:
                        log.debug(
                            "Promotion notification auto-clear failed", exc_info=True
                        )
                    hard_blockers.append((blocking_type, blocking_msg))
                    continue

                # The UI guard verifies actual ready units at preflight and
                # dispatch. Never consume moves to clear a stale notification.
                if blocking_type in {
                    "ENDTURN_BLOCKING_UNITS",
                    "ENDTURN_BLOCKING_UNIT_NEEDS_ORDERS",
                }:
                    hard_blockers.append((blocking_type, blocking_msg))
                    continue

                # --- Spy escape route: auto-pick fastest district ---
                if blocking_type == "ENDTURN_BLOCKING_SPY_CHOOSE_ESCAPE_ROUTE":
                    try:
                        escape_lines = await gs.conn.execute_write(
                            lq.build_spy_escape_route()
                        )
                        if any("OK:ESCAPE_ROUTE" in l for l in escape_lines):
                            log.info(
                                "Auto-resolved spy escape: %s",
                                next(
                                    (l for l in escape_lines if "OK:" in l),
                                    "",
                                ),
                            )
                            resolved_any = True
                            continue
                    except Exception:
                        log.debug("Spy escape auto-resolve failed", exc_info=True)
                    hard_blockers.append((blocking_type, blocking_msg))
                    continue

                # --- Unrecognized blocker → always hard ---
                hard_blockers.append((blocking_type, blocking_msg))

            # If we have hard blockers, check if turn advanced externally
            # (e.g. game auto-end-turn after skip_remaining_units)
            if hard_blockers:
                turn_now = await gs.get_core_turn()
                if (
                    turn_now is not None
                    and turn_at_entry is not None
                    and turn_now > turn_at_entry
                ):
                    log.info(
                        "Turn advanced externally (%s -> %s), skipping blocker report",
                        turn_at_entry,
                        turn_now,
                    )
                    break  # fall through to snapshot/diff flow

                # Ask the game if turn can actually end despite our blockers.
                # Safe here — we haven't started AI processing yet (pre-end-turn phase).
                try:
                    can_end_lines = await gs.conn.execute_write(
                        f"local can = UI.CanEndTurn(); "
                        f'print(can and "CAN_END" or "CANNOT_END"); '
                        f'print("{lq.SENTINEL}")'
                    )
                    if any(l == "CAN_END" for l in can_end_lines):
                        log.info(
                            "UI.CanEndTurn()=true despite blockers %s — proceeding",
                            [bt for bt, _ in hard_blockers],
                        )
                        break  # fall through to end_turn request
                except Exception:
                    log.debug("UI.CanEndTurn check failed", exc_info=True)

                lines_out: list[str] = ["Cannot end turn — resolve these blockers:"]
                for bt, bm in hard_blockers:
                    hint = lq.BLOCKING_TOOL_MAP.get(
                        bt, "Resolve the blocking notification"
                    )
                    display = (
                        bt.replace("ENDTURN_BLOCKING_", "").replace("_", " ").title()
                    )
                    line = f"  - {display}"
                    if bm:
                        line += f" ({bm})"
                    line += f"  ->  {hint}"
                    lines_out.append(line)
                return "\n".join(lines_out)

            # All blockers were soft-resolved — loop to re-check
            if resolved_any:
                continue
            break  # no blockers left
        except Exception:
            log.debug("Blocking check failed", exc_info=True)
            if strict_mode():
                return "Turn paused — turn blockers could not be verified. No end-turn action submitted."
            break

    return None


async def execute_end_turn(gs: GameState, *, expected_turn: int | None = None) -> str:
    """End the turn with snapshot-diff event detection."""
    # 0a. Run aborted due to save scumming — refuse to advance
    if gs._run_aborted:
        return (
            "RUN ABORTED — save scumming threshold exceeded. "
            "This benchmark run has been invalidated because the agent "
            "loaded saves across too many distinct turns. Benchmark runs "
            "must play forward from a single starting save. No further "
            "actions will be processed."
        )

    # 0. Game-over check — don't try to advance a finished game
    gameover = await gs.check_game_over()
    if gameover is not None:
        gs._pending_end_turn = False
        gs._pending_end_turn_from = None
        gs._last_game_over = gameover
        vtype = gameover.victory_type.replace("VICTORY_", "").replace("_", " ").title()
        if gameover.is_defeat:
            return (
                f"GAME OVER — DEFEAT. {gameover.winner_leader} of {gameover.winner_name} won a {vtype} victory. "
                f"The game has ended. No further actions are possible."
            )
        else:
            return (
                f"GAME OVER — VICTORY! You won a {vtype} victory! The game has ended."
            )

    # Record turn number at entry so we can detect external advancement
    # (e.g. game auto-ends turn when skip_remaining_units finishes all moves)
    turn_at_entry = await gs.get_core_turn()
    if turn_at_entry is None:
        return await _turn_guard_message(gs, [])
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

    # 1. A hidden EQUALIZE session may outlive the preview without leaving
    # anything to answer. Never close it or accept its cached terms.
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
            current = await gs.get_core_turn()
            if current is not None and current > turn_at_entry:
                return await _finish_turn(
                    gs, turn_at_entry, current, gs._last_snapshot, []
                )
            return _processing_message(status)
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

    # Take pre-turn snapshot.
    # When re-entering after mid-turn diplomacy (_pending_end_turn=True),
    # the turn may have already advanced. Use the previous call's snapshot
    # as the baseline so the diff captures what changed across the turn.
    # A cached snapshot is only an event baseline. A failed read must
    # never turn the previous turn's cached number into a permanent veto.
    if gs._last_snapshot is not None and gs._last_snapshot.turn != turn_at_entry:
        gs._last_snapshot = None
    if gs._pending_end_turn:
        snap_before = gs._last_snapshot
    else:
        try:
            snap_before = await gs._take_snapshot()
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
    except Exception:
        log.debug("Pre-turn threat scan failed", exc_info=True)

    turn_before = turn_at_entry

    # Request end turn — but skip if a previous ACTION_ENDTURN is still in flight.
    # This prevents duplicate requests that cause turns to skip (e.g. 412 → 415).
    # Continue waiting unless two native observations confirmed that control
    # returned to the local player. That case already returned above.
    if gs._pending_end_turn:
        log.info(
            "Skipping ACTION_ENDTURN — previous request still in flight (from turn %s)",
            gs._pending_end_turn_from,
        )
        # Use the original turn number as baseline for advancement detection.
        # The current turn_before may already be advanced if the game auto-continued.
        if gs._pending_end_turn_from is not None:
            turn_before = gs._pending_end_turn_from
    else:
        # Re-read GameCore after the asynchronous snapshot and threat scan.
        # The Lua guard separately verifies the UI turn in the dispatch frame.
        live_turn = await gs.get_core_turn()
        if live_turn is None:
            return "Cannot end turn — TURN_UNCONFIRMED | Check get_game_overview. No action submitted."
        if live_turn != turn_at_entry:
            return await _turn_changed(gs, turn_at_entry, live_turn)
        lua = build_checked_end_turn(turn_at_entry, background, expected)
        # If the reply is lost after dispatch, preserve the pending action.
        gs._last_snapshot = snap_before
        gs._pending_end_turn = True
        gs._pending_end_turn_from = turn_before
        gs._turn_acknowledged = False
        reply = await gs.conn.execute_write(lua)
        gs._turn_acknowledged = "OK:TURN_ENDED" in reply
        if "OK:TURN_ENDED" not in reply and any(
            line.startswith("TURN_BLOCKED|") for line in reply
        ):
            gs._pending_end_turn = False
            gs._pending_end_turn_from = None
            return await _turn_guard_message(gs, reply, turn_at_entry)

    # Poll for turn advancement using GameCore-only queries.
    # CRITICAL: Do NOT send InGame queries while AI civs are processing
    # their turns.  InGame queries (diplomacy sessions, UI.CanEndTurn,
    # popup dismissal) force context switches that can stall the AI
    # diplomacy subsystem, causing infinite hangs (seen in Games 1-5).
    turn_after = None
    advanced = False

    # Phase 1: Quick check (4s) — turn sometimes advances within 1-2s
    for _ in range(8):
        await asyncio.sleep(0.5)
        turn_after = await gs.get_core_turn()
        if (
            turn_after is not None
            and turn_before is not None
            and turn_after > turn_before
        ):
            advanced = True
            break

    # A discovery or disaster may hold a UI event lock during AI processing.
    # Probe only those named VMs once, never on every AI poll.
    if not advanced and turn_after == turn_before and turn_before is not None:
        for handler in (handle_natural_wonder, handle_natural_disaster):
            popup = await handler(gs.conn, turn_before)
            if popup:
                return await _after_world_popup(gs, turn_before, popup)

    # Both unbound and bound interactive clients need a prompt reply. A
    # single diplomacy check catches decisions that arrived during movement.
    if not advanced and not auto_recover_enabled():
        message, observed = await _check_mid_turn_diplomacy(gs, turn_before)
        if message is not None:
            return message
        if observed is None:
            status, decision = await _pending_decision(gs, turn_after)
            if decision:
                return decision
            observed = await gs.get_core_turn()
            if observed is None or observed <= turn_before:
                return _processing_message(status)
        return await _finish_turn(
            gs, turn_before, observed, snap_before, threats_before
        )

    # Only clients explicitly opting into automatic hang recovery use the
    # extended wait. A timeout from an interactive client is never a hang.
    if not advanced:
        # 10 min total: AI can take several minutes on large maps with wars.
        # Quick polls early (catch fast turns), then escalate to 30s intervals.
        diplomacy_probed = False
        cumulative_wait = 4.0  # Phase 1 already waited ~4s
        for delay in [
            2.0,
            2.0,
            3.0,
            3.0,
            5.0,
            5.0,  # 20s: catch fast turns
            10.0,
            10.0,
            10.0,
            10.0,
            10.0,
            10.0,  # 80s: mid wait
            15.0,
            15.0,
            15.0,
            15.0,  # 140s
            20.0,
            20.0,
            20.0,
            20.0,  # 220s
            30.0,
            30.0,
            30.0,
            30.0,
            30.0,
            30.0,
            30.0,  # 430s
            30.0,
            30.0,
            30.0,
            30.0,  # 550s (~9 min)
        ]:
            await asyncio.sleep(delay)
            cumulative_wait += delay
            turn_after = await gs.get_core_turn()
            if (
                turn_after is not None
                and turn_before is not None
                and turn_after > turn_before
            ):
                advanced = True
                break
            # Check for game-over during longer polling intervals.
            # An opponent victory (Science, Culture, etc.) fires during
            # their turn — without this we'd wait the full 9-min timeout.
            if delay >= 10.0:
                gameover = await gs.check_game_over()
                if gameover is not None:
                    gs._pending_end_turn = False
                    gs._pending_end_turn_from = None
                    gs._last_game_over = gameover
                    vtype = (
                        gameover.victory_type.replace("VICTORY_", "")
                        .replace("_", " ")
                        .title()
                    )
                    if gameover.is_defeat:
                        return (
                            f"GAME OVER — DEFEAT. {gameover.winner_leader} "
                            f"of {gameover.winner_name} won a {vtype} victory. "
                            f"The game has ended. No further actions are possible."
                        )
                    else:
                        return (
                            f"GAME OVER — VICTORY! You won a {vtype} victory! "
                            f"The game has ended."
                        )
            # Early diplomacy probe — ONE InGame query after ~45s of silence.
            # The CRITICAL constraint (Games 1-5) was about REPEATED InGame
            # queries in a tight loop. A single probe after 45s is safe: if
            # the AI paused for a trade deal, the game is idle. If the AI is
            # still processing, the query may be slow/fail (caught below).
            if not diplomacy_probed and cumulative_wait >= 45:
                diplomacy_probed = True
                diplo_msg, observed_turn = await _check_mid_turn_diplomacy(
                    gs, turn_before
                )
                if diplo_msg is not None:
                    return diplo_msg
                if observed_turn is not None:
                    turn_after = observed_turn
                    advanced = True
                    break
                _, decision = await _pending_decision(gs, turn_after)
                if decision:
                    return decision

    # Phase 3: long-running clients that do not use the chat timeout.
    # AI processing either completed (blocker is on our side) or is
    # truly hung.  Do ONE round of InGame checks, not a loop.
    if not advanced:
        # Check for AI diplomatic proposals (reuses the same helper
        # as the early Phase 2 probe — Phase 3 is the fallback if the
        # probe didn't fire or missed the diplomacy window).
        diplo_msg, observed_turn = await _check_mid_turn_diplomacy(gs, turn_before)
        if diplo_msg is not None:
            return diplo_msg
        if observed_turn is not None:
            turn_after = observed_turn
            advanced = True

    if not advanced:
        # Single popup dismiss attempt (NOT a loop — looped dismissal
        # during AI processing was a primary cause of AI hangs).
        try:
            dismissed = await gs.dismiss_popup()
            if "Dismissed" in dismissed:
                log.info("Post-timeout popup dismissed: %s", dismissed)
                # A popup closing does not mean the previous turn request was lost.
                for _ in range(5):
                    await asyncio.sleep(2.0)
                    turn_after = await gs.get_core_turn()
                    if (
                        turn_after is not None
                        and turn_before is not None
                        and turn_after > turn_before
                    ):
                        advanced = True
                        break
        except Exception:
            log.debug("Post-timeout dismiss failed", exc_info=True)

    if not advanced:
        # Final verification — turn may have slipped through
        await asyncio.sleep(2.0)
        turn_after = await gs.get_core_turn()
        if (
            turn_after is not None
            and turn_before is not None
            and turn_after > turn_before
        ):
            advanced = True

    if not advanced:
        # Check if game ended during turn transition (victory/defeat)
        gameover = await gs.check_game_over()
        if gameover is not None:
            gs._pending_end_turn = False
            gs._pending_end_turn_from = None
            gs._last_game_over = gameover
            vtype = (
                gameover.victory_type.replace("VICTORY_", "").replace("_", " ").title()
            )
            if gameover.is_defeat:
                return (
                    f"GAME OVER — DEFEAT. {gameover.winner_leader} of {gameover.winner_name} won a {vtype} victory. "
                    f"The game has ended. No further actions are possible."
                )
            else:
                return (
                    f"GAME OVER — VICTORY! You won a {vtype} victory! "
                    f"The game has ended."
                )

        # Provide specific blocker info instead of generic message
        details: list[str] = []
        try:
            sessions = await gs.get_diplomacy_sessions()
            if sessions:
                names = [s.other_civ_name for s in sessions]
                details.append(f"Open diplomacy session with: {', '.join(names)}")
        except Exception:
            pass
        try:
            blocking_lines = await gs.conn.execute_write(
                lq.build_end_turn_blocking_query()
            )
            blockers = lq.parse_end_turn_blocking(blocking_lines)
            for bt, bm in blockers:
                display = bt.replace("ENDTURN_BLOCKING_", "").replace("_", " ").title()
                details.append(f"Blocker: {display}" + (f" ({bm})" if bm else ""))
        except Exception:
            pass
        _, decision = await _pending_decision(gs, turn_after)
        if decision:
            return decision
        if details:
            # Before returning blocker, check if game actually ended —
            # victory can trigger during AI processing while blockers coexist
            gameover = await gs.check_game_over()
            if gameover is not None:
                gs._pending_end_turn = False
                gs._pending_end_turn_from = None
                gs._last_game_over = gameover
                vtype = (
                    gameover.victory_type.replace("VICTORY_", "")
                    .replace("_", " ")
                    .title()
                )
                if gameover.is_defeat:
                    return (
                        f"GAME OVER — DEFEAT. {gameover.winner_leader} of {gameover.winner_name} won a {vtype} victory. "
                        f"The game has ended. No further actions are possible."
                    )
                else:
                    return f"GAME OVER — VICTORY! You won a {vtype} victory! The game has ended."
            return f"End turn blocked (turn {turn_after or turn_before}): {'; '.join(details)}"
        # No blockers, no diplomacy, no game over — true AI turn hang.
        # Return structured HANG: prefix so server.py can auto-recover.
        turn_num = turn_after or turn_before
        if turn_num is not None:
            from .autosave import get_autosave_for_turn

            hang_save = get_autosave_for_turn(turn_num)
            return (
                f"HANG:{turn_num}:{hang_save}|"
                f"End turn requested (turn is still {turn_num}). "
                f"AI turn processing appears stuck."
            )
        return f"End turn requested (turn is still {turn_num}). Check get_pending_diplomacy or dismiss_popup."

    return await _finish_turn(gs, turn_before, turn_after, snap_before, threats_before)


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
    report = await _report_advance(
        gs, turn_before, turn_after, snap_before, threats_before
    )
    return report + note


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

    # Turn regression detection — catch accidental wrong-save loads
    if turn_after is not None and gs._high_water_turn > 0:
        if turn_after < gs._high_water_turn - 1:
            from .autosave import get_autosave_for_turn

            latest_autosave = get_autosave_for_turn(gs._high_water_turn)
            log.warning(
                "Turn regressed from %d to %d — possible wrong save loaded",
                gs._high_water_turn,
                turn_after,
            )
            return (
                f"CRITICAL: Turn regressed from {gs._high_water_turn} to {turn_after}. "
                f"You may have loaded the wrong save file. "
                f"Your most recent MCP autosave is {latest_autosave}. "
                f'Use load_game_save("{latest_autosave}") to recover.'
            )
    if turn_after is not None:
        # Reset per-turn counters only on TRUE advance. Blocker turns have
        # turn_after == turn_before, so the counter must NOT reset — this
        # prevents the agent from advisor-spamming between blocker retries
        # within a single game turn.
        if turn_after > gs._high_water_turn:
            gs._advisor_calls_this_turn = 0
        gs._high_water_turn = max(gs._high_water_turn, turn_after)

    # Post-advance game-over check — victory can trigger during the turn
    # transition (e.g. science vessel arriving, diplo VP threshold).
    # Must check here so "GAME OVER" appears in result for log_game_over.
    gameover = await gs.check_game_over()
    if gameover is not None:
        gs._last_game_over = gameover
        vtype = gameover.victory_type.replace("VICTORY_", "").replace("_", " ").title()
        if gameover.is_defeat:
            return (
                f"Turn {turn_before} -> {turn_after}\n"
                f"GAME OVER — DEFEAT. {gameover.winner_leader} of {gameover.winner_name} won a {vtype} victory. "
                f"The game has ended. No further actions are possible."
            )
        else:
            return (
                f"Turn {turn_before} -> {turn_after}\n"
                f"GAME OVER — VICTORY! You won a {vtype} victory! The game has ended."
            )

    # Take post-turn snapshot and diff
    snap_after = None
    try:
        snap_after = await gs._take_snapshot()
        if snap_after is not None and snap_after.turn != turn_after:
            log.warning("Ignoring T%s snapshot for T%s", snap_after.turn, turn_after)
            snap_after = None
        gs._last_snapshot = snap_after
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
        except Exception:
            log.debug("Fog direction tracking failed", exc_info=True)

    events.sort(key=lambda e: e.priority)

    # Victory proximity check (every turn — lightweight)
    try:
        victory_events = await _check_victory_proximity(gs)
        events.extend(victory_events)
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
    except Exception:
        log.debug("Empire warnings failed", exc_info=True)

    # Save scumming detection
    try:
        scum_events, hard_stop = _check_save_scumming(gs)
        events.extend(scum_events)
        if hard_stop:
            gs._run_aborted = True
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
