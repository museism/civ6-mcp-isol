"""Archaeology orders and explicit artifact player choices.

The panel displays the same artifact as GetNextExtractingArchaeologist.
A scout's discovery notification or a museum alone is never a choice.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from civ_mcp.binding import BindingError
from civ_mcp.connection import LuaError
from civ_mcp.lua._helpers import SENTINEL, _bail, _lua_get_unit, lua_int, lua_str
from civ_mcp.lua.popup import POPUP_VISIBILITY, popup_check
from civ_mcp.readback import observe

if TYPE_CHECKING:
    from civ_mcp.connection import GameConnection


_CURRENT = """
local function artifact()
    local roster=Players[me]:GetUnits()
    if not roster.GetNextExtractingArchaeologist then return "UNSUPPORTED" end
    local actor=roster:GetNextExtractingArchaeologist()
    if not actor then return "NONE" end
    local id=actor:GetID()
    if not id or actor:GetOwner()~=me then return "UNKNOWN" end
    local idx=actor:GetArchaeology():GetArtifactIndex()
    if not idx or idx<0 then return "UNKNOWN" end
    local item=Game.GetArtifactByIndex(idx)
    if not item or not item.Type or item.Type<0 or item.Type>5 then return "UNKNOWN" end
    local first,second=item.ActingPlayerID,item.TargetPlayerID
    if item.Type==1 or item.Type==2 or item.Type==5 then second=nil end
    if type(first)~="number" or first<0 or not PlayerConfigurations[first] then return "UNKNOWN" end
    if second and (second<0 or not PlayerConfigurations[second]) then return "UNKNOWN" end
    local key=table.concat({Game.GetCurrentGameTurn(),me,id,idx,item.Type,first,second or -1},":")
    return "CHOICE",key,first,second,id,item.ActingPlayerEra
end
"""

_READ = (
    "local me=Game.GetLocalPlayer()\n"
    + _CURRENT
    + """
local function describe()
    local state,key,a,b,id,eraIndex=artifact()
    if state~="CHOICE" then print(state);return end
    local function name(player)
        return Locale.Lookup(PlayerConfigurations[player]:GetPlayerName()):gsub("[|%z\\001-\\031]"," ")
    end
    local era=GameInfo.Eras and GameInfo.Eras[eraIndex]
    local label=era and Locale.Lookup(era.Name):gsub("[|%z\\001-\\031]"," ") or ""
    print("ARTIFACT_CHOICE|"..key.."|"..label.."|"..name(a).."|"..(b and name(b) or ""))
end
local ok=pcall(describe)
if not ok then print("UNKNOWN") end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)
)


@dataclass
class ArtifactReview:
    """Remember only displayed choices. An uncertain answer is never replayed."""

    tickets: set[str] = field(default_factory=set)
    attempted: str | None = None

    def clear(self) -> None:
        self.tickets.clear()
        self.attempted = None


def _choice(rows: list[str], review: ArtifactReview) -> str | None:
    review.tickets.clear()
    if len(rows) != 1:
        return None
    match = re.fullmatch(
        r"ARTIFACT_CHOICE\|((\d+):(\d+):(\d+):(\d+):([0-5]):(\d+):(-?\d+))\|([^|]*)\|([^|]+)\|([^|]*)",
        rows[0],
    )
    if not match:
        return None
    key, turn, _, unit, _, _, first, second, era, a, b = match.groups()
    label = f"ARTIFACT_CHOICE | turn={turn} unit_id={unit} {era}. "
    if key == review.attempted:
        return (
            label
            + "ARTIFACT_UNCONFIRMED | An answer was already requested. Do not repeat it."
        )
    review.tickets.add(key + ":1")
    options = [f"{a} (player={first}) artifact_choice={key}:1"]
    if b and int(second) >= 0:
        review.tickets.add(key + ":2")
        options.append(f"{b} (player={second}) artifact_choice={key}:2")
    return (
        label
        + "Use unit_action with this unit_id, action='choose_artifact' and one exact artifact_choice.\n"
        + "\n".join(options)
    )


def _excavate(unit_id: int) -> str:
    return f"""
{_lua_get_unit(unit_id)}
local row=GameInfo.Units[unit:GetType()]
local op=GameInfo.UnitOperations["UNITOPERATION_EXCAVATE"]
if not row or row.UnitType~="UNIT_ARCHAEOLOGIST" or not op
    or UnitManager.CanStartOperation(unit,op.Hash,nil,false,false)~=true then
    {_bail("ERR:EXCAVATION_UNAVAILABLE|No order sent.")}
end
local id=unit:GetID()
if UnitManager.RequestOperation(unit,op.Hash,{{}})==false then
    {_bail("ERR:EXCAVATION_REJECTED|No alternative sent.")}
end
print("EXCAVATION_REQUESTED|"..id)
print("{SENTINEL}")
"""


