"""Orchestrate the end_turn contract, from diary to observed result."""

import asyncio
import logging
import os
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from mcp.server.mcpserver import Context

from civ_mcp import game_launcher, heartbeat
from civ_mcp.binding import BindingError, strict_mode
from civ_mcp.connection import LuaError
from civ_mcp.diary import diary_path as _diary_path
from civ_mcp.diary import merge_agent_reflections as _merge_agent_reflections
from civ_mcp.game_state import GameState
from civ_mcp.settings import auto_recover_enabled, simplified_chinese
from civ_mcp.telemetry import EVENT_CITY_ROW, EVENT_DIARY_ROW
from civ_mcp.tools.runtime import (
    _get_camera,
    _get_game,
    _get_logger,
    _get_map_capture,
    _get_spatial,
    _get_watchdog,
    _hang_help,
    _hang_save_exists,
    _load_failed,
    _logged,
)

log = logging.getLogger(__name__)


async def end_turn(
    ctx: Context,
    tactical: str = "",
    strategic: str = "",
    tooling: str = "",
    planning: str = "",
    hypothesis: str = "",
    expected_turn: int | None = None,
) -> str:
    """End the current turn.

    Make sure you've moved all units, set production, and chosen research
    before ending the turn.

    Supply expected_turn from get_game_overview to reject stale submissions.
    All 5 reflection parameters are required for a new request.
    For TURN_RECHECK or TURN_ADVANCED with a pending request, call end_turn()
    without reflections. This only collects the previous result and cannot
    submit a new turn.
    These form the per-turn diary — your persistent memory across sessions:
        tactical: What happened this turn — combat, movements, improvements.
        strategic: Current standing vs rivals — yields, city count, victory path.
        tooling: Tool issues or observations. Write "No issues" if none.
        planning: Concrete actions for the next 5-10 turns.
        hypothesis: Predictions — enemy behavior, resource needs, timelines.

    IMPORTANT: Reflections are recorded BEFORE the AI processes its turn.
    Anything that surfaces after end_turn (diplomacy proposals, AI movements,
    events reported in the turn result) belongs in the NEXT turn's diary.
    TURN_RETURNED means the native turn request was cancelled. Verify the
    same turn and any orders before submitting once more. TURN_PROCESSING
    means the previous request is preserved, so another call resumes waiting.
    TURN_IN_PROGRESS means a concurrent call was refused. Wait for the
    original tool call to return, then check get_game_overview.
    After REQUEST_TIMEOUT or TURN_CHECK_REQUIRED call get_turn_status first.
    TURN_CHANGED means the observed turn numbers differed. Do not resubmit.
    Check get_game_overview and play the new turn if it advanced. Only a
    verified report indicates a popup. For WAITING_FOR_USER|NATURAL_DISASTER
    ask the player to close the visible report and wait for their reply.
    If end_turn is blocked and you call it again after resolving the blocker,
    the diary entry from the first call is kept — do not repeat reflections.
    """
    gs = _get_game(ctx)

    if isinstance(getattr(gs, "_unreported_advance", None), tuple):
        before, after = gs._unreported_advance
        gs._unreported_advance = None
        gs._observed_turn = after
        hint = (
            "上一份结算报告被中断，未提交新回合。请查 get_game_overview、get_notifications 和 get_units。"
            if simplified_chinese()
            else "The previous report was interrupted. No new turn submitted. "
            "Check get_game_overview, get_notifications and get_units."
        )
        return f"Turn {before} -> {after}\nTURN_ADVANCED | {hint}"

    resuming = gs._pending_end_turn is True
    if resuming and type(gs._pending_end_turn_from) is not int:
        return "TURN_UNCONFIRMED | Check get_turn_status. No request submitted."
    reflections = {
        "tactical": tactical,
        "strategic": strategic,
        "tooling": tooling,
        "planning": planning,
        "hypothesis": hypothesis,
    }
    missing = [k for k, v in reflections.items() if not v.strip()]
    if missing and not resuming:
        return (
            f"Empty reflections: {', '.join(missing)}. "
            "Provide non-empty entries for all 5 fields: "
            "tactical, strategic, tooling, planning, hypothesis."
        )

    # Model ID comes from CIV_MCP_AGENT_MODEL env var (set by eval runner)
    env_model = os.environ.get("CIV_MCP_AGENT_MODEL", "")
    if env_model:
        _get_logger(ctx).set_agent_model(env_model)

    submission = await _prepare_turn(ctx, expected_turn, resuming)
    if isinstance(submission, str):
        return submission
    warning = ""
    if not resuming and submission.turn > 0:
        warning = await _record_diary(ctx, submission, reflections, env_model)

    # Keep one authority for dispatch. A reconnect or delayed UI frame
    # may have advanced the game since the initial observation.
    result = await _logged(
        ctx,
        "end_turn",
        {"expected_turn": submission.turn, "resume": resuming},
        lambda: gs.end_turn(expected_turn=submission.turn),
    )
    if result.startswith("HANG:"):
        result = await _resolve_hang(gs, result)
    await _record_advance(ctx, submission, result)
    if "GAME OVER" in result:
        await _record_game_over(ctx, submission.turn)
    else:
        _get_watchdog(ctx).arm()
    gs._unreported_advance = None
    return f"{result}\n{warning}" if warning else result


