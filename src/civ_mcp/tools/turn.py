"""Turn status, overview, interruption recovery and diary access."""

import logging

from mcp.server.mcpserver import Context

from civ_mcp import heartbeat
from civ_mcp import lua as lq
from civ_mcp import narrate as nr
from civ_mcp.binding import BindingError
from civ_mcp.connection import LuaError
from civ_mcp.diary import diary_path as _diary_path
from civ_mcp.diary import format_diary_entry as _format_diary_entry
from civ_mcp.settings import simplified_chinese
from civ_mcp.tools.runtime import (
    _get_game,
    _get_logger,
    _get_spatial,
    _logged,
    _narrate,
)

log = logging.getLogger(__name__)


async def get_turn_status(ctx: Context) -> str:
    """Check end_turn after a timeout without submitting, skipping or dismissing.

    Reports the UI and simulation turns, pending MCP dispatch, native player
    control and current blocker. LUA_REPLIED confirms the Lua call returned,
    not that the turn ended. Follow the returned guidance before any retry.
    """
    from civ_mcp.end_turn import describe_turn_status

    return await _logged(
        ctx, "get_turn_status", {}, lambda: describe_turn_status(_get_game(ctx))
    )


async def recover_turn(ctx: Context) -> str:
    """Recover from interrupted turns without submitting a new turn.

    After a timeout first check get_turn_status. If stuck, call recover_turn once.
    It waits briefly, rechecks native control, and can close verified reports,
    a farewell or an idle leader overview. It never sends an answer, loads a save,
    restarts the game, skips units or issues orders. For TURN_ADVANCED call
    end_turn() with no notes to collect the report. For local control, review
    get_game_overview and remaining orders. Stop on WAITING_FOR_USER.
    """
    from civ_mcp.turn_recovery import recover_turn as recover

    return await _logged(ctx, "recover_turn", {}, lambda: recover(_get_game(ctx)))


async def get_game_overview(ctx: Context) -> str:
    """Get a high-level summary of the current game state.

    Returns turn number, civilization, yields (gold/science/culture/faith),
    current research and civic, and counts of cities and units.
    Call this first to orient yourself. TURN_CHANGED means the UI and simulation
    are out of sync. Follow the report before issuing orders or skipping units.
    WAITING_FOR_USER|CONTINUE_GAME means
    ask the user to click 继续游戏 once and wait for their reply before retrying.
    """
    gs = _get_game(ctx)

    async def _run():
        ov = await gs.get_game_overview()
        if ov.core_turn is not None and ov.core_turn != ov.turn:
            return nr.narrate_overview(ov, zh=simplified_chinese())
        logger = _get_logger(ctx)
        logger.set_turn(ov.turn)
        spatial = _get_spatial(ctx)
        spatial.set_turn(ov.turn)
        try:
            civ, seed = await gs.get_game_identity()
            logger.bind_game(civ, seed)
            spatial.bind_game(civ, seed)
            heartbeat.bind_game(civ, seed)
            gs.spatial = spatial
        except BindingError:
            raise
        except Exception:
            log.debug("Overview telemetry identity unavailable", exc_info=True)
        if ov.core_turn == ov.turn:
            gs._observed_turn = ov.turn
        # Seed revealed tiles for visibility diff (once per session)
        if not spatial._revealed_seeded:
            try:
                seed_lines = await gs.conn.execute_read(
                    lq.build_revealed_tiles_seed_query()
                )
                seed_tiles = lq.parse_revealed_tiles_seed(seed_lines)
                spatial.seed_revealed(seed_tiles)
                log.info(
                    "Seeded spatial tracker with %d revealed tiles", len(seed_tiles)
                )
            except BindingError:
                raise
            except Exception:
                log.debug("Failed to seed revealed tiles", exc_info=True)
        zh = simplified_chinese()
        text = nr.narrate_overview(ov, zh=zh)
        pending = gs._pending_end_turn_from
        if isinstance(gs._unreported_advance, tuple) or (
            isinstance(pending, int) and gs._pending_end_turn and ov.turn > pending
        ):
            if isinstance(gs._unreported_advance, tuple):
                pending = gs._unreported_advance[0]
            text += (
                f"\nTURN_ADVANCED | 第 {pending} 回合已推进。先调用一次 end_turn 补齐上回合报告，"
                "此调用不会提交新回合。随后再处理新回合的单位。"
                if zh
                else f"\nTURN_ADVANCED | Call end_turn once to collect the pending report for turn {pending} "
                "before issuing orders. This will not submit another turn."
            )
        elif gs._pending_end_turn:
            text += (
                "\nTURN_PENDING | 尚有结算请求待核实。先查 get_turn_status，不要重复提交或跳过单位。"
                if zh
                else "\nTURN_PENDING | Check get_turn_status before issuing orders. Do not resubmit or skip units."
            )
        # Check for game-over state
        gameover = await gs.check_game_over()
        if gameover is not None:
            gs._last_game_over = gameover
            vtype = (
                gameover.victory_type.replace("VICTORY_", "").replace("_", " ").title()
            )
            if zh:
                text += "\n\n" + nr.narrate_game_over_zh(gameover)
            elif gameover.is_defeat:
                text += (
                    f"\n\n*** GAME OVER — DEFEAT ***\n"
                    f"{gameover.winner_leader} of {gameover.winner_name} won a {vtype} victory.\n"
                    f"No further actions are possible."
                )
            else:
                text += f"\n\n*** GAME OVER — VICTORY ***\nYou won a {vtype} victory!"
            try:
                await logger.log_game_over(
                    is_defeat=gameover.is_defeat,
                    winner_civ=gameover.winner_name,
                    winner_leader=gameover.winner_leader,
                    victory_type=vtype,
                    player_alive=gameover.player_alive,
                )
            except Exception:
                log.warning("Failed to log game-over in overview", exc_info=True)
        return text

    return await _logged(ctx, "get_game_overview", {}, _run)


