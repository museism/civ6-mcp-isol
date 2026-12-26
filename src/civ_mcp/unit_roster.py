"""Combine InGame-only unit options with the simulation's physical state."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

from civ_mcp import lua as lq
from civ_mcp.binding import BindingError
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.lua._helpers import MOVE_POINTS
from civ_mcp.lua.movement import QUEUED_DESTINATION

# Combat can finish in GameCore while the animation still exposes the previous
# position, health, moves and attack targets through InGame. Never carry an
# observation between requests, games, players or turns.
_ROSTER = (
    QUEUED_DESTINATION
    + """
local turn,me=Game.GetCurrentGameTurn(),Game.GetLocalPlayer()
local count=0
if turn=={turn} and me=={player} then
    for _,unit in Players[me]:GetUnits():Members() do
        local x,y=unit:GetX(),unit:GetY()
        if x>=0 and y>=0 then
            local attacks=-1
            pcall(function() attacks=unit:GetAttacksRemaining() or -1 end)
            print(table.concat({"CORE_UNIT",unit:GetID(),x,y,unit:GetMaxDamage()-unit:GetDamage(),
                unit:GetMovesRemaining(),attacks},"|"))
            local ok,goal=pcall(queuedGoal,unit)
            if ok and goal then print("CORE_QUEUE|"..unit:GetID().."|"..goal) end
            count=count+1
        end
    end
end
if turn==Game.GetCurrentGameTurn() and me==Game.GetLocalPlayer() then
    print("CORE_ROSTER|"..turn.."|"..me.."|"..count)
end
print("{end}")
""".replace("{end}", lq.SENTINEL)
)


@dataclass(frozen=True)
class _Physical:
    x: int
    y: int
    hp: int
    moves: float
    attacks: int


def _parse_roster(rows: list[str], turn: int, player: int) -> dict[int, _Physical]:
    footer = [line for line in rows if line.startswith("CORE_ROSTER|")]
    stamp = (
        re.fullmatch(r"CORE_ROSTER\|(\d+)\|(\d+)\|(\d+)", footer[0])
        if len(footer) == 1
        else None
    )
    if not stamp or any(row.startswith("ERR:") for row in rows):
        raise LuaError(
            "UNIT_FRAME_UNCONFIRMED | Incomplete unit read. Check get_game_overview."
        )
    current, owner, count = map(int, stamp.groups())
    if (current, owner) != (turn, player):
        raise LuaError(
            f"TURN_CHANGED | InGame={turn}, GameCore={current}. "
            "Unit frames differ. Check get_game_overview before orders."
        )
    result = {}
    for row in rows:
        if not row.startswith("CORE_UNIT|"):
            continue
        match = re.fullmatch(
            rf"CORE_UNIT\|(\d+)\|(\d+)\|(\d+)\|(\d+)\|({MOVE_POINTS})\|(-?\d+)", row
        )
        if not match or int(match[1]) in result:
            raise LuaError("UNIT_FRAME_UNCONFIRMED | Invalid or duplicate unit.")
        result[int(match[1])] = _Physical(
            int(match[2]), int(match[3]), int(match[4]), float(match[5]), int(match[6])
        )
    if len(result) != count:
        raise LuaError("UNIT_FRAME_UNCONFIRMED | Incomplete unit roster.")
    return result


# The movement queue belongs to the unit, not to the list of attackable
# tiles. Query it independently. Never interpret a missing API as an empty queue.
_ROUTE_CHECK = (
    QUEUED_DESTINATION
    + """
local me,turn=Game.GetLocalPlayer(),Game.GetCurrentGameTurn()
if turn=={turn} and me=={player} then
    local wanted={wanted}
    local units=Players[me]:GetUnits()
    local first=nil
    pcall(function() first=units:GetFirstReadyUnit():GetID() end)
    for _,u in units:Members() do
        local uid=u:GetID()
        if wanted[uid] then
            local ok,goal=pcall(queuedGoal,u)
            if ok and goal then
                local ready=first==uid and "true" or "?"
                pcall(function()
                    local value=u:IsReadyToMove()
                    if type(value)=="boolean" then ready=tostring(value) end
                end)
                print(table.concat({"UI_QUEUE",uid,u:GetX(),u:GetY(),
                    u:GetMaxDamage()-u:GetDamage(),u:GetMovesRemaining(),goal,ready},"|"))
            end
        end
    end
