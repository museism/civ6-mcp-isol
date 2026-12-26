"""Bounded, read-only checks for operations that resolve on a later frame."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from civ_mcp import lua as lq
from civ_mcp.binding import BindingError
from civ_mcp.combat import CombatFrame, CombatOrigin
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.lua._helpers import MOVE_POINTS
from civ_mcp.lua.charges import read_charge
from civ_mcp.lua.combat_events import CombatWatch
from civ_mcp.lua.movement import queued_move_query
from civ_mcp.unit_roster import movement_after_order

log = logging.getLogger(__name__)


async def observe(
    read: Callable[[], Awaitable[list[str]]],
    pending: Callable[[list[str]], bool],
    *,
    delays: tuple[float, ...] = (0.05, 0.15, 0.3),
) -> list[str]:
    """Retry only a recognized transitional observation, never the original action."""
    for delay in (0.0, *delays):
        if delay:
            await asyncio.sleep(delay)
        try:
            lines = await read()
        except BindingError:
            raise
        except (LuaError, OSError, EOFError, RuntimeError):
            log.debug("Action readback unavailable", exc_info=True)
            return []
        if not lines or not pending(lines):
            break
    return lines


@dataclass(frozen=True)
class Position:
    x: int
    y: int
    moves: float


def _position(lines: list[str]) -> Position | None:
    positions = [line for line in lines if line.startswith("POS|")]
    if len(positions) != 1 or any(line.startswith("ERR:") for line in lines):
        return None
    match = re.fullmatch(rf"POS\|([0-9]+)\|([0-9]+)\|({MOVE_POINTS})", positions[0])
    return Position(int(match[1]), int(match[2]), float(match[3])) if match else None


async def check_move(
    conn: GameConnection, order: str, unit_id: int, x: int, y: int
) -> tuple[str, Position | None]:
    """Report the observed tile, never substitute the requested destination."""
    origin = re.search(r"\|from:(\d+),(\d+)\|unit:(\d+)$", order)
    if not origin:
        return order + "|MOVE_UNCONFIRMED: check get_units before issuing orders.", None
    old_x, old_y, observed_id = map(int, origin.groups())
    if unit_id >= 65536 and observed_id != unit_id:
        return order + "|STALE_UNIT: refresh get_units.", None
    stamp = re.search(r"\|frame:(\d+),(\d+)\|from:", order)
    frame = (int(stamp[1]), int(stamp[2])) if stamp else None
    query = lq.build_unit_position_query(observed_id, x, y, frame=frame)

    def in_progress(lines: list[str]) -> bool:
        point = _position(lines)
        return bool(point and (point.x, point.y) != (x, y) and point.moves > 0)

    # Long routes can be animated over several frames. Wait longer only
    # while the unit has yet to leave its origin. Never resubmit the move.
    lines = await observe(lambda: conn.execute_read(query), in_progress)
    initial = _position(lines)
    if initial and (initial.x, initial.y) == (old_x, old_y) and initial.moves > 0:
        await asyncio.sleep(0.6)
        lines = await observe(
            lambda: conn.execute_read(query), in_progress, delays=(0.9,)
        )
    point = _position(lines)
    if not point:
        detail = next((line[4:] for line in lines if line.startswith("ERR:")), "")
        return (
            order + f"|MOVE_UNCONFIRMED {detail} | Refresh get_units. Do not resend.",
            None,
        )
    queue = None
    if frame and (point.x, point.y) == (old_x, old_y) and point.moves > 0:
        # The destination can be enqueued before the first animation. If
        # neither side has acknowledged movement, sample the core once more.
        probe = queued_move_query(observed_id, *frame)
        queue = await observe(
            lambda: conn.execute_write(probe), lambda _: False, delays=()
        )
        if queue == ["MOVE_QUEUE|NONE"]:
            await asyncio.sleep(0.8)
            late = await observe(
                lambda: conn.execute_read(query), in_progress, delays=(1.2,)
            )
            point = _position(late)
            if not point:
                return (
                    order
                    + "|MOVE_UNCONFIRMED | No reliable final position. Do not resend.",
                    None,
                )
            lines = late
    # A simulation receipt establishes position, but it can truncate
    # movement points on a road. Use the roster's own matched UI reading.
    precise = None
    display = f"{point.moves:g}"
    sources = [row for row in lines if row.startswith("POS_SOURCE|")]
    if frame and sources:
        tag = rf"POS_SOURCE\|{frame[0]}\|{frame[1]}\|{observed_id}\|([0-9]+)"
        stamp_hp = re.fullmatch(tag, sources[0]) if len(sources) == 1 else None
        if not stamp_hp:
            return (
                order + "|MOVE_UNCONFIRMED | Unit frame changed. No repeat order.",
                None,
            )
        try:
            precise = await movement_after_order(
                conn,
                *frame,
                observed_id,
                point.x,
                point.y,
                int(stamp_hp[1]),
                point.moves,
            )
        except LuaError as exc:
            return order + f"|MOVE_UNCONFIRMED | {exc}. Do not resend.", None
        if precise:
            point = Position(point.x, point.y, precise.moves)
            display = f"{point.moves:g}"
        else:
            display = "pending (check get_units, preserve route)"
    result = order + f"|now_at:{point.x},{point.y}|moves_left:{display}"
    if (point.x, point.y) == (old_x, old_y):
        if frame:
            state = [f"MOVE_QUEUE|{precise.goal}"] if precise else queue
            if state == [f"MOVE_QUEUE|{x},{y}"]:
                return (
                    result
                    + "|ROUTE_QUEUED | Destination confirmed in the game queue. Still at origin. Do not resend or redirect.",
                    None,
                )
            if state == ["MOVE_FRAME_CHANGED"]:
                return (
                    result
                    + "|TURN_CHANGED | No further movement. Check get_game_overview.",
                    None,
                )
        hint = next((s.split("|", 2)[-1] for s in lines if s.startswith("DIAG|")), "")
        return (
            result
            + f"|NO_DISPLACEMENT {hint} | queue={'empty' if queue == ['MOVE_QUEUE|NONE'] else 'unconfirmed'}. Do not repeat or redirect this move.",
            None,
        )
    result += f"|(moved dx:{point.x - old_x:+d} dy:{point.y - old_y:+d})"
    if precise and precise.goal != "NONE":
        if precise.goal != f"{x},{y}":
            return (
                result
                + f"|QUEUE_CHANGED | ROUTE_QUEUED → ({precise.goal}). Preserve orders and verify get_units.",
                point,
            )
        if (point.x, point.y) != (x, y):
            return (
                result
                + f"|PARTIAL_MOVE|ROUTE_QUEUED → ({precise.goal}) | Preserve this route. No new order needed.",
                point,
            )
    if (point.x, point.y) == (x, y):
        return result + "|ARRIVED", point
    if display.startswith("pending"):
        return result + "|PARTIAL_MOVE (review get_units before further orders)", point
    detail = (
        "moves exhausted"
        if point.moves == 0
        else "check get_units for remaining orders"
    )
    return result + f"|PARTIAL_MOVE ({detail})", point


def _defender_hp(lines: list[str], owner: int, unit_id: int, max_hp: int) -> int | None:
    """A different unit, even of the same type on the same tile, isn't the target."""
    if any(line in {"EMPTY", "UNSEEN"} or line.startswith("ERR:") for line in lines):
        return None
    key = f"|owner:{owner}|id:{unit_id}"
    matches = [
        line for line in lines if line.startswith("UNIT|") and line.endswith(key)
    ]
    if len(matches) != 1:
        return None
    parts = matches[0].split("|")
    health = re.fullmatch(r"([0-9]+)/([0-9]+)", parts[2]) if len(parts) == 5 else None
    if not health or int(health[2]) != max_hp or int(health[1]) > max_hp:
        return None
    return int(health[1])


