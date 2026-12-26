"""Unit orders, spies and promotions."""

import logging
from typing import Any

from mcp.server.mcpserver import Context

from civ_mcp import archaeology
from civ_mcp import narrate as nr
from civ_mcp.binding import BindingError
from civ_mcp.connection import LuaError
from civ_mcp.settings import simplified_chinese
from civ_mcp.tools.runtime import _get_camera, _get_game, _logged

log = logging.getLogger(__name__)


async def get_units(ctx: Context) -> str:
    """List all your units with position, type, movement, and health.

    Use the full id for actions. READY indicates active movement orders are possible.
    QUEUE_EMPTY explicitly confirms an empty route on that frame. READY alone
    does not establish this. Preserve ROUTE_QUEUED and QUEUE_UNKNOWN orders.
    Units may retain movement points without requiring orders.
    Consumed units (e.g. settlers that founded cities) are excluded.
    """
    gs = _get_game(ctx)
    unit_tiles: set[tuple[int, int]] = set()

    async def _run():
        units = await gs.get_units()
        unit_tiles.update((u.x, u.y) for u in units if u.x >= 0)
        try:
            threats = await gs.get_threat_scan()
        except BindingError:
            raise
        except (LuaError, OSError, EOFError, ValueError, IndexError):
            log.debug("Threat scan unavailable", exc_info=True)
            threats = None
        trade_status = None
        if any(unit.unit_type == "UNIT_TRADER" for unit in units):
            try:
                trade_status = await gs.get_trade_routes()
            except BindingError:
                raise
            except Exception:
                log.debug("Trade routes unavailable for unit overview", exc_info=True)
        result = nr.narrate_units(units, threats, trade_status, zh=simplified_chinese())
        if any(unit.unit_type == "UNIT_ARCHAEOLOGIST" for unit in units):
            choice = await archaeology.read_choice(gs.conn, gs.artifact_review)
            if choice:
                return choice + "\n" + result
        return result

    return await _logged(ctx, "get_units", {}, _run, tiles=unit_tiles)


async def get_spies(ctx: Context) -> str:
    """List all your spy units with position, rank, city, and available missions.

    Shows each spy's composite id (needed for spy_action), current location,
    rank (Recruit/Agent/Special Agent/Senior Agent), XP, and which operations
    are available at their current position.

    Note: offensive missions only become available once the spy has physically
    arrived in the target city. Use spy_action with action='travel' first.
    """
    gs = _get_game(ctx)

    async def _run():
        spies = await gs.get_spies()
        return nr.narrate_spies(spies)

    return await _logged(ctx, "get_spies", {}, _run)


async def spy_action(
    ctx: Context,
    unit_id: int,
    action: str,
    target_x: int,
    target_y: int,
) -> str:
    """Send a spy to a city or launch a spy mission.

    Args:
        unit_id: The spy's composite ID (from get_spies output)
        action: 'travel' to move spy to a city, or a mission type to launch a mission.
            Mission types: COUNTERSPY, GAIN_SOURCES, SIPHON_FUNDS, STEAL_TECH_BOOST,
            SABOTAGE_PRODUCTION, GREAT_WORK_HEIST, RECRUIT_PARTISANS,
            NEUTRALIZE_GOVERNOR, FABRICATE_SCANDAL
        target_x: X coordinate of the target city tile
        target_y: Y coordinate of the target city tile

    Travel notes:
        - Valid targets: your own cities and city-states only.
        - Allied civ cities are NOT valid travel targets.
        - Travel is queued end-of-turn; spy position updates after turn ends.

    Mission notes:
        - Spy must be physically IN the target city to launch any offensive mission.
        - Use 'travel' first, then end the turn, then launch the mission.
        - COUNTERSPY defends your own city (spy must be in your city).
        - get_spies shows which ops are available at the spy's current location.
    """
    gs = _get_game(ctx)
    params = {
        "unit_id": unit_id,
        "action": action,
        "target_x": target_x,
        "target_y": target_y,
    }

    async def _run():
        if action.lower() == "travel":
            return await gs.spy_travel(unit_id, target_x, target_y)
        return await gs.spy_mission(unit_id, action.upper(), target_x, target_y)

    result = await _logged(ctx, "spy_action", params, _run)
    _get_camera(ctx).push(target_x, target_y, f"spy {action}")
    return result