@dataclass(frozen=True)
class _Submission:
    turn: int
    player_id: int = -1
    civ: str | None = None
    seed: int | None = None


async def _prepare_turn(
    ctx: Context, expected_turn: int | None, resuming: bool
) -> _Submission | str:
    """A pending request owns its source turn even when the UI has advanced."""
    gs = _get_game(ctx)
    if resuming:
        civ, seed = gs._game_identity or (None, None)
        return _Submission(gs._pending_end_turn_from, civ=civ, seed=seed)
    try:
        ov = await gs.get_game_overview()
    except BindingError:
        raise
    except (LuaError, OSError, EOFError, ValueError, IndexError):
        log.warning("Failed to verify the turn before submission", exc_info=True)
        return (
            "TURN_UNCONFIRMED | Check get_game_overview. No end-turn request submitted."
        )
    _diary_player_id = ov.player_id
    _diary_turn = ov.turn
    core = getattr(ov, "core_turn", ov.turn)
    if core is None or type(ov.turn) is not int or ov.turn < 0:
        return (
            "TURN_UNCONFIRMED | Check get_game_overview. No end-turn request submitted."
        )
    previous = getattr(gs, "_observed_turn", None)
    if core != ov.turn or any(
        type(n) is int and n != ov.turn for n in (expected_turn, previous)
    ):
        return (
            f"TURN_CHANGED | expected={expected_turn}, previous={previous}, "
            f"InGame={ov.turn}, GameCore={core}. Check get_game_overview. "
            "No diary update or end-turn request submitted."
        )
    _get_logger(ctx).set_turn(ov.turn)
    _get_spatial(ctx).set_turn(ov.turn)
    try:
        _diary_civ_type, _diary_seed = await gs.get_game_identity()
    except BindingError:
        raise
    except (LuaError, OSError, EOFError, ValueError, IndexError):
        log.warning("Diary: failed to get game identity", exc_info=True)
        return "TURN_UNCONFIRMED | Unable to confirm game identity. Check get_game_overview."
    return _Submission(_diary_turn, _diary_player_id, _diary_civ_type, _diary_seed)