async def check_attack(conn: GameConnection, order: str, x: int, y: int) -> str:
    """Confirm actual damage against the original defender, or state uncertainty."""
    before = re.search(r"\|pre_hp:(\d+)/(\d+)\|", order)
    target = re.search(r"\|defender:(\d+),(\d+)$", order)
    if not before or not target:
        return order + "|COMBAT_UNCONFIRMED: refresh get_units and get_map_area."
    pre_hp, max_hp = map(int, before.groups())
    owner, unit_id = map(int, target.groups())
    actor = re.search(r"\|attacker:(\d+),(\d+),(\d+),(\d+)\|defender:", order)
    attacker = (int(actor[1]), int(actor[2]), int(actor[3])) if actor else None
    origin = CombatOrigin.parse(order)
    shot = CombatFrame.for_shot(order)
    frame = origin or shot
    query = lq.build_attack_followup_query(
        x, y, attacker=attacker, frame=(shot.turn, shot.player) if shot else None
    )

    def spent(lines: list[str]) -> bool:
        if (
            not actor
            or "COMBAT_CHANGED" in lines
            or any(s.startswith("ERR:") for s in lines)
        ):
            return False
        rows = [s for s in lines if s.startswith("ATTACKS_LEFT|")]
        if len(rows) != 1:
            return False
        match = re.fullmatch(r"ATTACKS_LEFT\|(\d+)\|(\d+)\|(\d+)\|(\d+)", rows[0])
        return bool(
            match
            and match.groups()[:3] == actor.groups()[:3]
            and int(match[4]) < int(actor[4])
        )

    def pending(lines: list[str]) -> bool:
        if "COMBAT_CHANGED" in lines or any(s.startswith("ERR:") for s in lines):
            return False
        hp = _defender_hp(lines, owner, unit_id, max_hp)
        if (actor or shot) and hp is None:
            return not spent(lines)
        return hp == pre_hp

    # Combat animation can outlast the initial 800 ms. On the newer
    # receipt, allow a few more frames for either identity-checked signal.
    delays = (0.1, 0.25, 0.45, 0.9, 1.5) if actor or shot else (0.1, 0.25, 0.45)
    lines = await observe(lambda: conn.execute_write(query), pending, delays=delays)
    post_hp = _defender_hp(lines, owner, unit_id, max_hp)
    # A Civ VI UI frame can keep showing both units' pre-combat HP.
    # Consult the simulation in that case, without issuing another action.
    effect = None
    cleared = False
    stationary = origin is not None and order.startswith("RANGE_ATTACK|")
    observed = None
    # Damage and position are independent. Never allow a matching damage
    # observation to obscure an unintended change in the shooter's tile.
    if (
        frame
        and (
            stationary or ((post_hp is None or post_hp == pre_hp) and not spent(lines))
        )
        and "COMBAT_CHANGED" not in lines
        and not any(row.startswith("ERR:") for row in lines)
    ):
        probe = frame.core_query(x, y, (owner, unit_id))

        def waiting(rows: list[str]) -> bool:
            return (
                frame.valid(rows)
                and post_hp in (None, pre_hp)
                and not spent(lines)
                and not (origin and origin.effect(rows, x, y))
                and _defender_hp(rows, owner, unit_id, max_hp) in (None, pre_hp)
            )

        core = await observe(
            lambda: conn.execute_read(probe), waiting, delays=(0.35, 0.75)
        )
        if frame.valid(core):
            if origin:
                effect = origin.effect(core, x, y)
                observed = origin.observation(core)
            if post_hp in (None, pre_hp):
                post_hp = _defender_hp(core, owner, unit_id, max_hp)
            cleared = (
                "EMPTY" in lines
                and "UNSEEN" not in lines
                and not any(row.startswith("UNIT|") for row in lines)
                and f"TARGET_ABSENT|{owner}|{unit_id}" in core
                and post_hp is None
            )
    watch = CombatWatch.parse(order)
    event = None
    if watch:
        event_rows = await observe(
            lambda: conn.execute_write(watch.collect()), lambda _: False, delays=()
        )
        hp, event = watch.verify(event_rows)
        if "COMBAT_CHANGED" in lines:
            event = None
        elif hp is not None and post_hp in (None, pre_hp, hp):
            post_hp = hp
        elif hp is not None:
            # Contradictory damage data cannot establish a defeat.
            event = None
    if post_hp is not None and post_hp < pre_hp:
        summary = f"|damage dealt:{pre_hp - post_hp}|defender_hp:{post_hp}/{max_hp}"
        if event:
            summary += "|" + event
    elif cleared:
        summary = "|TARGET_CLEARED | The visible tile is empty in the UI and the simulation no longer places this target there. Cause unknown. Do not repeat."
        if effect or event:
            summary += "|" + (effect or event)
    else:
        reason = (
            "target tile no longer visible"
            if "UNSEEN" in lines
            else "target tile empty"
            if "EMPTY" in lines
            else "defender HP unchanged"
            if post_hp == pre_hp
            else "no matching observation"
        )
        if effect or event:
            summary = f"|{effect or event}|Defender outcome not observed. Do not repeat the attack."
        elif spent(lines):
            summary = f"|ATTACK_USED ({reason}). Damage and outcome unknown. Do not repeat the attack."
        else:
            summary = f"|COMBAT_UNCONFIRMED ({reason}). Do not repeat. Check get_units and get_map_area before a new order."
    for line in lines:
        city = re.fullmatch(r"CITY_DEF\|wall:(\d+/\d+)\|garrison:(\d+/\d+)", line)
        if city:
            summary += f"|city walls:{city[1]}, garrison:{city[2]}"
            break
    if origin is None and order.startswith("RANGE_ATTACK|") and "|source:" in order:
        summary += "|SHOOTER_POSITION_UNCONFIRMED"
    if stationary and origin:
        if observed is None:
            summary += "|SHOOTER_POSITION_UNCONFIRMED"
        elif observed[:2] != (origin.x, origin.y):
            return (
                f"UNEXPECTED_DISPLACEMENT | turn={origin.turn} unit_id={origin.uid} "
                f"requested=RANGE_ATTACK from=({origin.x},{origin.y}) "
                f"now_at=({observed[0]},{observed[1]}) core_moves_left={observed[3]:g} (may omit fractions). "
                "Stop and report this order. Do not retry, redirect, or move another unit to compensate.\n"
                + order
                + summary
            )
        else:
            summary += f"|SHOOTER_STATIONARY|now_at:{observed[0]},{observed[1]}"
    return order + summary


