"""Shared services, logging and runtime boundaries for the MCP handlers."""

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.mcpserver import Context

from civ_mcp import game_launcher, heartbeat
from civ_mcp.binding import BindingError, current_scope, strict_mode
from civ_mcp.connection import LuaError
from civ_mcp.game_over_watchdog import GameOverWatchdog
from civ_mcp.game_state import GameState
from civ_mcp.logger import GameLogger
from civ_mcp.map_capture import MapCapture
from civ_mcp.orders import PLAYER_ORDERS
from civ_mcp.settings import AUTO_RECOVER_ENV, auto_recover_enabled
from civ_mcp.spatial import SpatialTracker
from civ_mcp.spectator import CameraController

log = logging.getLogger(__name__)


def _load_failed(result: str) -> bool:
    """True when load_game_save reported that nothing is loading."""
    return result.startswith(("FAILED", "Error", "ERR", "ABORTED")) or any(
        marker in result for marker in ("| Load: FAILED", "| Load: Error", "| ABORTED:")
    )


def _get_game(ctx: Context) -> GameState:
    return ctx.request_context.lifespan_context.game


def _get_logger(ctx: Context) -> GameLogger:
    return ctx.request_context.lifespan_context.logger


def _get_camera(ctx: Context) -> CameraController:
    return ctx.request_context.lifespan_context.camera


def _get_spatial(ctx: Context) -> SpatialTracker:
    return ctx.request_context.lifespan_context.spatial


def _get_map_capture(ctx: Context) -> MapCapture:
    return ctx.request_context.lifespan_context.map_capture


def _get_watchdog(ctx: Context) -> GameOverWatchdog:
    return ctx.request_context.lifespan_context.watchdog


def _param_summary(params: dict[str, Any]) -> str:
    """Compact one-line summary of tool params for console logging."""
    if not params:
        return ""
    parts = []
    for k, v in params.items():
        s = str(v)
        if len(s) > 40:
            s = s[:37] + "..."
        parts.append(f"{k}={s}")
    return " ".join(parts)


def _result_summary(result: str) -> str:
    """First meaningful line of a result, truncated."""
    line = result.split("\n", 1)[0].strip()
    return line[:120] + "..." if len(line) > 120 else line


# Consecutive tool calls that must fail to reach the game before the server
# treats it as crashed.
_CONN_ERROR_THRESHOLD = 5

_NOT_RESTARTED = (
    "Nothing was restarted: the server only kills and relaunches the game "
    f"by itself when {AUTO_RECOVER_ENV}=1 is set."
)


def _connection_lost_help(error: str, failures: int, turn: Any) -> str:
    """What to do when the game stays unreachable and auto-recovery is off."""
    if strict_mode():
        return f"{error}\n暂时无法连接本局，未自动重启。请确认游戏已进入原局，再调用 get_game_overview。"
    save = None
    try:
        from civ_mcp.autosave import get_autosave_for_turn, get_latest_autosave

        save = get_autosave_for_turn(int(turn)) if turn else get_latest_autosave()
    except Exception:
        log.debug("Could not work out a recovery save", exc_info=True)
    restart = (
        f'restart_and_load("{save}") kills it, relaunches it and loads that save'
        if save
        else "restart_and_load() kills it, relaunches it and loads the most "
        "recent autosave"
    )
    return (
        f"{error}\n\n"
        f"The game has not answered {failures} tool calls in a row. "
        f"{_NOT_RESTARTED}\n"
        "To reconnect: check that Civilization VI is running with "
        "EnableTuner=1 and that a game is loaded (not the main menu), then "
        "call any tool again — the connection is retried on every call.\n"
        f"If the game has crashed or frozen: {restart} "
        "(anything since that save is lost)."
    )


def _hang_help(hang_result: str, save_exists: bool) -> str:
    """Turn end_turn's internal ``HANG:{turn}:{save}|...`` marker into advice
    for when auto-recovery is off."""
    marker = hang_result.split("|", 1)[0]
    _, turn, save = marker.split(":")
    if strict_mode():
        advice = (
            f"本局存档为 {save}。" if save_exists else "请用 list_saves 核对本局存档。"
        )
        return (
            f"第 {turn} 回合仍未结束。请检查 get_pending_diplomacy、get_pending_trades 和弹窗，"
            f"再用 end_turn 继续等待。{advice}未自动重启，只有用户明确要求时才可强制重启。"
        )
    missing = (
        ""
        if save_exists
        else " That save file was not found — call list_saves to pick another."
    )
    return (
        f"End turn requested, but the turn is still {turn} and nothing is "
        "blocking it: AI turn processing appears stuck. "
        f"{_NOT_RESTARTED}\n"
        "A long AI turn can look like this. Call end_turn again to keep "
        "waiting, and check get_pending_diplomacy and dismiss_popup.\n"
        f'If the game is frozen: restart_and_load("{save}") kills it, '
        "relaunches it and loads the autosave for this turn." + missing
    )


def _hang_save_exists(save: str) -> bool:
    """MCP saves (0_MCP_*) live in SINGLE_SAVE_DIR, game autosaves in SAVE_DIR."""
    if (scope := current_scope()) is not None:
        from civ_mcp.autosave import resolve_bound_save

        try:
            return resolve_bound_save(save, scope) == save
        except ValueError:
            return False
    return any(
        os.path.exists(os.path.join(d, f"{save}.Civ6Save"))
        for d in (game_launcher.SINGLE_SAVE_DIR, game_launcher.SAVE_DIR)
    )