end
if Game.GetCurrentGameTurn()==turn and Game.GetLocalPlayer()==me then
    print("QUEUE_FRAME|"..turn.."|"..me)
end
print("{end}")
""".replace("{end}", lq.SENTINEL)
)


def _core_queues(rows: list[str], current: dict[int, _Physical]) -> dict[int, str]:
    result = {}
    seen = set()
    for row in rows:
        if not row.startswith("CORE_QUEUE|"):
            continue
        fields = row.split("|")
        if not fields[1].isdigit():
            continue
        uid = int(fields[1])
        if uid in seen:
            result.pop(uid, None)
            continue
        seen.add(uid)
        if (
            uid in current
            and len(fields) == 3
            and re.fullmatch(r"NONE|\d+,\d+", fields[-1])
        ):
            result[uid] = fields[-1]
    return result


@dataclass(frozen=True)
class MoveReading:
    moves: float
    goal: str
    ready: bool | None


def _ui_movement(state: _Physical, fields: list[str]) -> MoveReading | None:
    if (
        len(fields) != 8
        or fields[7] not in ("true", "false", "?")
        or not re.fullmatch(MOVE_POINTS, fields[5])
        or not re.fullmatch(r"NONE|[0-9]+,[0-9]+", fields[6])
    ):
        return None
    if fields[2:5] != [str(state.x), str(state.y), str(state.hp)]:
        return None
    return MoveReading(
        float(fields[5]), fields[6], {"true": True, "false": False}.get(fields[7])
    )


def _matched_moves(state: _Physical, sample: MoveReading, prior: float | None) -> bool:
    # InGame retains fractional road moves where GameCore prints an
    # integer. Accept finer precision only on two matching UI readings.
    return sample.moves == state.moves or (
        prior == sample.moves
        and sample.moves > 0
        and not sample.moves.is_integer()
        and state.moves.is_integer()
        and abs(sample.moves - state.moves) < 1
        and sample.ready is not None
    )


async def _queue_frame(
    conn: GameConnection,
    turn: int,
    player: int,
    current: dict[int, _Physical],
) -> dict[int, MoveReading]:
    ids = ",".join(f"[{uid}]=true" for uid in current)
    query = (
        _ROUTE_CHECK.replace("{turn}", str(turn))
        .replace("{player}", str(player))
        .replace("{wanted}", "{" + ids + "}")
    )
    try:
        rows = await conn.execute_write(query)
    except BindingError:
        raise
    except (LuaError, OSError, EOFError):
        return {}
    stamps = [row for row in rows if row.startswith("QUEUE_FRAME|")]
    if not stamps or any(row.startswith("ERR:") for row in rows):
        return {}
    if stamps != [f"QUEUE_FRAME|{turn}|{player}"]:
        raise LuaError("TURN_CHANGED | Queue frame changed. Check get_game_overview.")
    result = {}
    for uid, state in current.items():
        candidates = [row for row in rows if row.startswith(f"UI_QUEUE|{uid}|")]
        if len(candidates) == 1:
            sample = _ui_movement(state, candidates[0].split("|"))
            if sample:
                result[uid] = sample
    return result


async def movement_after_order(
    conn: GameConnection,
    turn: int,
    player: int,
    uid: int,
    x: int,
    y: int,
    hp: int,
    moves: float,
) -> MoveReading | None:
    """Reconcile the exact moved unit without issuing a follow-up order."""
    state = _Physical(x, y, hp, moves, -1)
    prior = None
    for delay in (0.0, 0.08, 0.18):
        if delay:
            await asyncio.sleep(delay)
        row = (await _queue_frame(conn, turn, player, {uid: state})).get(uid)
        if row and _matched_moves(state, row, prior):
            return row
        prior = row.moves if row else None
    return None


async def _verify_queues(
    conn: GameConnection,
    turn: int,
    player: int,
    current: dict[int, _Physical],
    wanted: list[lq.UnitInfo],
    prior: dict[int, float],
) -> None:
    subset = {u.unit_id: current[u.unit_id] for u in wanted}
    samples = await _queue_frame(conn, turn, player, subset)
    for unit in wanted:
        uid = unit.unit_id
        sample = samples.get(uid)
        if not sample or not _matched_moves(current[uid], sample, prior.get(uid)):
            continue
        dest = None if sample.goal == "NONE" else sample.goal
        if unit.route_verified and dest != unit.queued_destination:
            unit.queue_evidence = f"T{turn} InGame={sample.goal} GameCore={unit.queued_destination or 'NONE'}"
            unit.route_verified = False
            unit.queued_destination = None
            continue
        unit.queue_evidence = (
            f"T{turn} InGame+GameCore" if unit.route_verified else f"T{turn} InGame"
        )
        unit.route_verified = True
        unit.queued_destination = dest
        if sample.ready is not None:
            unit.ready_to_move = sample.ready and dest is None and sample.moves > 0
            unit.moves_remaining = sample.moves


async def read_units(conn: GameConnection) -> list[lq.UnitInfo]:
    rows = await conn.execute_write(lq.build_units_query())
    units = lq.parse_units_response(rows)
    stamps = [line for line in rows if line.startswith("UI_ROSTER|")]
    if not stamps:  # Older InGame replies have no identity to match against.
        return units
    stamp = (
        re.fullmatch(r"UI_ROSTER\|(\d+)\|(\d+)", stamps[0])
        if len(stamps) == 1
        else None
    )
    if not stamp:
        raise LuaError("UNIT_FRAME_UNCONFIRMED | Invalid InGame frame.")
    turn, player = map(int, stamp.groups())
    query = _ROSTER.replace("{turn}", str(turn)).replace("{player}", str(player))
    core = await conn.execute_read(query)
    current = _parse_roster(core, turn, player)
    core_routes = _core_queues(core, current)
    waiting = []
    prior: dict[int, float] = {}
    # A unit missing from a complete simulation roster may have been consumed.
    # Never match by display index, name or tile.
    visible = [u for u in units if u.unit_id in current]
    changed = len(visible) != len(units) or len(visible) != len(current)
    for unit in visible:
        state = current[unit.unit_id]
        goal = core_routes.get(unit.unit_id)
        matches = (unit.x, unit.y, unit.health, unit.moves_remaining) == (
            state.x,
            state.y,
            state.hp,
            state.moves,
        )
        ui_goal = (
            (unit.queued_destination or "NONE")
            if unit.route_verified and matches
            else None
        )
        if ui_goal is not None and goal is not None and ui_goal != goal:
            # A READY flag cannot resolve contradictory route evidence.
            unit.queue_evidence = f"T{turn} InGame={ui_goal} GameCore={goal}"
            unit.route_verified = False
            unit.queued_destination = None
            unit.ready_to_move = None
            unit.stationary_actions = None
            unit.targets.clear()
            unit.attack_mode = ""
            continue
        if goal is not None or ui_goal is not None:
            source = (
                "InGame+GameCore"
                if goal and ui_goal
                else ("GameCore" if goal else "InGame")
            )
            unit.queue_evidence = f"T{turn} {source}"
        if goal is not None:
            unit.queued_destination = goal if goal != "NONE" else None
            unit.route_verified = True
        if state.attacks == 0 or unit.queued_destination:
            unit.targets.clear()
            unit.attack_mode = ""
        if matches:
            continue
        changed = True
        if (unit.x, unit.y, unit.health) == (state.x, state.y, state.hp):
            prior[unit.unit_id] = unit.moves_remaining
        if (goal is None and unit.route_verified) or (
            state.moves > 0 and unit.ready_to_move is not None
        ):
            waiting.append(unit)
        unit.x, unit.y = state.x, state.y
        unit.health, unit.moves_remaining = state.hp, state.moves
        unit.from_simulation = True
        # These UI-only hints were computed at a different position or time.
        unit.ready_to_move = None
        if goal is None:
            unit.route_verified = False
            unit.queued_destination = None
        unit.stationary_actions = None
        unit.embarked = False
        unit.can_excavate = False
        unit.activity = ""
        unit.fortify_turns = None
        unit.can_upgrade = unit.needs_promotion = False
        unit.valid_improvements.clear()
        unit.nearby_goody_huts.clear()
    if waiting:
        await _verify_queues(conn, turn, player, current, waiting, prior)
    if changed:
        # Other units could still see the very same stale defender.
        for unit in visible:
            unit.targets.clear()
            unit.attack_mode = ""
    return visible
