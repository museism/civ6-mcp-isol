"""Short-lived, observation-only combat evidence for disappearing targets."""

from __future__ import annotations

import re
from dataclasses import dataclass

from civ_mcp.lua._helpers import SENTINEL, lua_int

# The simulation can remove a defender before either query sees zero HP.
# Never infer death from a missing unit, a new occupant or an animation alone.
WATCH_COMBAT = """
local function watchAttack(source,target)
    if not Events or not Events.LocalPlayerTurnEnd then return "" end
    local old=__civmcp_attack
    if old and old.close then old.close() end
    local q={turn=Game.GetCurrentGameTurn(),player=Game.GetLocalPlayer(),
        owner=target:GetOwner(),uid=target:GetID(),before=target:GetDamage(),max=target:GetMaxDamage()}
    __civmcp_attack_serial=(__civmcp_attack_serial or 0)+1
    q.serial=__civmcp_attack_serial
    local callbacks={}
    q.close=function()
        if __civmcp_attack==q then __civmcp_attack=nil end
        for _,pair in ipairs(callbacks) do pcall(pair.event.Remove,pair.fn) end
        callbacks={}
    end
    local function listen(event,fn)
        if not event or not event.Add or not event.Remove then return false end
        if not pcall(event.Add,fn) then return false end
        callbacks[#callbacks+1]={event=event,fn=fn}
        return true
    end
    if not listen(Events.LocalPlayerTurnEnd,q.close) then return "" end
    __civmcp_attack=q
    local function matches(player,id)
        return __civmcp_attack==q and q.owner==player and q.uid==id and
            Game.GetCurrentGameTurn()==q.turn and Game.GetLocalPlayer()==q.player
    end
    local function isDefender(id)
        return type(id)=="table" and ComponentType and ComponentType.UNIT~=nil and
            id.componentType==ComponentType.UNIT and matches(id.playerID,id.componentID)
    end
    listen(Events.UnitDamageChanged,function(owner,uid,now,was)
        if matches(owner,uid) and was==q.before and type(now)=="number" and now>was then
            q.hp=math.max(0,q.max-now)
        end
    end)
    listen(Events.UnitRemovedFromMap,function(owner,uid)
        if matches(owner,uid) then q.removed=true end
    end)
    listen(Events.UnitKilledInCombat,function(id)
        if isDefender(id) then q.fatal=true end
    end)
    local ok,component=pcall(function()return source:GetComponentID()end)
    if ok and type(component)=="table" and component.playerID==q.player and
        component.componentID~=nil and component.componentType~=nil and CombatVisType then
        listen(Events.CombatVisBegin,function(data)
            if type(data)~="table" or not isDefender(data[CombatVisType.DEFENDER]) then return end
            local actor=data[CombatVisType.ATTACKER]
            if type(actor)=="table" and actor.playerID==q.player and
                actor.componentID==component.componentID and actor.componentType==component.componentType then
                q.combat=true
            end
        end)
    end
    return "|watch:"..q.serial
end
local function tryWatch(source,target)
    local ok,key=pcall(watchAttack,source,target)
    if ok then return key end
    if __civmcp_attack then pcall(__civmcp_attack.close) end
    return ""
end
local function cancelWatch()
    if __civmcp_attack then pcall(__civmcp_attack.close) end
end
"""


@dataclass(frozen=True)
class CombatWatch:
    serial: int
    turn: int
    player: int
    owner: int
    uid: int
    hp: int
    maximum: int

    @classmethod
    def parse(cls, order: str) -> CombatWatch | None:
        token = re.search(r"\|watch:(\d+)\|pre_hp:(\d+)/(\d+)\|", order)
        source = re.search(
            r"\|(?:attacker|shooter):(\d+),(\d+),[^|]+\|defender:(\d+),(\d+)$", order
        )
        if not token or not source:
            return None
        return cls(
            int(token[1]), *map(int, source.groups()), int(token[2]), int(token[3])
        )

    def collect(self) -> str:
        return f"""
local q=__civmcp_attack
if q and q.serial=={lua_int(self.serial)} then
    if q.turn=={self.turn} and Game.GetCurrentGameTurn()==q.turn and q.player=={self.player}
        and Game.GetLocalPlayer()==q.player and q.owner=={self.owner} and q.uid=={self.uid}
        and q.max=={self.maximum} and q.max-q.before=={self.hp} then
        print(table.concat({{"ATTACK_EVENT",q.serial,q.hp or -1,q.removed and 1 or 0,
            q.fatal and 1 or 0,q.combat and 1 or 0}},"|"))
    end
    q.close()
end
print("{SENTINEL}")
"""

    def verify(self, lines: list[str]) -> tuple[int | None, str | None]:
        if len(lines) != 1:
            return None, None
        row = re.fullmatch(
            r"ATTACK_EVENT\|(\d+)\|(-?\d+)\|([01])\|([01])\|([01])", lines[0]
        )
        if not row or int(row[1]) != self.serial:
            return None, None
        hp, removed, killed, combat = map(int, row.groups()[1:])
        if hp < -1 or hp >= self.hp:
            return None, None
        if killed or (hp == 0 and removed):
            return 0, "DEFENDER_DEFEATED"
        if hp >= 0:
            return hp, "DAMAGE_OBSERVED"
        if combat:
            return None, "COMBAT_OBSERVED"
        return None, None
