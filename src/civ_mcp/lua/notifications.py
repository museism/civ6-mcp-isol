"""Notifications domain — Lua builders and parsers."""

from __future__ import annotations

from civ_mcp.lua._helpers import SENTINEL
from civ_mcp.lua.models import GameNotification


def build_end_turn_blocking_query() -> str:
    """Check for ALL EndTurnBlocking notifications (InGame context).

    Iterates every notification and emits a BLOCKING| line for each unique
    blocking type found.  This lets the caller see everything that needs
    resolving in a single round-trip instead of peeling one blocker at a time.
    """
    return (
        NATIVE_BLOCKER
        + """
local me = Game.GetLocalPlayer()
local list = NotificationManager.GetList(me)
local seen = {}
local found = 0
if list then
    for _, nid in ipairs(list) do
        local entry = NotificationManager.Find(me, nid)
        if entry and not entry:IsDismissed() then
            local bt = entry:GetEndTurnBlocking()
            if bt and bt ~= (EndTurnBlockingTypes.NO_ENDTURN_BLOCKING or 0) then
                local typeName = blockerName(bt)
                if not seen[typeName] then
                    seen[typeName] = true
                    local msg = (entry:GetMessage() or ""):gsub("|", "/")
                    print("BLOCKING|" .. typeName .. "|" .. msg)
                    found = found + 1
                end
            end
        end
    end
end
if found == 0 then print("NONE") end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)
    )


def build_end_turn() -> str:
    return """
if UI.RequestAction(ActionTypes.ACTION_ENDTURN) == false then
    print("TURN_BLOCKED|REFUSED")
else
    print("OK:TURN_ENDED")
end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)