async def get_unit_promotions(ctx: Context, unit_id: int) -> str:
    """List available promotions for a unit.

    Args:
        unit_id: The unit's composite ID (from get_units output)

    Shows promotions filtered by the unit's promotion class.
    Only units with enough XP will have promotions available.
    """
    gs = _get_game(ctx)

    async def _run():
        status = await gs.get_unit_promotions(unit_id)
        return nr.narrate_unit_promotions(status)

    return await _logged(ctx, "get_unit_promotions", {"unit_id": unit_id}, _run)


async def promote_unit(ctx: Context, unit_id: int, promotion_type: str) -> str:
    """Apply a promotion to a unit.

    Args:
        unit_id: The unit's composite ID (from get_units output)
        promotion_type: e.g. PROMOTION_BATTLECRY, PROMOTION_TORTOISE

    Use get_unit_promotions first to see available options.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "promote_unit",
        {"unit_id": unit_id, "promotion_type": promotion_type},
        lambda: gs.promote_unit(unit_id, promotion_type),
    )


async def upgrade_unit(ctx: Context, unit_id: int) -> str:
    """Upgrade a unit to its next type (e.g. Slinger -> Archer).

    Args:
        unit_id: The unit's composite ID (from get_units output)

    Requires the right technology, enough gold, and the unit must have
    moves remaining. The unit's movement is consumed by upgrading.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "upgrade_unit", {"unit_id": unit_id}, lambda: gs.upgrade_unit(unit_id)
    )