async def _logged(
    ctx: Context,
    tool_name: str,
    params: dict[str, Any],
    fn: Callable[[], Awaitable[str]],
    *,
    tiles: set[tuple[int, int]] | None = None,
) -> str:
    """Run a tool function with timing, error handling, and logging."""
    logger = _get_logger(ctx)
    turn = logger._turn or "?"
    start = time.monotonic()
    try:
        result = await fn()
    except asyncio.CancelledError:
        if tool_name in {"end_turn", "recover_turn"}:
            from civ_mcp.turn_observation import request_state

            elapsed = int((time.monotonic() - start) * 1000)
            state = request_state(_get_game(ctx))
            try:
                async with asyncio.timeout(0.5):
                    await logger.log_tool_call(
                        tool_name,
                        {},
                        f"Error: TURN_INTERRUPTED | MCP={state}",
                        elapsed,
                    )
            except (OSError, RuntimeError):
                log.warning("Interrupted end_turn at %s after %d ms", state, elapsed)
        raise
    except (LuaError, ValueError) as e:
        if isinstance(e, LuaError) and tool_name in {"end_turn", "recover_turn"}:
            result = f"TURN_CHECK_REQUIRED | {e}. Check get_turn_status before issuing orders. Do not resubmit."
        elif isinstance(e, LuaError) and tool_name in PLAYER_ORDERS | {
            "respond_to_trade",
            "respond_to_diplomacy",
            "city_attack",
            "resolve_city_capture",
            "queue_wc_votes",
        }:
            result = f"ACTION_UNCONFIRMED | {e}. Check the game state before another order. No command replayed."
        else:
            result = f"Error: {e}"
        ms = int((time.monotonic() - start) * 1000)
        log.info(
            "[T%s] %s(%s) ERR %dms: %s",
            turn,
            tool_name,
            _param_summary(params),
            ms,
            _result_summary(result),
        )
        await logger.log_error(tool_name, result)
        return result
    except ConnectionError as e:
        result = str(e)
        ms = int((time.monotonic() - start) * 1000)
        log.info(
            "[T%s] %s(%s) ERR %dms: %s",
            turn,
            tool_name,
            _param_summary(params),
            ms,
            _result_summary(result),
        )
        await logger.log_error(tool_name, result)

        # A load can drop the connection as the old session exits. Never
        # turn a failed verification into permission to kill the game.
        if tool_name in {
            "load_save",
            "load_game_save",
            "get_turn_status",
            "recover_turn",
        }:
            return result

        # Connection-loss recovery: after consecutive failures,
        # the game has likely crashed. With CIV_MCP_AUTO_RECOVER set,
        # auto-restart from autosave; otherwise say how to recover and
        # leave the game process alone.
        app = ctx.request_context.lifespan_context
        app.connection_errors = getattr(app, "connection_errors", 0) + 1
        if app.connection_errors >= _CONN_ERROR_THRESHOLD:
            if strict_mode() or not auto_recover_enabled():
                return _connection_lost_help(
                    result, app.connection_errors, logger._turn
                )
            log.error(
                "CONNECTION RECOVERY: %d consecutive connection failures "
                "— triggering restart_and_load",
                app.connection_errors,
            )
            app.connection_errors = 0
            try:
                from civ_mcp.autosave import get_autosave_for_turn, get_latest_autosave

                turn_num = logger._turn
                save = (
                    get_autosave_for_turn(int(turn_num))
                    if turn_num
                    else get_latest_autosave()
                )
                restart_result = await game_launcher.restart_and_load(save)
                log.info("CONNECTION RECOVERY: %s", restart_result)
                if _load_failed(restart_result) or restart_result.startswith(
                    "WAITING_FOR_USER|"
                ):
                    return restart_result
                gs = _get_game(ctx)
                for rc_attempt in range(30):
                    try:
                        await gs.conn.reconnect()
                        if gs.conn.gamecore_index is not None:
                            log.info("CONNECTION RECOVERY: reconnected")
                            break
                    except ConnectionError:
                        pass
                    await asyncio.sleep(1)
            except BindingError:
                raise
            except Exception:
                log.exception("CONNECTION RECOVERY: restart failed")

        return result
    if tool_name in {"load_save", "load_game_save"} and _load_failed(result):
        await logger.log_error(tool_name, result)
        return result
    # Success — reset connection error counter + refresh heartbeat
    ctx.request_context.lifespan_context.connection_errors = 0
    phase = (
        "waiting_for_user"
        if result.startswith(("WAITING_FOR_USER|", "Turn paused — WAITING_FOR_USER|"))
        else "playing"
    )
    heartbeat.write(phase, turn=turn or 0)
    ms = int((time.monotonic() - start) * 1000)
    log.info(
        "[T%s] %s(%s) OK %dms: %s",
        turn,
        tool_name,
        _param_summary(params),
        ms,
        _result_summary(result),
    )
    await logger.log_tool_call(tool_name, params, result, ms)
    try:
        await _get_spatial(ctx).record(tool_name, params, result, ms, tiles=tiles)
    except BindingError:
        raise
    except Exception:
        log.debug("Spatial telemetry unavailable after %s", tool_name, exc_info=True)
    return result


async def _narrate(
    query_fn: Callable[[], Awaitable[Any]], narrate_fn: Callable[..., str]
) -> str:
    """Helper: call a query function then narrate the result."""
    data = await query_fn()
    return narrate_fn(data)