def build_notifications_query() -> str:
    """Query NotificationManager for active notifications (InGame context)."""
    return """
local me = Game.GetLocalPlayer()
local nm = NotificationManager
local list = nm.GetList(me)
local total = 0
local emitted = 0
if list then
    total = #list
    for _, nID in ipairs(list) do
        pcall(function()
            local entry = nm.Find(me, nID)
            if entry and not entry:IsDismissed() then
                local typeName = entry:GetTypeName() or "UNKNOWN"
                local msg = (entry:GetMessage() or ""):gsub("|", "/")
                if typeName:find("WONDER") then
                    pcall(function()
                        local wx, wy = entry:GetLocation()
                        if wx and wx >= 0 then
                            local wPlot = Map.GetPlot(wx, wy)
                            if wPlot then
                                local wOwner = wPlot:GetOwner()
                                if wOwner and wOwner >= 0 and PlayerConfigurations[wOwner] then
                                    local civShort = Locale.Lookup(PlayerConfigurations[wOwner]:GetCivilizationShortDescription())
                                    if civShort then msg = msg .. " [" .. civShort .. "]" end
                                end
                                local dt = wPlot:GetDistrictType()
                                if dt and dt >= 0 and GameInfo.Districts[dt] then
                                    local dName = Locale.Lookup(GameInfo.Districts[dt].Name)
                                    if dName then msg = msg .. " (" .. dName .. ")" end
                                end
                            end
                        end
                    end)
                end
                local turn = entry:GetAddedTurn() or -1
                local x, y = -1, -1
                pcall(function() x, y = entry:GetLocation() end)
                if x == nil then x = -1 end
                if y == nil then y = -1 end
                print("NOTIF|" .. typeName .. "|" .. msg .. "|" .. turn .. "|" .. x .. "," .. y)
                emitted = emitted + 1
            end
        end)
    end
end
print("TOTAL|" .. total .. "|" .. emitted)
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)


def parse_notifications_response(lines: list[str]) -> list[GameNotification]:
    """Parse NOTIF| lines from build_notifications_query."""
    notifs = []
    for line in lines:
        if not line.startswith("NOTIF|"):
            continue
        parts = line.split("|")
        if len(parts) < 5:
            continue
        x_str, y_str = parts[4].split(",")
        type_name = parts[1]
        is_action = any(kw in type_name.upper() for kw in _ACTION_KEYWORDS)
        hint = NOTIFICATION_TOOL_MAP.get(type_name)
        notifs.append(
            GameNotification(
                type_name=type_name,
                message=parts[2],
                turn=int(parts[3]),
                x=int(x_str),
                y=int(y_str),
                is_action_required=is_action,
                resolution_hint=hint,
            )
        )
    return notifs


def parse_end_turn_blocking(lines: list[str]) -> list[tuple[str, str]]:
    """Parse blocking query response.

    Returns a list of (blocking_type, message) tuples — one per unique blocker.
    Empty list means no blockers.
    """
    blockers: list[tuple[str, str]] = []
    for line in lines:
        if line == "NONE":
            return []
        if line.startswith("BLOCKING|"):
            parts = line.split("|")
            blocking_type = parts[1] if len(parts) > 1 else "UNKNOWN"
            msg = parts[2] if len(parts) > 2 else ""
            blockers.append((blocking_type, msg))
    return blockers


NOTIFICATION_TOOL_MAP: dict[str, str] = {
    "NOTIFICATION_CHOOSE_ARTIFACT_PLAYER": "get_units then unit_action(action='choose_artifact')",
    "NOTIFICATION_CHOOSE_TECH": "set_research(tech_or_civic=..., category='tech')",
    "NOTIFICATION_CHOOSE_CIVIC": "set_research(tech_or_civic=..., category='civic')",
    "NOTIFICATION_CHOOSE_CITY_PRODUCTION": "set_city_production(city_id=..., item_type=..., item_name=...)",
    "NOTIFICATION_FILL_CIVIC_SLOT": "get_policies() then set_policies(assignments='...')",
    "NOTIFICATION_CONSIDER_GOVERNMENT_CHANGE": "get_policies() then set_policies()",
    "NOTIFICATION_CHOOSE_PANTHEON": "get_pantheon_beliefs() then choose_pantheon(belief_type=...)",
    "NOTIFICATION_CHOOSE_RELIGION": "get_religion_beliefs() then found_religion(religion_type=..., follower_belief=..., founder_belief=...)",
    "NOTIFICATION_CHOOSE_BELIEF": "get_religion_beliefs() then found_religion(religion_type=..., follower_belief=..., founder_belief=...)",
    "NOTIFICATION_DIPLOMACY_SESSION": "get_pending_diplomacy() then respond_to_diplomacy()",
    "NOTIFICATION_UNIT_PROMOTION_AVAILABLE": "get_unit_promotions(unit_id=...) then promote_unit()",
    "NOTIFICATION_CLAIM_GREAT_PERSON": "get_great_people() then recruit_great_person(individual_id=...) or patronize_great_person(individual_id=...) or reject_great_person(individual_id=...)",
    "NOTIFICATION_GIVE_INFLUENCE_TOKEN": "get_city_states() then send_envoy(player_id=...)",
    "NOTIFICATION_GOVERNOR_APPOINTMENT_AVAILABLE": "get_governors() then appoint_governor()",
    "NOTIFICATION_GOVERNOR_PROMOTION_AVAILABLE": "get_governors() then promote_governor()",
    "NOTIFICATION_GOVERNOR_OPPORTUNITY_AVAILABLE": "get_governors() then appoint_governor() or promote_governor()",
    "NOTIFICATION_GOVERNOR_IDLE": "get_governors() then assign_governor()",
    "NOTIFICATION_TURNBLOCKER_EMERGENCY": "Check get_world_congress() for the current emergency",
    "NOTIFICATION_COMMEMORATION_AVAILABLE": "get_dedications() then choose_dedication(dedication_index=...)",
    "NOTIFICATION_WORLD_CONGRESS_BLOCKING": "get_world_congress() then queue_wc_votes()",
    "NOTIFICATION_WORLD_CONGRESS_RESULTS": "get_world_congress() (review results)",
    "NOTIFICATION_WORLD_CONGRESS_SPECIAL_SESSION_BLOCKING": "get_world_congress() then queue_wc_votes()",
    "NOTIFICATION_COMMAND_UNITS": "Check get_turn_status and get_units for individual orders",
}


_ACTION_KEYWORDS = (
    "CHOOSE",
    "FILL",
    "CONSIDER",
    "GOVERNOR",
    "PANTHEON",
    "PROMOTION",
    "CLAIM",
    "INFLUENCE_TOKEN",
    "COMMEMORATION",
    "WORLD_CONGRESS",
    "ESCAPE",
)


BLOCKING_TOOL_MAP: dict[str, str] = {
    "ENDTURN_BLOCKING_GOVERNOR_APPOINTMENT": "Use get_governors() then appoint_governor()",
    "ENDTURN_BLOCKING_GOVERNOR_OPPORTUNITY": "Review get_governors() then appoint_governor() or promote_governor()",
    "ENDTURN_BLOCKING_GOVERNOR_PROMOTION": "Review get_governors() then promote_governor()",
    "ENDTURN_BLOCKING_GOVERNOR_IDLE": "Check get_governors() for unassigned governors",
    "ENDTURN_BLOCKING_CLAIM_GREAT_PERSON": "Check get_great_people() then recruit_great_person() or reject_great_person()",
    "ENDTURN_BLOCKING_RELIGION": "Review get_religion_beliefs() before found_religion()",
    "ENDTURN_BLOCKING_BELIEF": "Review get_religion_beliefs() for a required belief",
    "ENDTURN_BLOCKING_EMERGENCY_NEEDS_ATTENTION": "Check get_world_congress() for the current emergency",
    "ENDTURN_BLOCKING_ARTIFACT": "Use get_units to review ARTIFACT_CHOICE before unit_action(action='choose_artifact')",
    "ENDTURN_BLOCKING_SPY_CHOOSE_DRAGNET_PRIORITY": "Check get_spies() for a dragnet decision. No priority selected.",
    "ENDTURN_BLOCKING_UNIT_PROMOTION": "Use get_unit_promotions(unit_id=...) then promote_unit()",
    "ENDTURN_BLOCKING_FILL_CIVIC_SLOT": "Use get_policies() then set_policies()",
    "ENDTURN_BLOCKING_PRODUCTION": "Use set_city_production()",
    "ENDTURN_BLOCKING_RESEARCH": "Use set_research()",
    "ENDTURN_BLOCKING_CIVIC": "Use set_research(category='civic')",
    "ENDTURN_BLOCKING_UNITS": "Move or skip individual units after reviewing get_units",
    "ENDTURN_BLOCKING_UNIT_NEEDS_ORDERS": "Use get_units and give individual orders",
    "ENDTURN_BLOCKING_PANTHEON": "Use get_pantheon_beliefs() then choose_pantheon(belief_type=...)",
    "ENDTURN_BLOCKING_STACKED_UNITS": "Move units — cannot stack military units",
    "ENDTURN_BLOCKING_CONSIDER_GOVERNMENT_CHANGE": "Consider Changing Governments",
    "ENDTURN_BLOCKING_COMMEMORATION_AVAILABLE": "Use get_dedications() then choose_dedication(dedication_index=...)",
    "ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION": "Use get_world_congress() to review resolutions, then queue_wc_votes() for your choices",
    "ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK": "Review get_world_congress(). Between meetings, end_turn acknowledges this notice without voting.",
    "ENDTURN_BLOCKING_WORLD_CONGRESS_SPECIAL_SESSION": "Use get_world_congress() to review the special session",
    "ENDTURN_BLOCKING_CONSIDER_RAZE_CITY": "Use city_action(city_id=..., action='keep') or 'raze'/'liberate_founder'/'liberate_previous'",
    "ENDTURN_BLOCKING_CONSIDER_DISLOYAL_CITY": "Use city_action(city_id=..., action='keep') or 'reject'",
    "ENDTURN_BLOCKING_GIVE_INFLUENCE_TOKEN": "Use get_city_states() then send_envoy(player_id=...)",
    "ENDTURN_BLOCKING_SPY_CHOOSE_ESCAPE_ROUTE": "Review get_spies() for a pending spy escape",
}

# The enum is an indexable proxy on some builds, so pairs() alone may find
# nothing. Resolve the named fields first. No localized text is parsed.
NATIVE_BLOCKER = """
local function blockerName(value)
    local kinds=EndTurnBlockingTypes
    for _,name in ipairs({__NAMES__}) do
        if kinds[name]==value then return name end
    end
    for name,kind in pairs(kinds) do
        if kind==value and type(name)=="string" and name:match("^ENDTURN_BLOCKING_[A-Z_]+$") then
            return name
        end
    end
    return "UNKNOWN"