async def _record_diary(
    ctx: Context, request: _Submission, reflections: dict[str, str], env_model: str
) -> str:
    """One diary row per player and city, written before handing off to AI."""
    gs = _get_game(ctx)
    _diary_turn = request.turn
    _diary_player_id = request.player_id
    _diary_civ_type = request.civ
    _diary_seed = request.seed
    _diary_run_id = _get_logger(ctx).session_id
    _diary_snapshot = None
    record_turn = _diary_civ_type is not None and _diary_turn > 0
    diary_warning = ""
    if record_turn:
        # The file is authoritative across reconnects, restarts and reloads.
        # Do not duplicate its player/city snapshots on a same-turn retry.
        try:
            path = _diary_path(_diary_civ_type, _diary_seed, _diary_run_id)
            merged_row = _merge_agent_reflections(
                path, _diary_turn, reflections, index=gs.diary_index
            )
            if merged_row:
                gs._diary_written_turn = _diary_turn
                # The local entry was already updated in place.
                if not strict_mode():
                    await _get_logger(ctx)._emitter.emit(
                        EVENT_DIARY_ROW, merged_row, skip_local=True
                    )
            else:
                gs._diary_written_turn = None
        except Exception:
            log.warning("Diary: failed to merge reflections", exc_info=True)
            record_turn = False
            diary_warning = "DIARY_UNCONFIRMED | Could not update the local diary."
    if record_turn and gs._diary_written_turn != _diary_turn:
        try:
            _diary_snapshot = await gs.get_diary_snapshot()
        except BindingError:
            raise
        except Exception:
            log.warning("Diary: failed to capture snapshot", exc_info=True)
        if _diary_snapshot:
            game_id = f"{_diary_civ_type}_{_diary_seed}"
            ts = datetime.now(UTC).isoformat()
            # MCP client metadata (from handshake)
            agent_client = ""
            agent_client_ver = ""
            try:
                ci = ctx.session.client_params.client_info
                agent_client = ci.name or ""
                agent_client_ver = ci.version or ""
            except (AttributeError, TypeError):
                log.debug("Client metadata unavailable")
            try:
                _emitter = _get_logger(ctx)._emitter
                # Write one row per player (emitter routes to sinks)
                for pr in _diary_snapshot.players:
                    row = asdict(pr)
                    row["v"] = 1
                    row["turn"] = _diary_turn
                    row["game"] = game_id
                    row["timestamp"] = ts
                    if pr.pid == _diary_player_id:
                        row["is_agent"] = True
                        # Merge agent extras
                        ag = _diary_snapshot.agent
                        row["diplo_states"] = ag.diplo_states
                        row["suzerainties"] = ag.suzerainties
                        row["envoys_available"] = ag.envoys_available
                        row["envoys_sent"] = ag.envoys_sent
                        row["gp_points"] = ag.gp_points
                        row["governors"] = ag.governors
                        row["trade_routes"] = {
                            "capacity": ag.trade_capacity,
                            "active": ag.trade_active,
                            "domestic": ag.trade_domestic,
                            "international": ag.trade_international,
                        }
                        row["reflections"] = reflections
                        row["agent_client"] = agent_client
                        row["agent_client_ver"] = agent_client_ver
                        row["agent_model"] = env_model
                        # Eval metadata from emitter (only non-empty)
                        for _mk, _mv in _emitter.metadata.items():
                            if _mv:
                                row[_mk] = _mv
                    await _emitter.emit(EVENT_DIARY_ROW, row)
                # Write one row per city
                for cr in _diary_snapshot.cities:
                    row = asdict(cr)
                    row["v"] = 1
                    row["turn"] = _diary_turn
                    row["game"] = game_id
                    await _emitter.emit(EVENT_CITY_ROW, row)
                if gs.diary_index.offset(path, _diary_turn, appended=True) is not None:
                    gs._diary_written_turn = _diary_turn
            except Exception:
                log.warning("Diary: failed to write entry", exc_info=True)
        if gs._diary_written_turn != _diary_turn:
            diary_warning = (
                "DIARY_UNCONFIRMED | 本回合日记写入未确认。请用 get_diary 核对，不要为了补写日记重新结算。"
                if simplified_chinese()
                else "DIARY_UNCONFIRMED | Check get_diary. Do not repeat the turn to write notes."
            )
    return diary_warning


async def _record_advance(ctx: Context, request: _Submission, result: str) -> None:
    gs = _get_game(ctx)
    # Clear stale camera events on successful turn advance
    advance = re.search(r"^Turn (\d+) -> (\d+)\b", result, re.MULTILINE)
    if advance and int(advance[2]) > int(advance[1]):
        _get_camera(ctx).clear()
        gs._end_turn_blocked = False
        # Update logger/spatial turn from result ("Turn X -> Y")
        new_turn = int(advance[2])
        gs._observed_turn = new_turn
        _get_logger(ctx).set_turn(new_turn)
        _get_spatial(ctx).set_turn(new_turn)
        heartbeat.write("playing", turn=new_turn)
        # Map capture — record terrain (first turn) + ownership delta
        if request.civ and request.seed is not None:
            try:
                mc = _get_map_capture(ctx)
                mc.bind_game(request.civ, request.seed)
                await mc.capture(gs.conn, new_turn)
            except Exception:
                log.debug("Map capture failed", exc_info=True)
    elif "Turn paused" in result or "World Congress fires" in result:
        gs._end_turn_blocked = True