async def check_tile_work(conn: GameConnection, result: str) -> str:
    """Use changed map data as evidence, never a builder's disappearance."""
    if not result.startswith("TILE_WORK|"):
        return result
    work = re.fullmatch(
        r"TILE_WORK\|([A-Z_]+)\|([0-9]+)\|([0-9]+)\|(-?\d+)\|([a-zA-Z0-9_]+)", result
    )
    if not work:
        return "TILE_WORK_UNCONFIRMED | Check get_units and get_map_area before another order."
    operation, sx, sy, before, label = work.groups()
    expected = int(before)
    script = lq.build_tile_work_query(int(sx), int(sy))

    def confirmed(rows: list[str]) -> str | None:
        state = (
            re.fullmatch(
                r"TILE_WORK\|(-?\d+)\|(true|false)\|(-?\d+)\|(-?\d+)\|([a-zA-Z0-9_]+)",
                rows[0],
            )
            if len(rows) == 1
            else None
        )
        if not state:
            return None
        improvement, pillaged, feature, route, route_name = state.groups()
        if (
            operation in {"IMPROVED", "REPAIRED"}
            and int(improvement) == expected
            and pillaged == "false"
        ):
            return label
        if operation == "FEATURE_REMOVED" and feature == "-1":
            return label
        if operation == "IMPROVEMENT_REMOVED" and improvement == "-1":
            return label
        if operation == "ROUTE" and int(route) >= 0 and int(route) != expected:
            return route_name
        return None

    lines = await observe(
        lambda: conn.execute_write(script),
        lambda rows: (
            len(rows) == 1 and rows[0].startswith("TILE_WORK|") and not confirmed(rows)
        ),
    )
    if observed := confirmed(lines):
        return f"{operation}|{observed}|({sx},{sy})"
    return f"TILE_WORK_UNCONFIRMED|{label} ({sx},{sy}). Check get_map_area and get_units. Do not repeat blindly."