end
local function currentBlocker(me)
    local kind=NotificationManager.GetFirstEndTurnBlocking(me)
    if type(kind)~="number" or kind==EndTurnBlockingTypes.NO_ENDTURN_BLOCKING then return end
    local note=NotificationManager.FindEndTurnBlocking(kind,me)
    if not note or note:IsDismissed()~=false or note:GetEndTurnBlocking()~=kind then return end
    return blockerName(kind),note
end
""".replace("__NAMES__", ", ".join(f'"{key}"' for key in BLOCKING_TOOL_MAP))

# Only a first, live, identity-matched notification is authoritative here.
# Unit orders have their own readiness test: standing orders can retain moves.
# Consideration reminders are handled before the snapshot.
UNIT_BLOCKERS = frozenset(
    {
        "ENDTURN_BLOCKING_UNITS",
        "ENDTURN_BLOCKING_STACKED_UNITS",
        "ENDTURN_BLOCKING_UNIT_NEEDS_ORDERS",
    }
)
ADVISORIES = frozenset(
    {
        "ENDTURN_BLOCKING_GOVERNOR_IDLE",
        "ENDTURN_BLOCKING_CONSIDER_GOVERNMENT_CHANGE",
    }
)
DECISIONS = frozenset(BLOCKING_TOOL_MAP) - UNIT_BLOCKERS - ADVISORIES
LAST_DECISION_CHECK = (
    NATIVE_BLOCKER
    + """
local function pendingChoice()
    local id=Game.GetLocalPlayer()
    local name=currentBlocker(id)
    if not name then return end
    local decisions={__DECISIONS__}
    if not decisions[name] then return end
    -- Recently filled research may still have an old HUD notification.
    if name=="ENDTURN_BLOCKING_RESEARCH" or name=="ENDTURN_BLOCKING_CIVIC" then
        local ok,selected=pcall(function()
            if name=="ENDTURN_BLOCKING_RESEARCH" then
                return Players[id]:GetTechs():GetResearchingTech()
            end
            return Players[id]:GetCulture():GetProgressingCivic()
        end)
        if ok and type(selected)=="number" and selected>=0 then return end
    end
    return name
end
local valid,choice=pcall(pendingChoice)
if valid and choice then
    print("TURN_BLOCKED|"..choice)
    print("{SENTINEL}")
    return
end
""".replace(
        "__DECISIONS__", ", ".join(key + "=true" for key in sorted(DECISIONS))
    ).replace("{SENTINEL}", SENTINEL)
)