def _submit(uid: int, key: str, button: int, *, dialog: bool) -> str:
    prefix = (
        "local me=Game.GetLocalPlayer()\n"
        + _CURRENT
        + f"""
local state,current,a,b,id=artifact()
local choice={button}==1 and a or b
if current~={lua_str(key)} or id~={lua_int(uid)} or not choice then
    {_bail("ARTIFACT_CHANGED")}
end
"""
    )
    if dialog:
        action = f"""
if ContextPtr:GetID()~="ChooseArtifact" or ContextPtr:IsHidden()~=false
    or g_ActingPlayerID~=a or (b and g_TargetPlayerID~=b)
    or Controls.Button{button}:IsHidden()~=false or Controls.Button{button}:IsDisabled()~=false
    or Controls.Button2:IsHidden()~=(b==nil) or UI.HasSentTurnComplete()~=false then
    {_bail("ARTIFACT_CHANGED")}
end
OnButton{button}()
"""
    else:
        action = (
            POPUP_VISIBILITY
            + f"""
if {popup_check("ChooseArtifact")}~=false then {_bail("ARTIFACT_CHANGED")} end
local params={{[PlayerOperations.PARAM_PLAYER_ONE]=choice}}
if UI.RequestPlayerOperation(me,PlayerOperations.CHOOSE_ARTIFACT_PLAYER,params)==false then
    {_bail("ARTIFACT_REJECTED")}
end
"""
        )
    return prefix + action + f'print("ARTIFACT_REQUESTED")\nprint("{SENTINEL}")'


async def read_choice(conn: GameConnection, review: ArtifactReview) -> str | None:
    review.tickets.clear()
    try:
        return _choice(await conn.execute_write(_READ), review)
    except BindingError:
        raise
    except (LuaError, OSError, EOFError, ValueError):
        return None


async def excavate(conn: GameConnection, unit_id: int, review: ArtifactReview) -> str:
    if unit_id < 65536:
        return "EXCAVATION_UNAVAILABLE | Use the full unit ID from get_units."
    review.tickets.clear()
    rows = await conn.execute_write(_excavate(unit_id))
    if len(rows) == 1 and rows[0].startswith("ERR:"):
        return rows[0]
    if rows != [f"EXCAVATION_REQUESTED|{unit_id}"]:
        return "EXCAVATION_UNCONFIRMED | Do not repeat."
    observed = await observe(lambda: conn.execute_write(_READ), lambda x: x == ["NONE"])
    return (
        _choice(observed, review)
        or "EXCAVATION_REQUESTED | Review get_units and get_notifications. Do not repeat."
    )


async def choose(
    conn: GameConnection, unit_id: int, selection: str, review: ArtifactReview
) -> str:
    match = re.fullmatch(r"(\d+:\d+:(\d+):\d+:[0-5]:\d+:-?\d+):([12])", selection)
    if (
        not match
        or match[2] != str(unit_id)
        or selection not in review.tickets
        or match[1] == review.attempted
    ):
        return "ARTIFACT_CHANGED | Use an exact choice from get_units. No answer sent."

    visibility = (
        POPUP_VISIBILITY
        + f'print("VIEW|"..tostring({popup_check("ChooseArtifact")}))\nprint("{SENTINEL}")'
    )
    panel = await conn.execute_write(visibility)
    if panel not in (["VIEW|true"], ["VIEW|false"]):
        return "ARTIFACT_UNAVAILABLE | Panel not confirmed. No answer sent."
    dialog = panel == ["VIEW|true"]
    command = _submit(unit_id, match[1], int(match[3]), dialog=dialog)
    if dialog:
        indices = [
            i for i, name in (conn.lua_states or {}).items() if name == "ChooseArtifact"
        ]
        if len(indices) != 1:
            return "ARTIFACT_UNAVAILABLE | Unable to confirm the open panel."
    review.tickets.clear()
    review.attempted = match[1]
    if dialog:
        reply = await conn.execute_in_state(
            indices[0], command, retry_on_disconnect=False
        )
    else:
        reply = await conn.execute_write(command)
    if reply in (["ARTIFACT_CHANGED"], ["ARTIFACT_REJECTED"]):
        review.attempted = None
        return reply[0] + " | Review get_units. No fallback submitted."
    if reply == ["ARTIFACT_REQUESTED"]:
        rows = await observe(
            lambda: conn.execute_write(_READ),
            lambda rows: bool(
                rows and rows[0].startswith("ARTIFACT_CHOICE|" + match[1] + "|")
            ),
        )
        if rows == ["NONE"]:
            return "ARTIFACT_CHOICE_CLEARED | No pending artifact choice."
        next_choice = _choice(rows, review)
        if next_choice and not rows[0].startswith("ARTIFACT_CHOICE|" + match[1] + "|"):
            return "ARTIFACT_CHOICE_CLEARED\n" + next_choice
    return "ARTIFACT_UNCONFIRMED | No second choice sent. Verify get_units."
