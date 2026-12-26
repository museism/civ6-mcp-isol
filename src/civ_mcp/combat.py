"""Independent, same-turn combat observations for units with long animations."""

from __future__ import annotations

import re
from dataclasses import dataclass

from civ_mcp.lua._helpers import MOVE_POINTS, SENTINEL, lua_int


@dataclass(frozen=True)
class CombatFrame:
    turn: int
    player: int

    @classmethod
    def for_shot(cls, order: str) -> CombatFrame | None:
        match = re.fullmatch(
            r"(CITY|DISTRICT)_RANGE_ATTACK\|.+\|shooter:(\d+),(\d+),\1,\d+\|defender:\d+,\d+",
            order,
        )
        return cls(int(match[2]), int(match[3])) if match else None

    def valid(self, lines: list[str]) -> bool:
        stamps = [s for s in lines if s.startswith(("COMBAT_FRAME|", "ERR:"))]
        return stamps == [f"COMBAT_FRAME|{self.turn}|{self.player}"]

    def _actor_info(self) -> str:
        return ""

    def core_query(
        self, target_x: int, target_y: int, defender: tuple[int, int] | None = None
    ) -> str:
        """Read the visible target and, for unit combat, the actor in one frame."""
        x, y = lua_int(target_x), lua_int(target_y)
        owner, uid = map(lua_int, defender or (-1, -1))
        return f"""
local me,turn=Game.GetLocalPlayer(),Game.GetCurrentGameTurn()
if turn=={self.turn} and me=={self.player} then
    {self._actor_info()}
    pcall(function()
        local vis=PlayersVisibility[me]
        local plot=Map.GetPlot({x},{y})
        if not plot or vis:IsVisible(plot:GetIndex())~=true then return end
        local found=false
        local function emit(u)
            if u:GetOwner()=={owner} and u:GetID()=={uid} then found=true end
            local hp=u:GetMaxDamage()-u:GetDamage()
            print("UNIT|target|"..hp.."/"..u:GetMaxDamage().."|owner:"..u:GetOwner().."|id:"..u:GetID())
        end
        pcall(function()
            local here=Map.GetUnitsAt({x},{y})
            if here then for u in here:Units() do emit(u) end end
        end)
        -- Some GameCore builds only expose the player roster. Match
        -- the exact visible target, never a reused slot or a fogged unit.
        if not found and {owner}>=0 and Players[{owner}] then
            for _,u in Players[{owner}]:GetUnits():Members() do
                if u:GetID()=={uid} and u:GetOwner()=={owner} then
                    if u:GetX()=={x} and u:GetY()=={y} then emit(u) end
                    break
                end
            end
            if not found then print("TARGET_ABSENT|{owner}|{uid}") end
        end
    end)
    if Game.GetCurrentGameTurn()==turn and Game.GetLocalPlayer()==me then
        print("COMBAT_FRAME|"..turn.."|"..me)
    end
end
print("{SENTINEL}")
"""


@dataclass(frozen=True)
class CombatOrigin(CombatFrame):
    uid: int
    attacks: int
    x: int
    y: int
    hp: int
    moves: float

    @classmethod
    def parse(cls, order: str) -> CombatOrigin | None:
        found = re.search(
            rf"\|source:(\d+),(\d+),(\d+),({MOVE_POINTS})\|attacker:(\d+),(\d+),(\d+),(\d+)\|defender:\d+,\d+$",
            order,
        )
        if not found:
            return None
        x, y, hp, moves, turn, player, uid, attacks = found.groups()
        return cls(
            int(turn),
            int(player),
            int(uid),
            int(attacks),
            int(x),
            int(y),
            int(hp),
            float(moves),
        )

    def _actor_info(self) -> str:
        return f"""
    pcall(function()
        for _,u in Players[me]:GetUnits():Members() do
            if u:GetID()=={self.uid} then
                local left=-1
                pcall(function() left=u:GetAttacksRemaining() or -1 end)
                print(table.concat({{"CORE_ATTACKER",turn,me,u:GetID(),u:GetX(),u:GetY(),
                    u:GetMaxDamage()-u:GetDamage(),u:GetMovesRemaining(),left}},"|"))
                break
            end
        end
    end)
"""

    def observation(self, lines: list[str]) -> tuple[int, int, int, float, int] | None:
        if not self.valid(lines):
            return None
        rows = [s for s in lines if s.startswith("CORE_ATTACKER|")]
        if len(rows) != 1:
            return None
        match = re.fullmatch(
            rf"CORE_ATTACKER\|(\d+)\|(\d+)\|(\d+)\|(\d+)\|(\d+)\|(\d+)\|({MOVE_POINTS})\|(-?\d+)",
            rows[0],
        )
        if not match:
            return None
        turn, owner, uid, x, y, hp, moves, left = match.groups()
        if (int(turn), int(owner), int(uid)) != (self.turn, self.player, self.uid):
            return None
        return int(x), int(y), int(hp), float(moves), int(left)

    def effect(self, lines: list[str], target_x: int, target_y: int) -> str | None:
        state = self.observation(lines)
        if state is None:
            return None
        x, y, hp, moves, left = state
        pos = f"now_at:{x},{y}|HP:{hp}|GameCore_moves:{moves:g} (may omit fractions, see get_units)"
        if 0 <= left < self.attacks:
            return f"ATTACK_USED|{pos}|attacks:{self.attacks}->{left}"
        if hp < self.hp:
            return f"COMBAT_OBSERVED|{pos}|damage taken:{self.hp - hp}"
        if (x, y) == (target_x, target_y) and (x, y) != (self.x, self.y):
            return f"UNIT_ADVANCED|{pos}"
        return None