async def _record_game_over(ctx: Context, turn: int) -> None:
    gs = _get_game(ctx)
    heartbeat.write("finished", turn=turn)
    try:
        gameover = gs._last_game_over
        if gameover is None:
            gameover = await gs.check_game_over()
        if gameover is not None:
            gs._last_game_over = gameover
            vtype = (
                gameover.victory_type.replace("VICTORY_", "").replace("_", " ").title()
            )
            await _get_logger(ctx).log_game_over(
                is_defeat=gameover.is_defeat,
                winner_civ=gameover.winner_name,
                winner_leader=gameover.winner_leader,
                victory_type=vtype,
                player_alive=gameover.player_alive,
            )
        else:
            log.error(
                "GAME OVER detected but no GameOverStatus available "
                "— outcome will be missing from log"
            )
    except Exception:
        log.warning("Failed to log game-over entry", exc_info=True)


async def _resolve_hang(gs: GameState, result: str) -> str:
    """Inspect a possible terminal result before any opt-in recovery."""
    # Log structured game-over entry.
    # Also check on HANG — the game may have ended during AI processing but
    # InGame Lua froze, so end_turn returned HANG instead of GAME OVER.
    # The GameCore fallback in check_game_over can detect this.
    if "GAME OVER" not in result:
        try:
            hang_check = await gs.check_game_over()
            if hang_check is not None:
                gs._last_game_over = hang_check
                vtype = (
                    hang_check.victory_type.replace("VICTORY_", "")
                    .replace("_", " ")
                    .title()
                )
                if hang_check.is_defeat:
                    result = (
                        f"GAME OVER — DEFEAT. {hang_check.winner_leader} "
                        f"of {hang_check.winner_name} won a {vtype} victory. "
                        f"The game has ended. No further actions are possible."
                    )
                else:
                    result = (
                        f"GAME OVER — VICTORY! You won a {vtype} victory! "
                        f"The game has ended."
                    )
        except BindingError:
            raise
        except Exception:
            log.debug("HANG game-over recheck failed", exc_info=True)

    if not result.startswith("HANG:"):
        return result
    match = re.match(r"^HANG:(\d+):([A-Za-z0-9_-]+)\|", result)
    if not match:
        return result
    turn, save = match.groups()
    exists = _hang_save_exists(save)
    if strict_mode() or not auto_recover_enabled():
        return _hang_help(result, exists)
    if not exists or gs._hang_retry_active:
        return result
    return await _recover_opt_in(gs, int(turn), save)


async def _reconnect_loaded_game(gs: GameState, identity: tuple[str, int]) -> bool:
    for _ in range(30):
        try:
            await gs.conn.reconnect()
            if gs.conn.gamecore_index is not None:
                break
        except ConnectionError:
            log.debug("Waiting for the game connection")
        await asyncio.sleep(1)
    else:
        return False
    for _ in range(3):
        try:
            if await gs.get_game_identity() == identity:
                return True
        except (OSError, LuaError, ValueError, EOFError):
            log.debug("Loaded game identity unavailable", exc_info=True)
        await asyncio.sleep(5)
    return False


async def _recover_opt_in(gs: GameState, turn: int, save: str) -> str:
    """Compatibility for explicitly opted-in, unbound evaluations only."""
    if strict_mode() or not auto_recover_enabled():
        return "TURN_CHECK_REQUIRED | No automatic restart."
    identity = gs._game_identity
    if not identity or not identity[0] or identity[0] == "unknown":
        return "TURN_CHECK_REQUIRED | Missing game identity. No restart or turn sent."
    gs._hang_retry_active = True
    try:
        for delay in (0, 15, 30):
            result = await game_launcher.restart_and_load(save)
            if _load_failed(result) or result.startswith("WAITING_FOR_USER|"):
                return result
            if not await _reconnect_loaded_game(gs, identity):
                return "TURN_CHECK_REQUIRED | Could not verify the loaded game. No turn sent."
            gs._pending_end_turn = False
            gs._pending_end_turn_from = None
            gs._end_turn_blocked = False
            if delay:
                await asyncio.sleep(delay)
            result = await gs.end_turn(expected_turn=turn)
            if not result.startswith("HANG:"):
                return result
        return f"TURN_CHECK_REQUIRED | AI processing stalled at turn {turn}. Check get_turn_status."
    except BindingError:
        raise
    except (OSError, LuaError, ValueError, EOFError, RuntimeError):
        log.exception("Opt-in recovery failed")
        return f"TURN_CHECK_REQUIRED | Unable to resume turn {turn}."
    finally:
        gs._hang_retry_active = False