async def check_charge(conn: GameConnection, result: str) -> str:
    """A request or a unit leaving the roster does not establish its effect."""
    if not result.startswith("CHARGE_REQUESTED|"):
        return result
    receipt = re.fullmatch(
        r"CHARGE_REQUESTED\|(SPREAD|GREAT_PERSON|BUILDER)\|(\d{1,10})\|(-?\d+)\|(.+)",
        result,
    )
    if not receipt:
        return "CHARGE_UNCONFIRMED | Check get_units."
    kind, uid, before, label = receipt.groups()
    tracked = re.fullmatch(r"(.+)\|turn=(\d{1,10})", label)
    if tracked:
        label = tracked[1]
        for attempt, delay in enumerate((0.0, 0.12, 0.35, 0.7)):
            if delay:
                await asyncio.sleep(delay)
            probe = read_charge(
                int(uid), kind, int(before), int(tracked[2]), final=attempt == 3
            )
            rows = await observe(
                lambda probe=probe: conn.execute_write(probe), lambda _: False
            )
            if len(rows) != 1:
                break
            if rows == ["PENDING"]:
                continue
            if rows == ["CONSUMED"]:
                return (
                    f"UNIT_CONSUMED|{kind} {label} id={uid}. Matching action observed and unit removed. "
                    "Exact effect unavailable. Do not repeat."
                )
            if rows[0].startswith("EFFECT|") and len(rows[0]) > 7:
                return f"CHARGE_EFFECT|{kind} {label} id={uid} | {rows[0][7:]}"
            current = re.fullmatch(r"CHARGES\|(\d+)", rows[0])
            if current and int(current[1]) < int(before):
                return f"CHARGE_USED|{kind} {label} id={uid} charges={before}->{current[1]}"
            break
    elif int(before) > 0:
        script = lq.build_unit_charge_query(int(uid), kind)
        rows = await observe(
            lambda: conn.execute_write(script),
            lambda lines: lines == [f"CHARGES|{before}"],
        )
        current = re.fullmatch(r"CHARGES\|(\d+)", rows[0]) if len(rows) == 1 else None
        if current and int(current[1]) < int(before):
            return f"CHARGE_USED|{kind} {label} id={uid} charges={before}->{current[1]}"
    review = {
        "BUILDER": "get_cities",
        "SPREAD": "get_religion_spread",
        "GREAT_PERSON": "get_game_overview",
    }[kind]
    return f"CHARGE_UNCONFIRMED|{kind} {label} id={uid}. Check get_units and {review} for the effect. Do not repeat blindly."


