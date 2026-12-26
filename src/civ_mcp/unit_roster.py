"""Combine InGame-only unit options with the simulation's physical state."""

from __future__ import annotations

import re
from dataclasses import dataclass

from civ_mcp import lua as lq
from civ_mcp.connection import GameConnection, LuaError

# Combat can finish in GameCore while the animation still exposes the previous
# position, health, moves and attack targets through InGame. Never carry an
# observation between requests, games, players or turns.
_ROSTER = """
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
            count=count+1
        end
    end
end
if turn==Game.GetCurrentGameTurn() and me==Game.GetLocalPlayer() then
    print("CORE_ROSTER|"..turn.."|"..me.."|"..count)
end
print("{end}")
""".replace("{end}", lq.SENTINEL)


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
            r"CORE_UNIT\|(\d+)\|(\d+)\|(\d+)\|(\d+)\|(\d+(?:\.\d+)?)\|(-?\d+)", row
        )
        if not match or int(match[1]) in result:
            raise LuaError("UNIT_FRAME_UNCONFIRMED | Invalid or duplicate unit.")
        result[int(match[1])] = _Physical(
            int(match[2]), int(match[3]), int(match[4]), float(match[5]), int(match[6])
        )
    if len(result) != count:
        raise LuaError("UNIT_FRAME_UNCONFIRMED | Incomplete unit roster.")
    return result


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
    current = _parse_roster(await conn.execute_read(query), turn, player)
    # A unit missing from a complete simulation roster may have been consumed.
    # Never match by display index, name or tile.
    visible = [u for u in units if u.unit_id in current]
    changed = len(visible) != len(units) or len(visible) != len(current)
    for unit in visible:
        state = current[unit.unit_id]
        if state.attacks == 0:
            unit.targets.clear()
        if (unit.x, unit.y, unit.health, unit.moves_remaining) == (
            state.x,
            state.y,
            state.hp,
            state.moves,
        ):
            continue
        changed = True
        unit.x, unit.y = state.x, state.y
        unit.health, unit.moves_remaining = state.hp, state.moves
        unit.from_simulation = True
        # These UI-only hints were computed at a different position or time.
        unit.ready_to_move = None
        unit.queued_destination = None
        unit.stationary_actions = None
        unit.embarked = False
        unit.can_excavate = False
        unit.activity = ""
        unit.fortify_turns = None
        unit.can_upgrade = unit.needs_promotion = False
        unit.valid_improvements.clear()
        unit.nearby_goody_huts.clear()
    if changed:
        # Other units could still see the very same stale defender.
        for unit in visible:
            unit.targets.clear()
    return visible