async def get_notifications(ctx: Context) -> str:
    """Get all active game notifications.

    Shows action-required items (need your decision) and informational
    notifications. Action-required items include which MCP tool to use
    to resolve them. Call this to check what needs attention without
    ending the turn.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_notifications",
        {},
        lambda: _narrate(gs.get_notifications, nr.narrate_notifications),
    )


async def get_diary(
    ctx: Context,
    last_n: int = 5,
    turn: int | None = None,
    from_turn: int | None = None,
    to_turn: int | None = None,
) -> str:
    """Read diary entries for game memory.

    Args:
        last_n: Number of most recent entries to return (default 5, max 50).
                Used when turn/from_turn/to_turn are not specified.
        turn: Return the single entry for this turn number.
        from_turn: Return entries from this turn onward (inclusive).
        to_turn: Return entries up to this turn (inclusive).

    Verifies the current game. In a bound workspace only the diary of this
    thread's game is accessible, including after restarting the MCP server.

    Call this at the start of a session or after context compaction to
    restore strategic memory from previous turns.
    """
    gs = _get_game(ctx)
    try:
        civ_type, seed = await gs.get_game_identity()
    except BindingError:
        raise
    except (LuaError, OSError, EOFError, ValueError, IndexError):
        return "Could not detect current game. Is the game running?"

    run_id = _get_logger(ctx).session_id
    path = _diary_path(civ_type, seed, run_id)
    if not path.exists():
        return f"No diary entries yet for this game ({civ_type}, seed {seed})."

    entries = gs.diary_index.entries(
        path, last_n=last_n, turn=turn, from_turn=from_turn, to_turn=to_turn
    )

    if not entries:
        return "No diary entries match the query."

    return "\n\n".join(_format_diary_entry(e) for e in entries)


async def dismiss_popup(ctx: Context) -> str:
    """Identify open panels and close verified informational popups only.

    Safe to check for a natural wonder or disaster report during a pending turn.
    A verified idle leader overview uses its normal close button.
    Dialogue, trade, voting, and confirmation screens are left to the player.
    If WAITING_FOR_USER is returned, stop and ask the user to inspect the screen.
    """
    gs = _get_game(ctx)
    return await _logged(ctx, "dismiss_popup", {}, gs.dismiss_popup)
