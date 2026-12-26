"""Diplomacy domain — Lua builders and parsers."""

from __future__ import annotations

from civ_mcp.lua._helpers import (
    _LUA_COMPAT,
    SENTINEL,
    _bail,
    _bail_lua,
    _require_feature,
    lua_ident,
    lua_int,
    lua_str,
    raise_if_unsupported,
)
from civ_mcp.lua.models import (
    AgendaInfo,
    CivInfo,
    DealItem,
    DealOptions,
    DiplomacyModifier,
    DiplomacySession,
    PendingDeal,
    TestTradeItem,
    TestTradeResult,
    TradeableCity,
    VisibleCity,
)


def build_diplomacy_query() -> str:
    """Rich diplomacy query — runs in InGame context for GetDiplomaticAI access."""
    return (
        _LUA_COMPAT
        + """
local me = Game.GetLocalPlayer()
local pDiplo = Players[me]:GetDiplomacy()
local pVis = PlayersVisibility[me]
local states = {"ALLIED","DECLARED_FRIEND","FRIENDLY","NEUTRAL","UNFRIENDLY","DENOUNCED","WAR"}
local checkActions = {"DIPLOACTION_DIPLOMATIC_DELEGATION","DIPLOACTION_DECLARE_FRIENDSHIP","DIPLOACTION_DENOUNCE","DIPLOACTION_RESIDENT_EMBASSY","DIPLOACTION_OPEN_BORDERS","DIPLOACTION_MAKE_ALLIANCE"}
for i = 0, 62 do
    if i ~= me and Players[i] and Players[i]:IsAlive() and Players[i]:IsMajor() then
        local cfg = PlayerConfigurations[i]
        local civName = Locale.Lookup(cfg:GetCivilizationShortDescription())
        local leaderName = Locale.Lookup(cfg:GetLeaderName())
        local met = pDiplo:HasMet(i) and "1" or "0"
        local war = pDiplo:IsAtWarWith(i) and "1" or "0"
        if pDiplo:HasMet(i) then
            local ai = Players[i]:GetDiplomaticAI()
            local stateIdx = ai:GetDiplomaticStateIndex(me)
            local stateName = states[stateIdx + 1] or tostring(stateIdx)
            local grievances = civmcpCall(0, pDiplo, "GetGrievancesAgainst", i)
            local vis = pDiplo:GetVisibilityOn(i)
            local hasDel = pDiplo:HasDelegationAt(i) and "1" or "0"
            local hasEmb = pDiplo:HasEmbassyAt(i) and "1" or "0"
            local theyDel = Players[i]:GetDiplomacy():HasDelegationAt(me) and "1" or "0"
            local theyEmb = Players[i]:GetDiplomacy():HasEmbassyAt(me) and "1" or "0"
            print("CIV|" .. i .. "|" .. civName .. "|" .. leaderName .. "|" .. met .. "|" .. war .. "|" .. stateName .. "|" .. grievances .. "|" .. vis .. "|" .. hasDel .. "|" .. hasEmb .. "|" .. theyDel .. "|" .. theyEmb)
            local okMil, milStr = pcall(function() return Players[i]:GetStats():GetMilitaryStrength() end)
            local okMyMil, myMilStr = pcall(function() return Players[me]:GetStats():GetMilitaryStrength() end)
            if okMil and okMyMil then print("MILITARY|" .. i .. "|" .. (milStr or 0) .. "|" .. (myMilStr or 0)) end
            local nCivCities = 0
            for _, ec in Players[i]:GetCities():Members() do
                nCivCities = nCivCities + 1
                local ecx, ecy = ec:GetX(), ec:GetY()
                if pVis:IsRevealed(ecx, ecy) then
                    local ecName = Locale.Lookup(ec:GetName())
                    local ecPop = ec:GetPopulation()
                    local ecLoy, ecLoyPT = 100, 0
                    local ecCult = civmcpCall(nil, ec, "GetCulturalIdentity")
                    if ecCult then ecLoy = ecCult:GetLoyalty(); ecLoyPT = ecCult:GetLoyaltyPerTurn() end
                    local ecWalls, ecDef = 0, 0
                    pcall(function()
                        for _, d in ec:GetDistricts():Members() do
                            local di = GameInfo.Districts[d:GetType()]
                            if di and di.DistrictType == "DISTRICT_CITY_CENTER" then
                                ecWalls = d:GetMaxDamage(DefenseTypes.DISTRICT_OUTER) or 0
                                ecDef = ec:GetStrengthValue() or 0
                                break
                            end
                        end
                    end)
                    print("ECITY|" .. i .. "|" .. ecName:gsub("|","/") .. "|" .. ecx .. "," .. ecy .. "|" .. ecPop .. "|" .. string.format("%.0f|%.1f", ecLoy, ecLoyPT) .. "|" .. ecWalls .. "|" .. ecDef)
                end
            end
            print("CIVCITIES|" .. i .. "|" .. nCivCities)
            local mods = ai:GetDiplomaticModifiers(me)
            if mods then
                for _, mod in ipairs(mods) do
                    local txt = tostring(mod.Text):gsub("|", "/")
                    print("MOD|" .. i .. "|" .. mod.Score .. "|" .. txt)
                end
            end
            if stateIdx == 0 then
                local ok3, aType = pcall(function() return pDiplo:GetAllianceType(i) end)
                if ok3 and aType and aType >= 0 then
                    local aNames = {"RESEARCH","CULTURAL","ECONOMIC","MILITARY","RELIGIOUS"}
                    local aLevel = 1
                    pcall(function() aLevel = pDiplo:GetAllianceLevel(i) or 1 end)
                    print("ALLIANCE|" .. i .. "|" .. (aNames[aType+1] or tostring(aType)) .. "|" .. aLevel)
                end
            end
            local avail = {}
            for _, aName in ipairs(checkActions) do
                local ok2, valid = pcall(function() return pDiplo:IsDiplomaticActionValid(aName, i, false) end)
                if ok2 and valid then
                    local label = aName:gsub("DIPLOACTION_", "")
                    if label == "OPEN_BORDERS" then label = "Open Borders (via propose_trade)" end
                    table.insert(avail, label)
                end
            end
            if not pDiplo:IsAtWarWith(i) then
                local canWar = false
                pcall(function() canWar = pDiplo:CanDeclareWarOn(i) end)
                if canWar then table.insert(avail, "DECLARE_WAR") end
            end
            if #avail > 0 then print("ACTIONS|" .. i .. "|" .. table.concat(avail, ",")) end
            -- Agendas (visibility-gated: historical always, random only at SECRET+)
            local okAg, agendas = pcall(function() return Players[i]:GetAgendaTypes() end)
            if okAg and agendas then
                local histSet = {}
                local leaderType = cfg:GetLeaderTypeName()
                for ha in GameInfo.HistoricalAgendas() do
                    if ha.LeaderType == leaderType then
                        local aDef = GameInfo.Agendas[ha.AgendaType]
                        if aDef then histSet[aDef.Index] = true end
                    end
                end
                local vis = pDiplo:GetVisibilityOn(i)
                for _, agIdx in ipairs(agendas) do
                    local aDef = GameInfo.Agendas[agIdx]
                    if aDef then
                        local isHist = histSet[agIdx] or false
                        if isHist then
                            print("AGENDA|" .. i .. "|HISTORICAL|" .. Locale.Lookup(aDef.Name) .. "|" .. Locale.Lookup(aDef.Description))
                        elseif vis >= 3 then
                            print("AGENDA|" .. i .. "|HIDDEN|" .. Locale.Lookup(aDef.Name) .. "|" .. Locale.Lookup(aDef.Description))
                        else
                            print("AGENDA|" .. i .. "|HIDDEN|???|Requires Secret diplomatic visibility (spy or alliance)")
                        end
                    end
                end
            end
            local okPact, hasPact = pcall(function() return Players[i]:GetDiplomacy():HasDefensivePact(me) end)
            if okPact and hasPact then print("PACT|" .. i .. "|DEFENSIVE") end
        else
            print("CIV|" .. i .. "|Unmet Civilization|Unknown Leader|" .. met .. "|" .. war .. "|UNKNOWN|0|0|0|0|0|0")
        end
    end
end
-- Scan for third-party defensive pacts
for i = 0, 62 do
    if i ~= me and Players[i] and Players[i]:IsAlive() and Players[i]:IsMajor() and pDiplo:HasMet(i) then
        for j = i+1, 62 do
            if j ~= me and Players[j] and Players[j]:IsAlive() and Players[j]:IsMajor() and pDiplo:HasMet(j) then
                local okP, hp = pcall(function() return Players[i]:GetDiplomacy():HasDefensivePact(j) end)
                if okP and hp then print("PACT|" .. i .. "|" .. j .. "|DEFENSIVE") end
            end
        end
    end
end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)
    )


# InGame may expose the same panel directly or under the Diplomacy container.
# Resolve its visible root before reading any children. Looking up the two
# button paths independently can pick up a recycled choice on a hidden panel.
_LUA_DIPLOMACY_VIEW = """
local function diplomacyView(name)
    local roots = {}
    local visible, found = nil, false
    for _, prefix in ipairs({"/InGame/", "/InGame/Diplomacy/"}) do
        local path = prefix .. name
        local view = ContextPtr:LookUpControl(path)
        if view then
            found = true
            local hidden = view:IsHidden()
            if hidden == false then
                if visible and visible ~= view then return nil, "UNKNOWN" end
                visible = view
                roots[#roots+1] = path
            elseif hidden ~= true then
                return nil, "UNKNOWN"
            end
        end
    end
    if not visible then return nil, found and "HIDDEN" or "MISSING" end
    local function child(id)
        for _, root in ipairs(roots) do
            local control = ContextPtr:LookUpControl(root .. "/" .. id)
            if control then return control end
        end
    end
    return child, "VISIBLE"
end
"""


# GetWorkingDeal(INCOMING) can retain the terms of a completed trade even
# during a later delegation from that same leader. The game's
# DiplomacyActionView.MakeDeal_TestValid checks the initiator and the deal,
# and DiplomacyDealView.OnShowMakeDeal/OnShowMakeDemand shows the actual
# negotiation panel. HasPendingDeal alone indicates an outstanding send,
# not whether we can accept the working deal.
_LUA_INCOMING_DEAL = """
local function incomingDeal(me, other, sid)
    if not sid or sid < 0 then return nil end
    local ok, deal = pcall(function()
        local view = diplomacyView("DiplomacyDealView")
        if not view then return nil end
        local info = DiplomacyManager.GetSessionInfo(sid)
        if not info then return nil end
        local initiatedHere = info.FromPlayer == me and info.ToPlayer == other
        if not initiatedHere and not (info.FromPlayer == other and info.ToPlayer == me) then return nil end
        if DealManager.HasPendingDeal(me, other) then return nil end

        -- Only one panel is visible even if more than one session is open.
        -- Use the same localized heading as DiplomacyDealView.UpdateOtherPlayerText.
        local heading = view("OtherPlayerBubbleName")
        local label = heading and heading.GetText and heading:GetText()
        if label and label ~= "" then
            local leader = PlayerConfigurations[other]:GetLeaderName()
            local expected = Locale.ToUpper(Locale.Lookup("LOC_DIPLOMACY_DEAL_OTHER_PLAYER_SAYS", leader))
            if label ~= expected then return nil end
        end
        -- A counter-offer keeps the initiator of the original session.
        -- The deal view only enables Accept after the AI's response, when
        -- its current terms match the outgoing copy (OnProposeOrAcceptDeal).
        if initiatedHere then
            if not label or label == "" then return nil end
            local btn = view("AcceptDeal")
            if not btn or btn:IsHidden() or btn:IsDisabled() then return nil end
            if not DealManager.AreWorkingDealsEqual(me, other) then return nil end
        end
        local offer = DealManager.GetWorkingDeal(DealDirection.INCOMING, me, other)
        if offer and offer:GetItemCount() > 0 and offer:IsValid() then return offer end
    end)
    if ok then return deal end
end
"""


# DiplomacyActionView.ApplyStatement creates SelectionButton instances in
# ConversationSelectionStack. InstanceManager keeps old instances hidden.
# CHOICE_EXIT is a *normal selection*, even on the first delegation screen
# alongside the two real choices. Only a sole, enabled exit ends the exchange.
_LUA_CONVERSATION = """
local function readConversation(other)
    local trade, state = diplomacyView("DiplomacyDealView")
    if trade then return "DEAL", "" end
    if state == "UNKNOWN" then return "WAIT", "" end
    local view = diplomacyView("DiplomacyActionView")
    if not view then return "WAIT", "" end
    local container = view("ConversationContainer")
    local stack = view("ConversationSelectionStack")
    if not container or container:IsHidden() or not stack or stack:IsHidden() then
        return "WAIT", ""
    end

    -- The conversation panel is shared by all leaders. Check the heading
    -- against the same localized text the game sets in ApplyStatement.
    local heading = view("LeaderResponseName")
    if heading and heading.GetText then
        local name = PlayerConfigurations[other]:GetLeaderName()
        local expected = Locale.ToUpper(Locale.Lookup("LOC_DIPLOMACY_DEAL_OTHER_PLAYER_SAYS", name))
        if heading:GetText() ~= expected then return "OTHER", "" end
    end
    local labels = {}
    local enabled = false
    for _, button in ipairs(stack:GetChildren()) do
        if not button:IsHidden() then
            local label
            for _, child in ipairs(button:GetChildren()) do
                if child:GetID() == "SelectionText" and not child:IsHidden() then
                    label = child:GetText()
                    break
                end
            end
            if not label or label == "" then return "WAIT", "" end
            labels[#labels + 1] = label
            if not button:IsDisabled() then enabled = true end
        end
    end
    if not enabled then return "WAIT", "" end
    if #labels == 1 and labels[1] == Locale.Lookup("LOC_DIPLO_CHOICE_EXIT") then
        return "GOODBYE", "GOODBYE"
    end
    return "ACTIVE", table.concat(labels, ";"):gsub("|", "/")
end

local function conversation(other)
    local ok, phase, labels = pcall(readConversation, other)
    if not ok then return "WAIT", "" end
    return phase, labels
end
"""


def build_diplomacy_session_query() -> str:
    """Check for open diplomacy sessions and return choices (InGame context).

    Also reads the DiplomacyActionView UI controls to capture the leader's
    actual dialogue text, reason/agenda subtext, and visible button labels.
    Button info helps detect goodbye phase (only "Goodbye" button visible).
    """
    return f"""
{_LUA_DIPLOMACY_VIEW}
{_LUA_INCOMING_DEAL}
{_LUA_CONVERSATION}
local me = Game.GetLocalPlayer()
local found = false
local actionView, actionState = diplomacyView("DiplomacyActionView")
local dealView, dealState = diplomacyView("DiplomacyDealView")
-- In overview mode the visible view still owns the last exchange's text.
local conversationPanel = actionView and actionView("ConversationContainer")
if conversationPanel and conversationPanel:IsHidden() then actionView = nil end
-- Some UI variants expose standalone speech labels with no addressable
-- panel. They are descriptive only and never authorize a response.
local function speech(id)
    local ctrl = actionView and actionView(id)
    if actionState == "MISSING" then
        ctrl = ContextPtr:LookUpControl("/InGame/DiplomacyActionView/" .. id)
            or ContextPtr:LookUpControl("/InGame/Diplomacy/DiplomacyActionView/" .. id)
    end
    if not ctrl or (ctrl.IsHidden and ctrl:IsHidden() ~= false) then return "" end
    local ok, text = pcall(ctrl.GetText, ctrl)
    return ok and text or ""
end
local dialogueText = speech("LeaderResponseText")
local reasonText = speech("LeaderReasonText")
for i = 0, 62 do
    if i ~= me and Players[i] and Players[i]:IsAlive() then
        local sid = DiplomacyManager.FindOpenSessionID(me, i)
        if sid and sid >= 0 then
            local cfg = PlayerConfigurations[i]
            local civName = Locale.Lookup(cfg:GetCivilizationShortDescription())
            local leaderName = Locale.Lookup(cfg:GetLeaderName())
            local atWar = Players[me]:GetDiplomacy():IsAtWarWith(i) and "1" or "0"
            local deal = incomingDeal(me, i, sid)
            local phase, buttons = conversation(i)
            local text, reason = dialogueText, reasonText
            if phase == "OTHER" or phase == "DEAL" then text, reason = "", "" end
            local hidden = false
            if phase == "WAIT" and actionState == "HIDDEN" and dealState == "HIDDEN" then
                hidden, text, reason = true, "", ""
            end
            if deal then
                -- The hidden conversation controls can still hold the last exchange.
                text, reason, buttons = "", "", ""
                local ctrl = dealView and dealView("LeaderDialog")
                if ctrl and (not ctrl.IsHidden or ctrl:IsHidden() == false) then
                    local ok, t = pcall(ctrl.GetText, ctrl)
                    if ok and t and t ~= "" then text = t end
                end
            end
            print("SESSION|" .. sid .. "|" .. i .. "|" .. civName .. "|" .. leaderName .. "|" .. text:gsub("|","/") .. "|" .. reason:gsub("|","/") .. "|" .. buttons .. "|" .. atWar .. "|" .. phase .. "|" .. tostring(hidden) .. "|" .. actionState .. "|" .. dealState)
            found = true
            if deal then
                for item in deal:Items() do
                    local fromTag = "THEM"
                    local okF, fromID = pcall(function() return item:GetFromPlayerID() end)
                    if okF and fromID == me then fromTag = "US" end
                    local itype = item:GetType()
                    local typeName = "UNKNOWN"
                    local itemName = "Unknown"
                    local ok3, vid = pcall(function() return item:GetValueTypeID() end); vid = (ok3 and vid) and tostring(vid) or ""
                    local ok4, sid2 = pcall(function() return item:GetSubTypeID() end); sid2 = (ok4 and sid2) and tostring(sid2) or ""
                    local amount = item:GetAmount() or 0
                    local duration = item:GetDuration() or 0
                    if itype == DealItemTypes.AGREEMENTS then
                        typeName = "AGREEMENT"
                        if vid == "OPEN_BORDERS" or sid2 == "DIPLOACTION_OPEN_BORDERS" then itemName = "Open Borders"
                        elseif vid == "JOINT_WAR" or sid2 == "DIPLOACTION_JOINT_WAR" then itemName = "Joint War"
                        elseif string.find(vid, "ALLIANCE") or sid2 == "DIPLOACTION_ALLIANCE" then
                            local aMap = {{RESEARCH="Research", CULTURAL="Cultural", ECONOMIC="Economic", MILITARY="Military", RELIGIOUS="Religious"}}
                            local aKey = string.match(vid, "ALLIANCE_(%w+)")
                            itemName = ((aKey and aMap[aKey]) or aKey or "Unknown") .. " Alliance"
                        else itemName = "" end
                    elseif itype == DealItemTypes.GOLD then
                        typeName = "GOLD"
                        itemName = duration > 0 and "Gold per turn" or "Gold (lump)"
                    elseif itype == DealItemTypes.RESOURCES then
                        typeName = "RESOURCE"
                        itemName = vid ~= "" and vid or "Resource"
                    elseif itype == DealItemTypes.FAVOR then
                        typeName = "FAVOR"; itemName = "Diplomatic Favor"
                    elseif itype == DealItemTypes.CITIES then
                        typeName = "CITY"; itemName = "City"
                    elseif itype == DealItemTypes.GREATWORK then
                        typeName = "GREAT_WORK"; itemName = "Great Work"
                    end
                    if itemName ~= "" and itemName ~= "Unknown" then
                        print("DEAL_ITEM|" .. i .. "|" .. fromTag .. "|" .. typeName .. "|" .. itemName:gsub("|","/") .. "|" .. amount .. "|" .. duration)
                    end
                end
            end
        end
    end
end
if not found then print("NONE") end
print("{SENTINEL}")
"""


def build_diplomacy_choices_query(other_player_id: int) -> str:
    """Get available dialogue choices for an open session with a specific player."""
    return f"""
{_LUA_DIPLOMACY_VIEW}
local me = Game.GetLocalPlayer()
local sid = DiplomacyManager.FindOpenSessionID(me, {other_player_id})
if sid == nil or sid < 0 then {_bail("ERR:NO_SESSION")} end
print("SESSION|" .. sid)
local isVisible = diplomacyView("DiplomacyActionView") ~= nil
print("VISIBLE|" .. tostring(isVisible))
for row in GameInfo.DiplomacySelections() do
    if string.find(row.Type, "FIRST_MEET") or string.find(row.Type, "GREETING") or string.find(row.Type, "DECLARE_FRIEND") or string.find(row.Type, "DENOUNCE") then
        local text = Locale.Lookup(row.Text)
        print("CHOICE|" .. row.Type .. "|" .. row.Key .. "|" .. text)
    end
end
print("{SENTINEL}")
"""


def build_diplomacy_respond(
    other_player_id: int,
    response: str,
    expected_session_id: int | None = None,
    *,
    expected_turn: int | None = None,
    expected_buttons: str | None = None,
) -> str:
    """Recheck the session and live controls in the same frame as the reply.

    The game handles CHOICE_EXIT via ExitConversationMode/CloseSession.
    AddResponse is only meaningful for an actual choice. Check progress on
    a later frame, when the engine has processed the reply.
    """
    lua_ident(response, "response")
    expected = "nil" if expected_session_id is None else lua_int(expected_session_id)
    return f"""
{_LUA_DIPLOMACY_VIEW}
{_LUA_CONVERSATION}
local me = Game.GetLocalPlayer()
local other = {lua_int(other_player_id)}
local expected = {expected}
local expectedTurn = {"nil" if expected_turn is None else lua_int(expected_turn)}
if expectedTurn and Game.GetCurrentGameTurn() ~= expectedTurn then {_bail("ERR:TURN_CHANGED|Check get_game_overview.")} end
local sid = DiplomacyManager.FindOpenSessionID(me, other)
if sid == nil or sid < 0 then {_bail("ERR:NO_SESSION")} end
if expected and sid ~= expected then {_bail("ERR:SESSION_CHANGED|Check get_pending_diplomacy again.")} end
local phase, labels = conversation(other)
local expectedLabels = {"nil" if expected_buttons is None else lua_str(expected_buttons)}
if expectedLabels and phase == "ACTIVE" and labels ~= expectedLabels then
    {_bail("ERR:CHOICES_CHANGED|Review get_pending_diplomacy. Nothing sent.")}
end
if phase == "DEAL" then {_bail("ERR:DEAL_VIEW|Check get_pending_trades before responding.")} end
if phase == "GOODBYE" then
    DiplomacyManager.CloseSession(sid)
    print("OK:SESSION_CLOSED")
    print("{SENTINEL}"); return
end
if phase ~= "ACTIVE" then {_bail("ERR:NOT_READY|Recheck get_pending_diplomacy when the conversation is visible.")} end
if "{response}" == "EXIT" then {_bail("ERR:CHOICES_PENDING|Select a response instead of closing the conversation.")} end
DiplomacyManager.AddResponse(sid, me, "{response}")
print("OK:RESPONSE_SENT|{response}")
print("{SENTINEL}")
"""


def build_check_diplomacy_session_state(other_player_id: int) -> str:
    """Check if a diplomacy session is still open after AddResponse.

    Must be called in a SEPARATE TCP round-trip from AddResponse to give
    the C++ engine time to process the response and transition/close
    the session naturally.  Returns SESSION_OPEN or SESSION_CLOSED.
    """
    return f"""
local me = Game.GetLocalPlayer()
local sid = DiplomacyManager.FindOpenSessionID(me, {lua_int(other_player_id)})
if sid and sid >= 0 then
    print("SESSION_OPEN|" .. sid)
else
    print("SESSION_CLOSED")
end
print("{SENTINEL}")
"""


_WAR_ACTIONS = frozenset(
    {
        "DECLARE_SURPRISE_WAR",
        "DECLARE_FORMAL_WAR",
        "DECLARE_HOLY_WAR",
        "DECLARE_LIBERATION_WAR",
        "DECLARE_RECONQUEST_WAR",
        "DECLARE_PROTECTORATE_WAR",
        "DECLARE_COLONIAL_WAR",
        "DECLARE_TERRITORIAL_WAR",
        "DECLARE_GOLDEN_WAR",
        "DECLARE_WAR_OF_RETRIBUTION",
        "DECLARE_IDEOLOGICAL_WAR",
    }
)


def _lua_diplo_preflight(other_player_id: int) -> str:
    """Never replace, answer or dismiss an existing exchange to start another one."""
    target = lua_int(other_player_id, "other_player_id")
    if not 0 <= target <= 62:
        raise ValueError("Invalid player ID. Check get_diplomacy.")
    return f"""
local me = Game.GetLocalPlayer()
local target = {target}
local pDiplo = Players[me]:GetDiplomacy()
if me == target or not Players[target] or not Players[target]:IsAlive() then
    {_bail("ERR:INVALID_PLAYER|Check get_diplomacy.")}
end
if not pDiplo:HasMet(target) then {_bail(f"ERR:NOT_MET|Have not met player {target}")} end
local name = Locale.Lookup(PlayerConfigurations[target]:GetCivilizationShortDescription())
if DiplomacyManager.HasQueuedSession and DiplomacyManager.HasQueuedSession(me) ~= false then
    {_bail("ERR:ACTIVE_SESSION|Check get_pending_diplomacy and get_pending_trades before starting another exchange.")}
end
for i = 0, 62 do
    if i ~= me and Players[i] then
        local existing = DiplomacyManager.FindOpenSessionID(me, i)
        if existing and existing >= 0 then
            {_bail("ERR:ACTIVE_SESSION|Check get_pending_diplomacy and get_pending_trades before starting another exchange.")}
        end
    end
end
local function pending()
    return DealManager.HasPendingDeal(me, target) or DealManager.HasPendingDeal(target, me)
end
if pending() then
    {_bail("ERR:TRADE_PENDING|An exchange is already pending. Check get_pending_trades and get_pending_diplomacy. Do not resend.")}
end
"""


def build_send_diplo_action(other_player_id: int, action_name: str) -> str:
    """Follow the native action view. A new session never authorizes a reply."""
    lua_ident(action_name, "action")
    if action_name not in _WAR_ACTIONS and action_name not in {
        "DECLARE_FRIENDSHIP",
        "DIPLOMATIC_DELEGATION",
        "RESIDENT_EMBASSY",
        "DENOUNCE",
    }:
        return _bail(
            "ERR:INVALID_ACTION|Unknown diplomatic action. Check get_diplomacy."
        )
    session_str = (
        "DECLARE_FRIEND" if action_name == "DECLARE_FRIENDSHIP" else action_name
    )
    if action_name in _WAR_ACTIONS:
        validation_block = f"""
if pDiplo:IsAtWarWith(target) then
    {_bail("ERR:ALREADY_AT_WAR|Already at war with this player")}
end
if not pDiplo:CanDeclareWarOn(target) then
    {_bail("ERR:CANNOT_DECLARE_WAR|Check friendships, alliances and the peace cooldown.")}
end
if action ~= "DECLARE_SURPRISE_WAR" and not pDiplo:IsDiplomaticActionValid("DIPLOACTION_" .. action, target, false) then
    {_bail("ERR:INVALID_WAR|This casus belli is unavailable. Check get_diplomacy.")}
end"""
    else:
        validation_block = f"""
local fullAction = "DIPLOACTION_" .. action
local valid, results = pDiplo:IsDiplomaticActionValid(fullAction, target, true)
if not valid then
    local reasons = "unknown"
    if results and results.FailureReasons then
        local parts = {{}}
        for _, r in ipairs(results.FailureReasons) do
            local s = tostring(r or "")
            if s:find("OBSOLETE_CIVIC") or s:find("ObsoleteCivic") then
                table.insert(parts, "obsolete (Diplomatic Service civic researched — use embassy instead)")
            else
                local loc = Locale.Lookup(s)
                if loc and loc ~= "" then table.insert(parts, loc) else table.insert(parts, s) end
            end
        end
        if #parts > 0 then reasons = table.concat(parts, "; ") end
    end
    if reasons == "unknown" and action == "DIPLOMATIC_DELEGATION" then
        local dipSvcCivic = GameInfo.Civics["CIVIC_DIPLOMATIC_SERVICE"]
        if dipSvcCivic then
            local hasCivic = false
            pcall(function() hasCivic = Players[me]:GetCulture():HasCivic(dipSvcCivic.Index) end)
            if hasCivic then
                reasons = "obsolete (Diplomatic Service civic researched — use embassy instead)"
            end
        end
    end
    {_bail_lua('"ERR:INVALID|" .. reasons')}
end"""

    return f"""
{_lua_diplo_preflight(other_player_id)}
local action = "{action_name}"
{validation_block}
if DiplomacyManager.RequestSession(me, target, "{session_str}") == false then
    {_bail("ERR:SESSION_REFUSED|Check get_pending_diplomacy.")}
end
local sid = DiplomacyManager.FindOpenSessionID(me, target)
print("OK:REQUESTED|" .. tostring(sid or -1) .. "|" .. name)
print("{SENTINEL}")
"""


def build_diplomatic_outcome(other_player_id: int, action_name: str) -> str:
    """Read a later frame. A closed animation tells us nothing about acceptance."""
    action = lua_ident(action_name, "action")
    if action in _WAR_ACTIONS:
        check = "return pDiplo:IsAtWarWith(target) == true"
    elif action.startswith("ALLIANCE_"):
        check = f"""
        local row = GameInfo.Alliances["{action}"]
        return row and Players[target]:GetDiplomaticAI():GetDiplomaticStateIndex(me) == 0
            and pDiplo:GetAllianceType(target) == row.Index
"""
    else:
        check = {
            "DIPLOMATIC_DELEGATION": "return pDiplo:HasDelegationAt(target) == true",
            "RESIDENT_EMBASSY": "return pDiplo:HasEmbassyAt(target) == true",
            "MAKE_PEACE": "return pDiplo:IsAtWarWith(target) == false",
            "DECLARE_FRIENDSHIP": "return Players[target]:GetDiplomaticAI():GetDiplomaticStateIndex(me) == 1",
            "DENOUNCE": "return pDiplo:HasDenounced(target) == true",
        }.get(action)
        if check is None:
            return _bail("ERR:INVALID_ACTION|Check get_diplomacy.")
    return f"""
{_LUA_DIPLOMACY_VIEW}
{_LUA_CONVERSATION}
local me, target = Game.GetLocalPlayer(), {lua_int(other_player_id)}
local pDiplo = Players[me]:GetDiplomacy()
local ok, confirmed = pcall(function() {check} end)
local sid = DiplomacyManager.FindOpenSessionID(me, target)
local phase = "IDLE"
if sid and sid >= 0 then
    phase = conversation(target)
elseif DealManager.HasPendingDeal(me, target) or DealManager.HasPendingDeal(target, me) then
    phase = "PENDING"
end
print("OUTCOME|" .. (ok and confirmed and "YES" or "UNKNOWN") .. "|" .. tostring(sid or -1) .. "|" .. phase)
print("{SENTINEL}")
"""


def build_deal_options_query(other_player_id: int) -> str:
    """Show what both sides can trade — resources, gold, favor, agreements (InGame)."""
    return f"""
local me = Game.GetLocalPlayer()
local target = {other_player_id}
local pDiplo = Players[me]:GetDiplomacy()
if not Players[target] or not Players[target]:IsAlive() then {_bail(f"ERR:INVALID_PLAYER|Player {other_player_id} not found")} end
if not pDiplo:HasMet(target) then {_bail(f"ERR:NOT_MET|Have not met player {other_player_id}")} end
local name = Locale.Lookup(PlayerConfigurations[target]:GetCivilizationShortDescription())
print("CIV|" .. target .. "|" .. name:gsub("|","/"))
local ourGold = math.floor(Players[me]:GetTreasury():GetGoldBalance())
local ourGPT = math.floor(Players[me]:GetTreasury():GetGoldYield() - Players[me]:GetTreasury():GetTotalMaintenance())
local ourFavor = 0
pcall(function() ourFavor = math.floor(Players[me]:GetFavor() or 0) end)
local theirGold = math.floor(Players[target]:GetTreasury():GetGoldBalance())
local theirGPT = math.floor(Players[target]:GetTreasury():GetGoldYield() - Players[target]:GetTreasury():GetTotalMaintenance())
local theirFavor = 0
pcall(function() theirFavor = math.floor(Players[target]:GetFavor() or 0) end)
print("ECON|" .. ourGold .. "|" .. ourGPT .. "|" .. ourFavor .. "|" .. theirGold .. "|" .. theirGPT .. "|" .. theirFavor)
for row in GameInfo.Resources() do
    local ourAmt = Players[me]:GetResources():GetResourceAmount(row.Index)
    local theirAmt = Players[target]:GetResources():GetResourceAmount(row.Index)
    if ourAmt > 0 or theirAmt > 0 then
        local rClass = row.ResourceClassType or ""
        local rName = Locale.Lookup(row.Name)
        print("RES|" .. rName:gsub("|","/") .. "|" .. row.ResourceType .. "|" .. rClass .. "|" .. ourAmt .. "|" .. theirAmt)
    end
end
local hasOB = false
pcall(function() hasOB = pDiplo:HasOpenBordersFrom(target) end)
if not hasOB then pcall(function() hasOB = pDiplo:GetVisibilityOn(target) >= 2 end) end
print("OB|" .. (hasOB and "1" or "0"))
local ai = Players[target]:GetDiplomaticAI()
local stateIdx = ai:GetDiplomaticStateIndex(me)
local hasDiploService = false
pcall(function()
    local civic = GameInfo.Civics["CIVIC_DIPLOMATIC_SERVICE"]
    if civic then hasDiploService = Players[me]:GetCulture():HasCivic(civic.Index) end
end)
local allianceEligible = (stateIdx == 1 and hasDiploService)
local currentAlliance = ""
if stateIdx == 0 then
    local ok3, aType = pcall(function() return pDiplo:GetAllianceType(target) end)
    if ok3 and aType and aType >= 0 then
        local aNames = {{"RESEARCH","CULTURAL","ECONOMIC","MILITARY","RELIGIOUS"}}
        currentAlliance = aNames[aType+1] or ""
    end
end
print("ALLIANCE|" .. (allianceEligible and "1" or "0") .. "|" .. currentAlliance)
for _, city in Players[me]:GetCities():Members() do
    local cName = Locale.Lookup(city:GetName()):gsub("|", "/")
    local cid = city:GetID()
    local pop = city:GetPopulation()
    local isCapital = city:IsCapital() and "1" or "0"
    print("CITY|OURS|" .. cid .. "|" .. cName .. "|" .. pop .. "|" .. isCapital)
end
for _, city in Players[target]:GetCities():Members() do
    local cName = Locale.Lookup(city:GetName()):gsub("|", "/")
    local cid = city:GetID()
    local pop = city:GetPopulation()
    local isCapital = city:IsCapital() and "1" or "0"
    print("CITY|THEIRS|" .. cid .. "|" .. cName .. "|" .. pop .. "|" .. isCapital)
end
print("{SENTINEL}")
"""


def parse_deal_options_response(lines: list[str]) -> DealOptions:
    """Parse the deal options query response."""
    opts = DealOptions(other_player_id=0, other_civ_name="")
    for line in lines:
        if line.startswith("CIV|"):
            parts = line.split("|")
            if len(parts) >= 3:
                opts.other_player_id = int(parts[1])
                opts.other_civ_name = parts[2]
        elif line.startswith("ECON|"):
            parts = line.split("|")
            if len(parts) >= 7:
                opts.our_gold = int(parts[1])
                opts.our_gpt = int(parts[2])
                opts.our_favor = int(parts[3])
                opts.their_gold = int(parts[4])
                opts.their_gpt = int(parts[5])
                opts.their_favor = int(parts[6])
        elif line.startswith("RES|"):
            parts = line.split("|")
            if len(parts) >= 6:
                name = parts[1]
                res_class = parts[3]
                our_amt = int(parts[4])
                their_amt = int(parts[5])
                is_luxury = "LUXURY" in res_class
                is_strategic = "STRATEGIC" in res_class
                if our_amt > 0:
                    label = f"{name} x{our_amt}" if our_amt > 1 else name
                    if is_luxury:
                        opts.our_luxuries.append(label)
                    elif is_strategic:
                        opts.our_strategics.append(label)
                if their_amt > 0:
                    label = f"{name} x{their_amt}" if their_amt > 1 else name
                    if is_luxury:
                        opts.their_luxuries.append(label)
                    elif is_strategic:
                        opts.their_strategics.append(label)
        elif line.startswith("OB|"):
            opts.has_open_borders = line.split("|")[1] == "1"
        elif line.startswith("ALLIANCE|"):
            parts = line.split("|")
            if len(parts) >= 3:
                opts.alliance_eligible = parts[1] == "1"
                if parts[2]:
                    opts.current_alliance = parts[2]
        elif line.startswith("CITY|"):
            parts = line.split("|")
            if len(parts) >= 6:
                city = TradeableCity(
                    city_id=int(parts[2]),
                    name=parts[3],
                    population=int(parts[4]),
                    is_capital=parts[5] == "1",
                )
                if parts[1] == "OURS":
                    opts.our_cities.append(city)
                else:
                    opts.their_cities.append(city)
    return opts


# An offer can change within a single session. Recompute this description
# in the exact frame that sends the reply. It contains no translated UI text.
_OFFER_TERMS = """
local function describeTerms(deal, me, other, sid)
    local terms = {}
    for item in deal:Items() do
        local owner = item:GetFromPlayerID()
        if owner ~= me and owner ~= other then return nil end
        local fields = {owner, item:GetType(), item:GetSubType() or -1,
            item:GetValueType() or -1, item:GetAmount() or 0, item:GetDuration() or 0}
        for n = 1, 6 do
            if type(fields[n]) ~= "number" or fields[n] % 1 ~= 0 then return nil end
        end
        if item:GetType()==DealItemTypes.AGREEMENTS and item:GetSubType()
            and (item:GetSubType()==DealAgreementTypes.JOINT_WAR or item:GetSubType()==DealAgreementTypes.THIRD_PARTY_WAR) then
            local war=item:GetParameterValue("WarType")
            if type(war)~="number" then return nil end
            fields[7]=war
        end
        terms[#terms + 1] = table.concat(fields,",")
    end
    if #terms == 0 or #terms ~= deal:GetItemCount() then return nil end
    table.sort(terms)
    return table.concat({Game.GetCurrentGameTurn(), me, other, sid, table.concat(terms,";")},":")
end
"""


def build_pending_deals_query() -> str:
    """Scan all met players for incoming trade deal offers (InGame context)."""
    return (
        _LUA_DIPLOMACY_VIEW
        + _LUA_INCOMING_DEAL
        + _OFFER_TERMS
        + """
local me = Game.GetLocalPlayer()
local pDiplo = Players[me]:GetDiplomacy()
for i = 0, 62 do
    if i ~= me and Players[i] and Players[i]:IsAlive() and Players[i]:IsMajor() and pDiplo:HasMet(i) then
        local sid = DiplomacyManager.FindOpenSessionID(me, i)
        local deal = incomingDeal(me, i, sid)
        if not deal then
            -- A pending flag can survive without a visible negotiation.
            -- Report it for diagnostics, never as an offer we can accept.
            local known, pending = pcall(function()
                return DealManager.HasPendingDeal(me, i) or DealManager.HasPendingDeal(i, me)
            end)
            if known and pending then
                local cfg = PlayerConfigurations[i]
                local civ = Locale.Lookup(cfg:GetCivilizationShortDescription()):gsub("|","/")
                local leader = Locale.Lookup(cfg:GetLeaderName()):gsub("|","/")
                print("WAITING|" .. i .. "|" .. civ .. "|" .. leader)
            end
        else
            local cfg = PlayerConfigurations[i]
            local civName = Locale.Lookup(cfg:GetCivilizationShortDescription())
            local leaderName = Locale.Lookup(cfg:GetLeaderName())
            print("DEAL|" .. i .. "|" .. civName:gsub("|","/") .. "|" .. leaderName:gsub("|","/"))
            local read, terms = pcall(describeTerms, deal, me, i, sid)
            if read and terms then print("TERMS|" .. i .. "|" .. terms) end
            for item in deal:Items() do
                local fromID = item:GetFromPlayerID()
                local iType = item:GetType()
                local subType = item:GetSubType()
                local amount = item:GetAmount() or 0
                local duration = item:GetDuration() or 0
                local valueType = item:GetValueType() or -1
                local typeName = "UNKNOWN"
                local itemName = "Unknown"
                if iType == DealItemTypes.GOLD then
                    typeName = "GOLD"
                    if duration > 0 then itemName = "Gold per turn" else itemName = "Gold (lump sum)" end
                elseif iType == DealItemTypes.RESOURCES then
                    typeName = "RESOURCE"
                    local res = GameInfo.Resources[valueType]
                    if res then itemName = Locale.Lookup(res.Name) else itemName = "Resource#" .. tostring(valueType) end
                elseif iType == DealItemTypes.AGREEMENTS then
                    typeName = "AGREEMENT"
                    if subType == DealAgreementTypes.OPEN_BORDERS then itemName = "Open Borders"
                    elseif subType and subType == DealAgreementTypes.JOINT_WAR then itemName = "Joint War against player " .. valueType
                    elseif subType and subType == DealAgreementTypes.MAKE_PEACE then itemName = "Make Peace"
                    elseif subType and subType == DealAgreementTypes.ALLIANCE then
                        itemName = "Alliance #" .. valueType
                        pcall(function()
                            for row in GameInfo.Alliances() do
                                if row.Index == valueType or row.Hash == valueType or DB.MakeHash(row.AllianceType) == valueType then
                                    itemName = row.AllianceType
                                    break
                                end
                            end
                        end)
                    else itemName = "Agreement #" .. tostring(subType) .. " target " .. valueType end
                elseif iType == DealItemTypes.FAVOR then
                    typeName = "FAVOR"
                    itemName = "Diplomatic Favor"
                elseif iType == DealItemTypes.CITIES then
                    typeName = "CITY"
                    itemName = "City #" .. valueType
                elseif iType == DealItemTypes.GREATWORK then
                    typeName = "GREAT_WORK"
                    itemName = "Great Work #" .. valueType
                end
                if itemName == "Unknown" then itemName = "Unknown term #" .. tostring(iType) .. " value " .. valueType end
                if itemName ~= "" then
                    local fromTag = "THEM"
                    if fromID == me then fromTag = "US" end
                    print("ITEM|" .. i .. "|" .. fromTag .. "|" .. typeName .. "|" .. itemName:gsub("|","/") .. "|" .. amount .. "|" .. duration)
                end
            end
        end
    end
end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)
    )


def build_respond_to_deal(
    other_player_id: int, accept: bool, *, expected_terms: str | None = None
) -> str:
    """Accept or reject a pending trade deal (InGame context)."""
    action = "DealProposalAction.ACCEPTED" if accept else "DealProposalAction.REJECTED"
    verb = "ACCEPTED" if accept else "REJECTED"
    return f"""
{_LUA_DIPLOMACY_VIEW}
{_LUA_INCOMING_DEAL}
local me = Game.GetLocalPlayer()
local target = {lua_int(other_player_id, "other_player_id")}
{_OFFER_TERMS}
local sid = DiplomacyManager.FindOpenSessionID(me, target)
local deal = incomingDeal(me, target, sid)
if not deal then
    {_bail(f"ERR:NO_DEAL|No active incoming deal with player {other_player_id}. Check get_pending_diplomacy for other encounters.")}
end
local expected = {"nil" if expected_terms is None else lua_str(expected_terms)}
if expected then
    local ok, current = pcall(describeTerms,deal,me,target,sid)
    if not ok or not current or current ~= expected then
        {_bail("ERR:OFFER_CHANGED|The turn, session or terms changed. Review get_pending_trades. Nothing sent.")}
    end
end
-- The game processes the reply asynchronously. A forced CloseSession loop
-- could close the next encounter with this leader before it can be answered.
if DealManager.SendWorkingDeal({action}, me, target) == false then
    {_bail("ERR:REPLY_REFUSED|Recheck get_pending_trades and get_pending_diplomacy.")}
end
local name = Locale.Lookup(PlayerConfigurations[target]:GetCivilizationShortDescription())
print("OK:DEAL_{verb}|" .. name)
print("{SENTINEL}")
"""


def _lua_deal_item(from_var: str, item: dict) -> str:
    """Generate Lua snippet to add one item to the working deal.

    from_var: Lua variable name for the player ID (e.g. "me" or "target").
    item: dict with keys type, amount, and optionally name, duration.
    """
    t = lua_ident(str(item["type"]).upper(), "trade item type")
    amount = lua_int(item.get("amount", 0), "amount")
    duration = lua_int(item.get("duration", 0), "duration")

    if t == "GOLD":
        return (
            f"do local gi = deal:AddItemOfType(DealItemTypes.GOLD, {from_var}) "
            f"if gi then gi:SetAmount({amount}) gi:SetDuration({duration}) end end"
        )
    elif t == "RESOURCE":
        res_name = lua_ident(item["name"], "resource name")
        res_amount = lua_int(item.get("amount", 1), "amount")
        res_duration = lua_int(item.get("duration", 30), "duration")
        return (
            f'do local res = GameInfo.Resources["{res_name}"] '
            f"if res then local ri = deal:AddItemOfType(DealItemTypes.RESOURCES, {from_var}) "
            f"if ri then ri:SetValueType(res.Index) ri:SetAmount({res_amount}) "
            f"ri:SetDuration({res_duration}) end end end"
        )
    elif t == "FAVOR":
        return (
            f"do local fi = deal:AddItemOfType(DealItemTypes.FAVOR, {from_var}) "
            f"if fi then fi:SetAmount({amount}) end end"
        )
    elif t == "AGREEMENT":
        subtype = lua_ident(item["subtype"], "agreement subtype")
        if subtype == "JOINT_WAR":
            return f"""do
    local ai=deal:AddItemOfType(DealItemTypes.AGREEMENTS,{from_var})
    if ai then
        ai:SetSubType(DealAgreementTypes.JOINT_WAR)
        ai:SetDuration(warDuration)
        ai:SetValueType(warTarget)
        ai:SetParameterValue("WarType",warType)
    end
end"""
        return (
            f"do local ai = deal:AddItemOfType(DealItemTypes.AGREEMENTS, {from_var}) "
            f"if ai then ai:SetSubType(DealAgreementTypes.{subtype}) end end"
        )
    elif t == "CITY":
        city_id = lua_int(item["city_id"], "city_id")
        return (
            f"do local ci = deal:AddItemOfType(DealItemTypes.CITIES, {from_var}) "
            f"if ci then ci:SetValueType({city_id}) end end"
        )
    else:
        raise ValueError(f"Unsupported deal item type {t}")


def _lua_require_deal_items(*item_lists: list[dict]) -> str:
    """Lua guard for deal item types that do not exist in every ruleset.

    Diplomatic Favor is Gathering Storm only: DealItemTypes.FAVOR is nil
    elsewhere, and a nil type must not reach deal:AddItemOfType. Emitted
    before the deal is touched; empty when no such item is in the deal.
    """
    for items in item_lists:
        if any(item["type"].upper() == "FAVOR" for item in items):
            return _require_feature("favor_trading")
    return ""


def _trade_options(items: list[dict]) -> str:
    """Validate named items before opening a negotiation or clearing any draft."""
    guards = []
    for it in items:
        kind = lua_ident(it["type"].upper(), "trade item type")
        if kind == "RESOURCE":
            resource = lua_ident(it["name"], "resource name")
            guards.append(
                f'if not GameInfo.Resources["{resource}"] then {_bail("ERR:INVALID_RESOURCE|Check get_trade_options. No negotiation opened.")} end'
            )
        elif kind == "AGREEMENT":
            sub = lua_ident(it["subtype"], "agreement subtype")
            guards.append(
                f"if not DealAgreementTypes.{sub} then "
                + _bail("ERR:INVALID_AGREEMENT|Check get_trade_options.")
                + " end"
            )
            if sub == "JOINT_WAR":
                pid = lua_int(it.get("target"), "joint_war_target")
                if not 0 <= pid <= 62:
                    raise ValueError("Invalid joint war target")
                guards.append(f"""
local warTarget={pid}
local function jointWar()
    if warTarget==me or warTarget==target or not Players[warTarget] or not Players[warTarget]:IsAlive()
        or not pDiplo:HasMet(warTarget) or not DealManager.GetPossibleDealItems then return end
    local draft=DealManager.GetWorkingDeal(DealDirection.OUTGOING,me,target)
    local kind=DealAgreementTypes.JOINT_WAR
    local duration,war
    for _,a in ipairs(DealManager.GetPossibleDealItems(me,target,DealItemTypes.AGREEMENTS,draft) or {{}}) do
        if a.SubType==kind then duration=a.Duration end
    end
    if type(duration)~="number" then return end
    for _,entry in ipairs(DealManager.GetPossibleDealItems(me,target,DealItemTypes.AGREEMENTS,kind,draft) or {{}}) do
        if entry.ForType==warTarget then
            local value=entry.Parameters and entry.Parameters.WarType
            if type(value)~="number" or (war and war~=value) then return end
            war=value
        end
    end
    return war,duration
end
local warType,warDuration=jointWar()
if not warType then {_bail("ERR:WAR_OPTION_UNCONFIRMED|No unique war type for that target. No negotiation opened.")} end
""")
    return "\n".join(guards)


def _draft_check(owner: str, item: dict) -> str:
    kind = lua_ident(item["type"].upper(), "trade item type")
    enum = {"RESOURCE": "RESOURCES", "AGREEMENT": "AGREEMENTS", "CITY": "CITIES"}.get(
        kind, kind
    )
    checks = [f"v:GetFromPlayerID()=={owner}", f"v:GetType()==DealItemTypes.{enum}"]
    if kind in {"GOLD", "FAVOR", "RESOURCE"}:
        amount = lua_int(item.get("amount", 1 if kind == "RESOURCE" else 0), "amount")
        if not 0 < amount < 2**31:
            raise ValueError("Invalid trade amount")
        checks.append(f"v:GetAmount()=={amount}")
    if kind in {"GOLD", "RESOURCE"}:
        duration = lua_int(
            item.get("duration", 30 if kind == "RESOURCE" else 0), "duration"
        )
        checks.append(f"v:GetDuration()=={duration}")
    if kind == "RESOURCE":
        name = lua_ident(item["name"], "resource name")
        checks.append(f'v:GetValueType()==GameInfo.Resources["{name}"].Index')
    elif kind == "AGREEMENT":
        subtype = lua_ident(item["subtype"], "agreement subtype")
        checks.append(f"v:GetSubType()==DealAgreementTypes.{subtype}")
        if subtype == "JOINT_WAR":
            checks.extend(
                (
                    "v:GetValueType()==warTarget",
                    'v:GetParameterValue("WarType")==warType',
                    "v:GetDuration()==warDuration",
                )
            )
    elif kind == "CITY":
        checks.append(f"v:GetValueType()=={lua_int(item['city_id'], 'city_id')}")
    return "function(v) return " + " and ".join(checks) + " end"


def _lua_trade_preflight(
    other_player_id: int, offer_items: list[dict], request_items: list[dict]
) -> str:
    """Shared validation, before opening a session or modifying any draft."""
    return f"""
{_lua_require_deal_items(offer_items, request_items)}
{_lua_diplo_preflight(other_player_id)}
if pDiplo:IsAtWarWith(target) then {_bail("ERR:AT_WAR|Cannot trade while at war")} end
{_trade_options(offer_items + request_items)}
"""


def _lua_open_negotiation() -> str:
    """Open an empty negotiation for a direct proposal after preflight."""
    return f"""
-- Opening a pre-populated deal can automatically send INSPECT before our
-- PROPOSED/EQUALIZE. Open with a clean draft and add the requested terms next.
DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, target)
DiplomacyManager.RequestSession(me, target, "MAKE_DEAL")
local sid = DiplomacyManager.FindOpenSessionID(me, target)
local function ownSession()
    if not sid or sid < 0 or DiplomacyManager.FindOpenSessionID(me, target) ~= sid then return false end
    local info = DiplomacyManager.GetSessionInfo(sid)
    return info and info.FromPlayer == me and info.ToPlayer == target
end
if pending() or not ownSession() then
    {_bail("ERR:TRADE_PENDING|No confirmed negotiation with this leader. Nothing sent. Check get_pending_diplomacy and get_pending_trades.")}
end
local deal = DealManager.GetWorkingDeal(DealDirection.OUTGOING, me, target)
if not deal then {_bail("ERR:NO_DEAL_OBJECT|Failed to get working deal")} end
"""


def _lua_trade_items(offer_items: list[dict], request_items: list[dict]) -> str:
    offer_lua = " ".join(_lua_deal_item("me", item) for item in offer_items)
    request_lua = " ".join(_lua_deal_item("target", item) for item in request_items)
    checks = [_draft_check("me", v) for v in offer_items] + [
        _draft_check("target", v) for v in request_items
    ]
    return f"""
local function prepareDraft()
    if deal:GetItemCount()~=0 then return false end
    {offer_lua}
    {request_lua}
    local expected={{{",".join(checks)}}}
    if deal:GetItemCount()~=#expected then return false end
    for item in deal:Items() do
        local match
        for i,check in ipairs(expected) do
            if check(item) then match=i; break end
        end
        if not match then return false end
        table.remove(expected,match)
    end
    return #expected==0
end
local built,exact=pcall(prepareDraft)
"""


def _lua_populate_trade(offer_items: list[dict], request_items: list[dict]) -> str:
    return f"""
{_lua_trade_items(offer_items, request_items)}
if not built or not exact then
    {_bail("ERR:INCOMPLETE_TRADE|Could not prepare the exact items. No offer was sent.")}
end
"""


def build_propose_trade(
    other_player_id: int,
    offer_items: list[dict],
    request_items: list[dict],
) -> str:
    """Submit the requested terms once. The AI replies asynchronously."""
    return f"""
{_lua_trade_preflight(other_player_id, offer_items, request_items)}
{_lua_open_negotiation()}
{_lua_populate_trade(offer_items, request_items)}
if pending() or not ownSession() then
    {_bail("ERR:TRADE_CHANGED|Nothing sent. Check get_pending_trades and get_pending_diplomacy.")}
end
if DealManager.SendWorkingDeal(DealProposalAction.PROPOSED, me, target) == false then
    {_bail("ERR:TRADE_REFUSED|Check get_pending_trades before trying other terms.")}
end
-- INCOMING can still contain a preview or a prior deal in this frame.
-- PROPOSED does not authorize accepting a different offer or closing a session.
print("OK:PROPOSED|Trade proposed with " .. name)
print("{SENTINEL}")
"""


def build_trade_status_query(other_player_id: int) -> str:
    """Read the post-send state in a later frame without replying to anything."""
    return f"""
{_LUA_DIPLOMACY_VIEW}
{_LUA_INCOMING_DEAL}
local me = Game.GetLocalPlayer()
local target = {lua_int(other_player_id, "other_player_id")}
local sid = DiplomacyManager.FindOpenSessionID(me, target)
if incomingDeal(me, target, sid) then
    print("TRADE|OFFER")
elseif sid and sid >= 0 then
    print("TRADE|SESSION")
elseif DealManager.HasPendingDeal(me, target) or DealManager.HasPendingDeal(target, me) then
    print("TRADE|PENDING")
else
    print("TRADE|IDLE")
end
local ok, ours, theirs = pcall(function()
    return Players[target]:GetDiplomacy():HasOpenBordersFrom(me),
           Players[me]:GetDiplomacy():HasOpenBordersFrom(target)
end)
if ok and ours ~= nil and theirs ~= nil then
    print("BORDERS|" .. tostring(ours) .. "|" .. tostring(theirs))
end
print("{SENTINEL}")
"""


def build_test_trade(
    other_player_id: int,
    offer_items: list[dict],
    request_items: list[dict],
    *,
    token: str = "",
) -> str:
    """Open an empty negotiation. A later poll prices the draft after MAKE_DEAL is acknowledged."""
    return f"""
{_LUA_DIPLOMACY_VIEW}
{_lua_trade_preflight(other_player_id, offer_items, request_items)}
local function items(d)
    local rows = {{}}
    if not d then return rows end
    for item in d:Items() do
        local fromTag = item:GetFromPlayerID() == me and "US" or "THEM"
        local itype = item:GetType()
        local typeName = "UNKNOWN"
        local ok3, vid = pcall(function() return item:GetValueTypeID() end); vid = (ok3 and vid) and tostring(vid) or ""
        local ok4, sid2 = pcall(function() return item:GetSubTypeID() end); sid2 = (ok4 and sid2) and tostring(sid2) or ""
        local amount = item:GetAmount() or 0
        local duration = item:GetDuration() or 0
        if itype == DealItemTypes.GOLD then typeName = "GOLD"
        elseif itype == DealItemTypes.RESOURCES then typeName = "RESOURCE"
        elseif itype == DealItemTypes.AGREEMENTS then typeName = "AGREEMENT"
        elseif itype == DealItemTypes.FAVOR then typeName = "FAVOR"
        elseif itype == DealItemTypes.CITIES then typeName = "CITY"
        elseif itype == DealItemTypes.GREATWORK then typeName = "GREAT_WORK"
        end
        table.insert(rows, "ITEM|" .. fromTag .. "|" .. typeName .. "|" .. amount .. "|" .. duration .. "|" .. vid .. "|" .. sid2)
    end
    return rows
end
local function incoming()
    return items(DealManager.GetWorkingDeal(DealDirection.INCOMING, me, target))
end
local turn = Game.GetCurrentGameTurn()
local q = {{token={lua_str(token)}, phase="OPENING"}}
local function detach()
    if __civmcp_quote == q then __civmcp_quote = nil end
    Events.DiplomacyStatement.Remove(q.statement)
    Events.DiplomacySessionClosed.Remove(q.closed)
end
q.detach = detach

-- Listen before RequestSession, including for synchronous callbacks. The
-- listeners only record observations. Only a subsequent foreground poll
-- can populate a draft, request a price, or close our own finished preview.
function q.statement(sender, recipient, message)
    if __civmcp_quote ~= q or sender ~= target or recipient ~= me then return end
    if Game.GetCurrentGameTurn() ~= turn then q.changed = true; return end
    local sid = message.SessionID
    if not sid or sid < 0 or (q.sid and sid ~= q.sid)
        or DiplomacyManager.GetKeyName(message.StatementType) ~= "MAKE_DEAL" then
        q.changed = true
        return
    end
    local reply = message.RespondingToDealAction
    if q.phase == "OPENING" and reply == 0
        and DiplomacyManager.GetKeyName(message.StatementSubType) == "NONE" then
        q.sid = sid
        q.ready = true
    elseif q.phase == "PRICING" and reply == DealProposalAction.EQUALIZE then
        q.answered = true
        q.failed = message.DealAction == DealProposalAction.EQUALIZE_FAILED
    else
        -- E.g. a formal proposal, an unrelated inspection, or a reused sid.
        q.changed = true
    end
end
function q.closed(sid)
    if sid == q.sid then q.ended = true end
end
local function busy()
    local view, actionState = diplomacyView("DiplomacyActionView")
    local trade, dealState = diplomacyView("DiplomacyDealView")
    if actionState == "UNKNOWN" or dealState == "UNKNOWN" then return true end
    local dialog = view and view("ConversationContainer")
    if view and (not dialog or not dialog:IsHidden()) then return true end
    if trade then
        local accept = trade("AcceptDeal")
        if not accept or (not accept:IsHidden() and not accept:IsDisabled()) then return true end
    end
    return false
end
local function active()
    return "ERR:ACTIVE_SESSION|The preview changed. Recheck diplomacy and trades. No proposal sent."
end
-- The polling request owns the output channel. Capturing this chunk's
-- print would tag the quote as an old response after the next frame.
function q.advance(emit)
    if Game.GetLocalPlayer() ~= me or Game.GetCurrentGameTurn() ~= turn or q.changed then
        return active()
    end
    local sid = DiplomacyManager.FindOpenSessionID(me, target)
    local opened = sid and sid >= 0
    if opened then
        if q.ended or (q.sid and q.sid ~= sid) then return active() end
        local info = DiplomacyManager.GetSessionInfo(sid)
        if not info or info.FromPlayer ~= me or info.ToPlayer ~= target then return active() end
        q.sid = sid
    end
    if pending() then q.idle = false; return "PREVIEW|WAITING" end
    if q.phase == "CLOSING" then
        -- Never close twice. A new session or a delayed pending flag may
        -- surface after CloseSession returns, as seen on turn 57.
        if opened then
            if q.idle then return active() end
            return "PREVIEW|CLOSING"
        end
        if not q.idle then q.idle = true; return "PREVIEW|VERIFYING" end
        if q.error then return q.error end
        emit("CIV|" .. target .. "|" .. name:gsub("|","/"))
        emit("PROPOSED_ITEMS")
        for _, row in ipairs(q.proposed) do emit(row) end
        emit("AI_COUNTER")
        for _, row in ipairs(q.counter) do emit(row) end
        return "PREVIEW_DONE"
    end
    if not opened then
        if q.phase == "OPENING" and not q.ended then return "PREVIEW|OPENING" end
        return active()
    end
    if busy() then return active() end
    if q.phase == "OPENING" then
        if not q.ready then return "PREVIEW|OPENING" end
        local deal = DealManager.GetWorkingDeal(DealDirection.OUTGOING, me, target)
        if not deal or deal:GetItemCount() ~= 0 then return active() end
        q.previous = incoming()
        {_lua_trade_items(offer_items, request_items)}
        if not built or not exact then
            q.error = "ERR:INCOMPLETE_TRADE|Failed to prepare the requested items. No offer sent."
        else
            q.proposed = items(deal)
            q.phase = "PRICING"
            if DealManager.SendWorkingDeal(DealProposalAction.EQUALIZE, me, target)~=false then
                return "PREVIEW|PRICING"
            end
            if busy() then return active() end
            q.error="ERR:PREVIEW_REFUSED|No quote received. Check get_pending_trades."
        end
    else
        if not q.answered then return "PREVIEW|PRICING" end
        -- The event can arrive before the incoming draft is published.
        -- Read the terms after the callback, with both pending flags clear.
        q.counter = incoming()
        if q.failed or #q.counter == 0
            or table.concat(q.previous, ";") == table.concat(q.counter, ";") then
            q.error = "ERR:PREVIEW_UNCONFIRMED|No fresh quote was confirmed. No deal was committed."
        end
    end
    q.phase = "CLOSING"
    DiplomacyManager.CloseSession(sid)
    return "PREVIEW|CLOSING"
end

if not Events or not Events.DiplomacyStatement or not Events.DiplomacySessionClosed then
    {_bail("ERR:PREVIEW_UNAVAILABLE|No diplomacy events. No negotiation opened.")}
end
if __civmcp_quote then __civmcp_quote.detach() end
__civmcp_quote = q
local ok = pcall(function()
    Events.DiplomacyStatement.Add(q.statement)
    Events.DiplomacySessionClosed.Add(q.closed)
    DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, target)
    DiplomacyManager.RequestSession(me, target, "MAKE_DEAL")
    local sid = DiplomacyManager.FindOpenSessionID(me, target)
    if sid and sid >= 0 then
        if q.sid and sid ~= q.sid then q.changed = true end
        q.sid = sid
    end
end)
if not ok then
    detach()
    {_bail("ERR:PREVIEW_UNAVAILABLE|Could not open a verified preview. Check diplomacy before retrying.")}
end
print("PREVIEW|OPENING")
print("{SENTINEL}")
"""


def build_trade_preview_poll(token: str, *, cancel: bool = False) -> str:
    """Advance one verified preview by at most one operation, or detach its observers."""
    return f"""
local q = __civmcp_quote
if not q or q.token ~= {lua_str(token)} then
    {_bail("ERR:PREVIEW_CHANGED|Quote context unavailable. Do not resend.")}
end
if {str(cancel).lower()} then
    q.detach()
    {_bail("PREVIEW_CANCELLED")}
end
local ok, status = pcall(q.advance, print)
if not ok or not status then
    status = "ERR:PREVIEW_UNCONFIRMED|Could not verify the quote. Check pending trades before retrying."
end
if status:sub(1,8) ~= "PREVIEW|" then q.detach() end
print(status)
print("{SENTINEL}")
"""


def parse_test_trade_response(lines: list[str]) -> TestTradeResult:
    """Parse the test trade response."""
    raise_if_unsupported(lines)
    result = TestTradeResult(
        other_player_id=0,
        other_civ_name="",
        proposed=[],
        counter=[],
        rejected=False,
    )
    section = ""
    for line in lines:
        if line.startswith("CIV|"):
            parts = line.split("|")
            if len(parts) >= 3:
                result.other_player_id = int(parts[1])
                result.other_civ_name = parts[2]
        elif line == "PROPOSED_ITEMS":
            section = "proposed"
        elif line == "AI_COUNTER":
            section = "counter"
        elif line == "REJECTED":
            result.rejected = True
        elif line.startswith("ITEM|") and section:
            parts = line.split("|")
            if len(parts) >= 7:
                item = TestTradeItem(
                    side=parts[1],
                    item_type=parts[2],
                    amount=int(parts[3]),
                    duration=int(parts[4]),
                    value_id=parts[5],
                    subtype_id=parts[6],
                )
                if section == "proposed":
                    result.proposed.append(item)
                else:
                    result.counter.append(item)
    return result


def _lua_agreement(agreement: str, alliance_key: str | None = None) -> str:
    """Validate the complete outgoing agreement. Never accept an incoming copy."""
    value = (
        f'((DB and DB.MakeHash and DB.MakeHash("{alliance_key}")) or GameInfo.Alliances["{alliance_key}"].Hash)'
        if alliance_key
        else "nil"
    )
    return f"""
local kind = DealAgreementTypes.{agreement}
local value = {value}
if not kind or ("{agreement}" == "ALLIANCE" and type(value) ~= "number") then
    {_bail("ERR:INVALID_AGREEMENT|This agreement is unavailable.")}
end
{_lua_open_negotiation()}
local function prepare()
    if not kind or deal:GetItemCount() ~= 0 then return false end
    local item = deal:AddItemOfType(DealItemTypes.AGREEMENTS, me)
    if not item then return false end
    item:SetSubType(kind)
    if value then item:SetValueType(value) end
    item:SetLocked(true)
    -- Native validation can add the bilateral counterpart. No concessions.
    deal:Validate()
    if not deal:IsValid() then return false end
    local seen, count = {{}}, 0
    for term in deal:Items() do
        local owner = term:GetFromPlayerID()
        if (owner ~= me and owner ~= target) or seen[owner]
            or term:GetType() ~= DealItemTypes.AGREEMENTS or term:GetSubType() ~= kind
            or (value and term:GetValueType() ~= value) then return false end
        seen[owner], count = true, count + 1
    end
    return seen[me] and count == deal:GetItemCount()
end
local ok, prepared = pcall(prepare)
if not ok or not prepared or pending() or not ownSession() then
    {_bail("ERR:AGREEMENT_UNCONFIRMED|No proposal submitted. Check get_pending_diplomacy and get_pending_trades.")}
end
if DealManager.SendWorkingDeal(DealProposalAction.PROPOSED, me, target) == false then
    {_bail("ERR:TRADE_REFUSED|Check get_pending_trades and get_pending_diplomacy.")}
end
print("OK:PROPOSED|" .. sid .. "|" .. name)
print("{SENTINEL}")
"""


def build_form_alliance(other_player_id: int, alliance_type: str) -> str:
    """Propose only the named alliance and leave any counter-offer for review."""
    lua_ident(alliance_type, "alliance_type")
    alliance_key = f"ALLIANCE_{alliance_type.upper()}"
    return f"""
{_require_feature("alliance_types")}
{_lua_diplo_preflight(other_player_id)}
if not GameInfo.Alliances["{alliance_key}"] then {_bail("ERR:INVALID_ALLIANCE|Check the alliance type.")} end
if pDiplo:IsAtWarWith(target) then {_bail("ERR:AT_WAR|Cannot ally while at war")} end
local stateIdx = Players[target]:GetDiplomaticAI():GetDiplomaticStateIndex(me)
if stateIdx == 0 then {_bail("ERR:ALREADY_ALLIED|Already in an alliance")} end
if stateIdx ~= 1 then {_bail("ERR:NOT_FRIENDS|Must be declared friends first")} end
local civic = GameInfo.Civics["CIVIC_DIPLOMATIC_SERVICE"]
if not civic or not Players[me]:GetCulture():HasCivic(civic.Index) then
    {_bail("ERR:NO_CIVIC|Diplomatic Service civic required for alliances")}
end
{_lua_agreement("ALLIANCE", alliance_key)}
"""


def build_propose_peace(other_player_id: int) -> str:
    """Offer white peace in a deal, preserving all incoming replies."""
    return f"""
{_lua_diplo_preflight(other_player_id)}
if not pDiplo:IsAtWarWith(target) then {_bail("ERR:NOT_AT_WAR|Not at war with this player")} end
if not pDiplo:CanMakePeaceWith(target) then {_bail("ERR:CANNOT_MAKE_PEACE|10-turn war cooldown or other restriction")} end
{_lua_agreement("MAKE_PEACE")}
"""


def parse_diplomacy_response(lines: list[str]) -> list[CivInfo]:
    civs: dict[int, CivInfo] = {}
    for line in lines:
        if line.startswith("CIV|"):
            parts = line.split("|")
            if len(parts) < 13:
                continue
            pid = int(parts[1])
            civs[pid] = CivInfo(
                player_id=pid,
                civ_name=parts[2],
                leader_name=parts[3],
                has_met=parts[4] == "1",
                is_at_war=parts[5] == "1",
                diplomatic_state=parts[6],
                grievances=int(parts[7]),
                access_level=int(parts[8]),
                has_delegation=parts[9] == "1",
                has_embassy=parts[10] == "1",
                they_have_delegation=parts[11] == "1",
                they_have_embassy=parts[12] == "1",
                modifiers=[],
                available_actions=[],
            )
        elif line.startswith("MOD|"):
            parts = line.split("|")
            if len(parts) >= 4:
                pid = int(parts[1])
                if pid in civs:
                    civs[pid].modifiers.append(
                        DiplomacyModifier(
                            score=int(parts[2]),
                            text=parts[3],
                        )
                    )
                    civs[pid].relationship_score += int(parts[2])
        elif line.startswith("ALLIANCE|"):
            parts = line.split("|")
            if len(parts) >= 3:
                pid = int(parts[1])
                if pid in civs:
                    civs[pid].alliance_type = parts[2]
                    if len(parts) >= 4:
                        try:
                            civs[pid].alliance_level = int(parts[3])
                        except ValueError:
                            pass
        elif line.startswith("MILITARY|"):
            parts = line.split("|")
            if len(parts) >= 4:
                pid = int(parts[1])
                if pid in civs:
                    try:
                        civs[pid].military_strength = int(parts[2])
                        civs[pid]._our_military = int(parts[3])  # type: ignore[attr-defined]
                    except ValueError:
                        pass
        elif line.startswith("ECITY|"):
            parts = line.split("|")
            if len(parts) >= 9:
                pid = int(parts[1])
                if pid in civs:
                    xy = parts[3].split(",")
                    try:
                        vc = VisibleCity(
                            name=parts[2],
                            x=int(xy[0]),
                            y=int(xy[1]),
                            population=int(parts[4]),
                            loyalty=float(parts[5]),
                            loyalty_per_turn=float(parts[6]),
                            has_walls=int(parts[7]) > 0,
                            defense_strength=int(parts[8]),
                        )
                        civs[pid].visible_cities.append(vc)
                    except (ValueError, IndexError):
                        pass
        elif line.startswith("CIVCITIES|"):
            parts = line.split("|")
            if len(parts) >= 3:
                pid = int(parts[1])
                if pid in civs:
                    civs[pid].num_cities = int(parts[2])
        elif line.startswith("ACTIONS|"):
            parts = line.split("|")
            if len(parts) >= 3:
                pid = int(parts[1])
                if pid in civs:
                    civs[pid].available_actions = parts[2].split(",")
        elif line.startswith("AGENDA|"):
            parts = line.split("|")
            if len(parts) >= 5:
                pid = int(parts[1])
                if pid in civs:
                    civs[pid].agendas.append(
                        AgendaInfo(
                            category=parts[2],
                            name=parts[3],
                            description=parts[4],
                        )
                    )
        elif line.startswith("PACT|"):
            parts = line.split("|")
            if len(parts) == 3:
                # PACT|pid|DEFENSIVE — pact between us and pid
                pid = int(parts[1])
                if pid in civs:
                    # Mark that this civ has a defensive pact (with us)
                    pass  # We don't track pacts with us specially
            elif len(parts) == 4:
                # PACT|pid1|pid2|DEFENSIVE — third-party pact
                pid1, pid2 = int(parts[1]), int(parts[2])
                if pid1 in civs:
                    civs[pid1].defensive_pacts.append(pid2)
                if pid2 in civs:
                    civs[pid2].defensive_pacts.append(pid1)
    return list(civs.values())


def parse_diplomacy_sessions(lines: list[str]) -> list[DiplomacySession]:
    """Parse open diplomacy session output."""
    sessions = []
    for line in lines:
        if line == "NONE":
            break
        if line.startswith("SESSION|"):
            parts = line.split("|")
            if len(parts) >= 5:
                sessions.append(
                    DiplomacySession(
                        session_id=int(parts[1]),
                        other_player_id=int(parts[2]),
                        other_civ_name=parts[3],
                        other_leader_name=parts[4],
                        choices=[],
                        dialogue_text=parts[5] if len(parts) > 5 else "",
                        reason_text=parts[6] if len(parts) > 6 else "",
                        buttons=parts[7] if len(parts) > 7 else "",
                        is_at_war=parts[8] == "1" if len(parts) > 8 else False,
                        phase=parts[9] if len(parts) > 9 else "",
                        panels_hidden=len(parts) > 10 and parts[10] == "true",
                        view_states=(parts[11], parts[12]) if len(parts) > 12 else None,
                    )
                )
        elif line.startswith("DEAL_ITEM|") and sessions:
            # DEAL_ITEM|playerID|fromTag|typeName|itemName|amount|duration
            parts = line.split("|")
            if len(parts) >= 5:
                from_tag = parts[2]  # "THEM" or "US"
                item_name = parts[4]
                amount = int(parts[5]) if len(parts) > 5 else 0
                duration = int(parts[6]) if len(parts) > 6 else 0
                dur_str = f" ({duration} turns)" if duration > 0 else ""
                amt_str = f" x{amount}" if amount > 0 else ""
                entry = f"{'They offer' if from_tag == 'THEM' else 'You offer'}: {item_name}{amt_str}{dur_str}"
                s = sessions[-1]
                s.deal_summary = (
                    (s.deal_summary + "; " + entry) if s.deal_summary else entry
                )
    return sessions


def parse_pending_deals_response(
    lines: list[str], *, include_waiting: bool = False
) -> list[PendingDeal]:
    """Keep non-actionable requests out of end-turn blockers."""
    deals: dict[int, PendingDeal] = {}
    for line in lines:
        if line.startswith("DEAL|") or (
            include_waiting and line.startswith("WAITING|")
        ):
            parts = line.split("|")
            if len(parts) >= 4:
                pid = int(parts[1])
                deals[pid] = PendingDeal(
                    other_player_id=pid,
                    other_player_name=parts[2],
                    other_leader_name=parts[3],
                    awaiting_reply=parts[0] == "WAITING",
                )
        elif line.startswith("ITEM|"):
            parts = line.split("|")
            if len(parts) >= 7:
                pid = int(parts[1])
                if pid not in deals:
                    continue
                is_from_us = parts[2] == "US"
                item = DealItem(
                    from_player_id=-1 if is_from_us else pid,
                    from_player_name="Us"
                    if is_from_us
                    else deals[pid].other_player_name,
                    item_type=parts[3],
                    name=parts[4],
                    amount=int(parts[5]),
                    duration=int(parts[6]),
                    is_from_us=is_from_us,
                )
                if is_from_us:
                    deals[pid].items_from_us.append(item)
                else:
                    deals[pid].items_from_them.append(item)
    return list(deals.values())
