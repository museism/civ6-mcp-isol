"""Independent, same-turn combat observations for units with long animations."""

from __future__ import annotations

import re
from dataclasses import dataclass

from civ_mcp.lua._helpers import SENTINEL, lua_int


@dataclass(frozen=True)
class CombatOrigin:
    turn: int
    player: int
    uid: int
    attacks: int
    x: int
    y: int
    hp: int
    moves: int

    @classmethod
    def parse(cls, order: str) -> CombatOrigin | None:
        found = re.search(
            r"\|source:(\d+),(\d+),(\d+),(\d+)\|attacker:(\d+),(\d+),(\d+),(\d+)\|defender:\d+,\d+$",
            order,
        )
        if not found:
            return None
        x, y, hp, moves, turn, player, uid, attacks = map(int, found.groups())
        return cls(turn, player, uid, attacks, x, y, hp, moves)

    def core_query(self, target_x: int, target_y: int) -> str:
        """Read only our unit and the visible target tile. No UI-only methods."""
        x, y = lua_int(target_x), lua_int(target_y)
        return f"""
local me,turn=Game.GetLocalPlayer(), Game.GetCurrentGameTurn()
if turn=={self.turn} and me=={self.player} then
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
    pcall(function()
        local vis=PlayersVisibility[me]
        local plot=Map.GetPlot({x},{y})
        if not plot or vis:IsVisible(plot:GetIndex())~=true then return end
        local here=Map.GetUnitsAt({x},{y})
        if not here then return end
        for u in here:Units() do
            local hp=u:GetMaxDamage()-u:GetDamage()
            print("UNIT|target|"..hp.."/"..u:GetMaxDamage().."|owner:"..u:GetOwner().."|id:"..u:GetID())
        end
    end)
    if Game.GetCurrentGameTurn()==turn and Game.GetLocalPlayer()==me then
        print("COMBAT_FRAME|"..turn.."|"..me)
    end
end
print("{SENTINEL}")
"""

    def valid(self, lines: list[str]) -> bool:
        stamps = [s for s in lines if s.startswith(("COMBAT_FRAME|", "ERR:"))]
        return stamps == [f"COMBAT_FRAME|{self.turn}|{self.player}"]

    def effect(self, lines: list[str], target_x: int, target_y: int) -> str | None:
        if not self.valid(lines):
            return None
        rows = [s for s in lines if s.startswith("CORE_ATTACKER|")]
        if len(rows) != 1:
            return None
        match = re.fullmatch(
            r"CORE_ATTACKER\|(\d+)\|(\d+)\|(\d+)\|(\d+)\|(\d+)\|(\d+)\|(\d+)\|(-?\d+)",
            rows[0],
        )
        if not match:
            return None
        turn, owner, uid, x, y, hp, moves, left = map(int, match.groups())
        if (turn, owner, uid) != (self.turn, self.player, self.uid):
            return None
        pos = f"now_at:{x},{y}|HP:{hp}|moves_left:{moves}"
        if 0 <= left < self.attacks:
            return f"ATTACK_USED|{pos}|attacks:{self.attacks}->{left}"
        if hp < self.hp:
            return f"COMBAT_OBSERVED|{pos}|damage taken:{self.hp - hp}"
        if (x, y) == (target_x, target_y) and (x, y) != (self.x, self.y):
            return f"UNIT_ADVANCED|{pos}"
        return None