async def check_effect(
    conn: GameConnection,
    receipt: str,
    requested: str,
    complete: str,
    probe: str,
    review: str,
) -> str:
    """Only return a completion verb for an independently observed effect."""
    code, _, detail = receipt.partition("|")
    if code != requested + "_REQUESTED":
        return receipt
    query = f"""
local me=Game.GetLocalPlayer()
local function checkEffect()
    {probe}
end
local valid,observed=pcall(checkEffect)
if valid then print(observed==true and "EFFECT|YES" or "EFFECT|PENDING")
else print("EFFECT|UNKNOWN") end
print("{lq.SENTINEL}")
"""
    rows = await observe(
        lambda: conn.execute_write(query), lambda r: r == ["EFFECT|PENDING"]
    )
    if rows == ["EFFECT|YES"]:
        return f"{complete}|{detail}"
    return (
        f"{requested}_UNCONFIRMED|{detail}. Review {review}. Do not repeat the order."
    )


async def check_great_person(
    conn: GameConnection, receipt: str, individual_id: int, *, patronage: bool = False
) -> str:
    individual_id = lq.lua_int(individual_id, "individual_id")
    return await check_effect(
        conn,
        receipt,
        "PATRONIZE" if patronage else "RECRUIT",
        "PATRONIZED" if patronage else "RECRUITED",
        f"""
        local gp=Game.GetGreatPeople()
        for _,list in ipairs({{gp:GetTimeline(),gp:GetPastTimeline()}}) do
            for _,v in pairs(list) do
                if v.Individual=={individual_id} and v.Claimant==me then return true end
            end
        end
        """,
        "get_great_people and get_units",
    )


async def check_trader(conn: GameConnection, receipt: str, *, route: bool) -> str:
    request = "TRADE_ROUTE" if route else "TELEPORT"
    if not receipt.startswith(request + "_REQUESTED|"):
        return receipt
    match = re.fullmatch(r"[A-Z_]+\|(\d+)\|(\d+),(\d+)\|(.+)", receipt)
    if not match:
        return (
            f"{request}_UNCONFIRMED|Check get_trade_routes and get_units before acting."
        )
    uid, x, y, name = match.groups()
    if route:
        probe = f"""
        local dest=CityManager.GetCityAt({x},{y})
        if not dest then return false end
        for _,city in Players[me]:GetCities():Members() do
            for _,r in pairs(city:GetTrade():GetOutgoingRoutes() or {{}}) do
                if r.TraderUnitID=={uid} and r.DestinationCityPlayer==dest:GetOwner()
                    and r.DestinationCityID==dest:GetID() then return true end
            end
        end
        """
    else:
        probe = f"""
        local unit=UnitManager.GetUnit(me,{int(uid) % 65536})
        return unit~=nil and unit:GetID()=={uid} and unit:GetX()=={x} and unit:GetY()=={y}
        """
    return await check_effect(
        conn,
        f"{request}_REQUESTED|to {name} at ({x},{y})",
        request,
        "TRADE_ROUTE_STARTED" if route else "TELEPORTED",
        probe,
        "get_trade_routes and get_units",
    )