async def unit_action(
    ctx: Context,
    unit_id: int,
    action: str,
    target_x: int | None = None,
    target_y: int | None = None,
    improvement: str | None = None,
    artifact_choice: str | None = None,
) -> str:
    """Issue a command to a unit.

    Args:
        unit_id: The unit's composite ID (from get_units output)
        action: One of: move, attack, fortify, skip, found_city, improve, repair, remove_improvement, remove_feature, build_route, automate, heal, alert, sleep, delete, trade_route, activate, sacrifice_charges, teleport, spread_religion, excavate, choose_artifact
        target_x: Target X coordinate (required for move/attack/trade_route/teleport)
        target_y: Native tile Y, increasing northward (required for move/attack/trade_route/teleport)
        improvement: Improvement type for builders (required for improve), e.g.
            IMPROVEMENT_FARM, IMPROVEMENT_MINE, IMPROVEMENT_QUARRY,
            IMPROVEMENT_PLANTATION, IMPROVEMENT_CAMP, IMPROVEMENT_PASTURE,
            IMPROVEMENT_FISHING_BOATS, IMPROVEMENT_LUMBER_MILL
        artifact_choice: Exact value from get_units for choose_artifact. An archaeologist
            can use excavate on a valid site. Review the resulting choice separately.

    For move/attack: provide target_x and target_y.
    For trade_route: provide target_x and target_y of destination city.
    For teleport: provide target_x and target_y of destination city. Traders only, must be idle (not on active route).
    For improve: provide improvement name. Builder must be on the tile.
    For repair: repairs a pillaged improvement on the builder's current tile. No improvement name needed.
    For remove_improvement: demolishes an intact improvement on the builder's current tile (e.g. to replace a farm with a mine). Costs one charge.
    For activate, verify the individual and the current tile with get_gp_advisor.
    For sacrifice_charges: Royal Society builder sacrifice — spends ALL builder charges to boost a district project (2% of cost per charge). Builder must be on the district tile.
    For spread_religion: spreads religion at current tile. Missionaries/Apostles only.
    For build_route: builds road/railroad on current tile. Military Engineers only. No charges used; costs 1 Iron + 1 Coal per railroad tile.
    For fortify/skip/found_city/automate/heal/alert/sleep/delete: no target needed.
    heal = fortify until healed (auto-wake at full HP).
    alert = sleep but auto-wake when enemy enters sight range.
    delete = permanently disband the unit.
    """
    gs = _get_game(ctx)
    params: dict[str, Any] = {"unit_id": unit_id, "action": action}
    if target_x is not None:
        params["target_x"] = target_x
    if target_y is not None:
        params["target_y"] = target_y
    if improvement:
        params["improvement"] = improvement

    async def _run():
        if artifact_choice is not None and action != "choose_artifact":
            return "Error: artifact_choice is only valid for choose_artifact."
        match action.lower():
            case "excavate":
                return await archaeology.excavate(gs.conn, unit_id, gs.artifact_review)
            case "choose_artifact":
                return await archaeology.choose(
                    gs.conn, unit_id, artifact_choice or "", gs.artifact_review
                )
            case "move":
                if target_x is None or target_y is None:
                    return "Error: move requires target_x and target_y"
                return await gs.move_unit(unit_id, target_x, target_y)
            case "attack":
                if target_x is None or target_y is None:
                    return "Error: attack requires target_x and target_y"
                return await gs.attack_unit(unit_id, target_x, target_y)
            case "fortify":
                return await gs.fortify_unit(unit_id)
            case "skip":
                return await gs.skip_unit(unit_id)
            case "found_city":
                return await gs.found_city(unit_id)
            case "improve":
                if not improvement:
                    return "Error: improve requires improvement name (e.g. IMPROVEMENT_FARM). To repair a pillaged improvement, use action='repair' instead."
                return await gs.improve_tile(unit_id, improvement)
            case "repair":
                return await gs.repair_improvement(unit_id)
            case "remove_improvement":
                return await gs.remove_improvement(unit_id)
            case "remove_feature":
                return await gs.remove_feature(unit_id)
            case "build_route":
                return await gs.build_route(unit_id)
            case "automate":
                return await gs.automate_explore(unit_id)
            case "heal":
                return await gs.heal_unit(unit_id)
            case "alert":
                return await gs.alert_unit(unit_id)
            case "sleep":
                return await gs.sleep_unit(unit_id)
            case "delete":
                return await gs.delete_unit(unit_id)
            case "trade_route":
                if target_x is None or target_y is None:
                    return "Error: trade_route requires target_x and target_y of destination city"
                return await gs.make_trade_route(unit_id, target_x, target_y)
            case "activate":
                return await gs.activate_great_person(unit_id)
            case "sacrifice_charges":
                return await gs.sacrifice_builder_charges(unit_id)
            case "spread_religion":
                return await gs.spread_religion(unit_id)
            case "teleport":
                if target_x is None or target_y is None:
                    return "Error: teleport requires target_x and target_y of the destination city"
                return await gs.teleport_to_city(unit_id, target_x, target_y)
            case _:
                return f"Error: Unknown action '{action}'. Valid: move, attack, fortify, skip, found_city, improve, repair, remove_improvement, remove_feature, build_route, automate, heal, alert, sleep, delete, trade_route, activate, sacrifice_charges, teleport, spread_religion, excavate, choose_artifact"

    result = await _logged(ctx, "unit_action", params, _run)
    if (
        action.lower() in ("move", "attack", "trade_route", "teleport")
        and not any(
            s in result
            for s in (
                "Error:",
                "_UNCONFIRMED",
                "NO_DISPLACEMENT",
                "UNEXPECTED_DISPLACEMENT",
                "ROUTE_QUEUED",
                "NO_STEP_THIS_TURN",
                "ORDER_PAUSED",
                "TURN_CHANGED",
                "WAITING_FOR_USER",
            )
        )
        and target_x is not None
        and target_y is not None
    ):
        _get_camera(ctx).push(target_x, target_y, f"{action}→({target_x},{target_y})")
    return result


async def skip_remaining_units(ctx: Context) -> str:
    """Skip all units that still have moves remaining.

    Consumes remaining movement for every unit this turn. Does not issue
    fortify, heal, sleep or route cancellation orders. Use only when intended.
    Never use this to recover a turn mismatch or while a report is open.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "skip_remaining_units", {}, lambda: gs.skip_remaining_units()
    )
