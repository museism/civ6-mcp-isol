"""Explicit game and save operations."""

import asyncio
import logging

from mcp.server.mcpserver import Context

from civ_mcp import game_launcher, load_screen
from civ_mcp.binding import strict_mode
from civ_mcp.tools.runtime import _get_game, _load_failed, _logged

log = logging.getLogger(__name__)


async def run_lua(ctx: Context, code: str, context: str = "gamecore") -> str:
    """Run arbitrary Lua code in the game. Advanced escape hatch — prefer built-in tools.

    Args:
        code: Lua code to execute. Use print() for output, end with print("---END---").
        context: "gamecore" (default) for read-only state queries.
                 "ingame" for commands and UI-dependent queries.

    Context differences:
      gamecore: Players[], GameInfo.*, Map.*, Game.* — safe read-only access.
                CANNOT use: UI.*, UnitManager.*, CityManager.*, notifications.
      ingame:   All APIs including UI.*, UnitManager.*, CityManager.*.
                Use for: moving units, setting research, diplomacy actions.

    Always use print() for output (not return).
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "run_lua", {"context": context}, lambda: gs.execute_lua(code, context)
    )


async def list_saves(ctx: Context) -> str:
    """List available save files (normal, autosave).

    Returns indexed list of saves. Use load_save(save_index=N) to load one.
    Call this before load_save to see what's available.
    """
    gs = _get_game(ctx)
    return await _logged(ctx, "list_saves", {}, gs.list_saves)


async def load_save(ctx: Context, save_index: int) -> str:
    """Load a save file by index from the most recent list_saves() result.

    Args:
        save_index: Index number from list_saves output (1-based)

    The game will reload entirely. Wait ~10 seconds after calling this,
    then use get_game_overview to verify the loaded state.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "load_save", {"save_index": save_index}, lambda: gs.load_save(save_index)
    )


async def load_game_save(ctx: Context, save_name: str) -> str:
    """Load a save file by name. No need to call list_saves first.

    Args:
        save_name: In bound mode use "0079" for turn 79 or a name from
                   list_saves. Other clients can also load "0_MCP_0079",
                   "AutoSave_0221" or "quicksave". A trailing ".Civ6Save"
                   is accepted.

    Uses Lua in-game and OCR only at a confirmed main menu. This tool
    never force-quits or relaunches an active game on failure. If the
    outcome is uncertain, check get_game_overview before retrying.
    On WAITING_FOR_USER|CONTINUE_GAME, tell the user to click 继续游戏
    on the leader screen. Wait for their reply, then verify the turn.
    普通读档失败时保留当前进程，不自动重启。
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "load_game_save",
        {"save_name": save_name},
        lambda: gs.load_game_save(save_name),
    )


async def kill_game(ctx: Context) -> str:
    """Kill the Civ 6 game process and wait for Steam to deregister.

    Only kills Civ 6 processes. Waits ~10 seconds for Steam to deregister
    so the game can be relaunched cleanly.
    """
    return await game_launcher.kill_game()


async def launch_game(ctx: Context) -> str:
    """Launch Civ 6 via Steam.

    Waits for the process and FireTuner port. Reuses a running game and
    never kills it. At the main menu use load_save_from_menu with the
    desired save name. GameCore and InGame appear only after loading.
    """
    return await game_launcher.launch_game()


async def load_save_from_menu(ctx: Context, save_name: str | None = None) -> str:
    """Navigate the main menu to load a save via OCR-guided clicking.

    Args:
        save_name: In bound mode use a turn like "0221" or an exact name
                   from list_saves. Defaults to the latest available autosave.

    Use at the main menu. Supports Windows OCR (including Simplified
    Chinese), macOS Vision and Linux Tesseract. Never restarts the game.

    After loading, wait ~10 seconds then call get_game_overview to verify.
    """
    result = await game_launcher.load_save_from_menu(save_name)
    if strict_mode() and not _load_failed(result):
        _get_game(ctx)._record_save_load(save_name or "latest")
    return result


async def restart_and_load(ctx: Context, save_name: str | None = None) -> str:
    """Full game recovery: kill, relaunch, and load a save.

    Args:
        save_name: In bound mode use a turn like "0221" or an exact name
                   from list_saves. Defaults to the latest available autosave.

    Only use when a forced restart was explicitly requested. Unsaved
    progress will be lost. Do not use as an automatic load fallback.
    1. Kills the game process
    2. Waits for Steam to deregister (~10s)
    3. Relaunches via Steam (~15-30s for process start + main menu)
    4. Navigates menus via OCR to load the save (~30-60s)

    After completion, wait ~10 seconds then call get_game_overview to verify.
    """
    gs = _get_game(ctx)
    identity_before = gs._game_identity

    result = await game_launcher.restart_and_load(save_name)

    if result.startswith(load_screen.WAITING_FOR_USER):
        gs._record_save_load(save_name or "latest")
        return result
    if _load_failed(result):
        return result

    # An explicit restart authorizes one restart, even when the user is
    # loading a different game or the identity takes a few seconds to settle.
    conn = gs.conn
    for _ in range(30):
        try:
            await conn.reconnect()
            if conn.gamecore_index is not None and conn.ingame_index is not None:
                break
        except ConnectionError:
            pass
        await asyncio.sleep(1)
    else:
        return f"FAILED: Could not verify an active game after restarting. {result}"

    gs._record_save_load(save_name or "latest")
    if identity_before is not None:
        try:
            actual = await gs.get_game_identity()
            if actual != identity_before:
                return f"{result} | WARNING: Game identity changed. Verify with get_game_overview before playing."
        except Exception:
            log.debug("Post-load identity check failed", exc_info=True)
    return result
