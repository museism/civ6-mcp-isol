"""Internal helpers — reduce boilerplate in Lua query/action builders."""

from __future__ import annotations

import re

SENTINEL = "---END---"

# Roads and rails can leave fractional moves. Keep the protocol for
# identifiers, turn numbers, HP and attack counts integer-only.
MOVE_POINTS = r"[0-9]{1,10}(?:\.[0-9]{1,16})?"

# The HUD and the natural wonder use different Lua contexts. Some rulesets
# resolve the context by its short name, others via the WorldPopups parent.
_LUA_WONDER_VISIBLE = """
local function naturalWonderVisible()
    if not ContextPtr then return false end
    for _, path in ipairs({"/InGame/WorldPopups/NaturalWonderPopup", "/InGame/NaturalWonderPopup"}) do
        local popup = ContextPtr:LookUpControl(path)
        if popup and popup:IsHidden() == false then return true end
    end
    return false
end
"""

# Civ VI MapEnums.lua defines these indices for Map.GetAdjacentPlot.
HEX_DIRECTIONS = ("NE", "E", "SE", "SW", "W", "NW")

# ---------------------------------------------------------------------------
# Embedding Python strings in generated Lua
#
# Rule: a string that did not originate in this codebase (tool arguments,
# save names, anything an agent typed) never goes into Lua raw. Either
#   * serialise it with lua_str()  — free text such as save names, and any
#     message echoed back through _bail(); or
#   * check it with lua_ident()    — game type names (UNIT_WARRIOR, ...) that
#     are interpolated inside larger literals or used as table keys; or
#   * coerce it with lua_int()     — numbers that arrive inside parsed
#     JSON/dicts rather than through a typed tool parameter.
# ---------------------------------------------------------------------------

_LUA_SHORT_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}
_LUA_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def lua_str(value: str) -> str:
    """Serialise ``value`` as a double-quoted Lua string literal.

    The result is a complete literal (quotes included) that evaluates to
    exactly ``value``. Whatever ``value`` contains, it cannot close the
    string, start a new statement or end the FireTuner frame:

    * backslash and double quote are backslash-escaped
    * newline / carriage return / tab use the standard short escapes
    * other control characters (including NUL, which terminates a tuner
      frame) use decimal escapes, always zero-padded to three digits so a
      digit that follows cannot be absorbed into the escape
    * everything else, non-ASCII included, passes through unchanged — the
      wire encoding is UTF-8 and Lua strings are byte strings

    ``]]`` needs no treatment: the literal is quoted, never long-bracketed.
    """
    if not isinstance(value, str):
        raise ValueError(f"expected a string, got {type(value).__name__}")
    out = ['"']
    for ch in value:
        esc = _LUA_SHORT_ESCAPES.get(ch)
        if esc is not None:
            out.append(esc)
        elif ch < " " or ch == "\x7f":
            out.append(f"\\{ord(ch):03d}")
        elif 0xD800 <= ord(ch) <= 0xDFFF:
            raise ValueError("string contains a lone surrogate and cannot be sent")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def lua_ident(value: str, what: str = "name") -> str:
    """Return ``value`` unchanged if it is a plain identifier, else raise.

    For game type names (``UNIT_WARRIOR``, ``POLICY_AGOGE``, ``YIELD_GOLD``):
    letters, digits and underscores only, not starting with a digit. Such a
    value is safe anywhere in generated Lua — inside a quoted literal, as a
    table key or as a bare field name. Raises ``ValueError`` (which tools
    surface to the agent as ``Error: ...``) for anything else.
    """
    if not isinstance(value, str) or not _LUA_IDENT_RE.match(value):
        raise ValueError(
            f"Invalid {what} {value!r}: expected a game type name such as "
            "UNIT_WARRIOR (letters, digits and underscores only)"
        )
    return value


def lua_int(value: object, what: str = "value") -> int:
    """Coerce ``value`` to an int for interpolation, or raise ``ValueError``.

    For numbers that arrive inside parsed JSON or dicts, where no typed tool
    parameter has already enforced the type.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"Invalid {what} {value!r}: expected an integer")
    try:
        as_int = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"Invalid {what} {value!r}: expected an integer") from None
    if isinstance(value, float) and as_int != value:
        raise ValueError(f"Invalid {what} {value!r}: expected an integer")
    return as_int


# Item type → GameInfo table name (shared by produce + purchase builders)
_ITEM_TABLE_MAP: dict[str, str] = {
    "UNIT": "Units",
    "BUILDING": "Buildings",
    "DISTRICT": "Districts",
    "PROJECT": "Projects",
}

# Item type → CityOperationTypes param key (shared by produce + purchase builders)
_ITEM_PARAM_MAP: dict[str, str] = {
    "UNIT": "PARAM_UNIT_TYPE",
    "BUILDING": "PARAM_BUILDING_TYPE",
    "DISTRICT": "PARAM_DISTRICT_TYPE",
    "PROJECT": "PARAM_PROJECT_TYPE",
}


def build_localized_type_query(item_type: str, name: str) -> str:
    """Resolve an exact display name using the current ruleset and language."""
    if item_type == "TECH":
        table, field = "Technologies", "TechnologyType"
    elif item_type == "CIVIC":
        table, field = "Civics", "CivicType"
    elif item_type in _ITEM_TABLE_MAP:
        table, field = _ITEM_TABLE_MAP[item_type], item_type.title() + "Type"
    else:
        return _bail(f"ERR:INVALID_TYPE|{item_type}")
    # Only print after scanning the whole table. A partial response must never
    # turn two identically named items (e.g. from mods) into a unique match.
    return f"""
local wanted = {lua_str(name)}
local matches = {{}}
for row in GameInfo.{table}() do
    if row.Name and Locale.Lookup(row.Name) == wanted then
        table.insert(matches, row.{field})
    end
end
print("LOCALIZED_TYPES|" .. table.concat(matches, "|"))
print("{SENTINEL}")
"""


def _bail(msg: str) -> str:
    """Python-side helper that expands to the Lua bail pattern.

    Usage in f-strings: ``if cond then {_bail("ERR:REASON")} end``
    Generates: ``print("ERR:REASON"); print("---END---"); return``

    ``msg`` is a Python string and is serialised with :func:`lua_str`, so it
    may safely echo text supplied by a caller.
    """
    return f'print({lua_str(msg)}); print("{SENTINEL}"); return'


def _bail_lua(lua_expr: str) -> str:
    """Like _bail but the argument is a raw Lua expression (for string concatenation).

    Usage in f-strings: ``if cond then {_bail_lua('"ERR:REASON|" .. luaVar')} end``
    Generates: ``print("ERR:REASON|" .. luaVar); print("---END---"); return``

    The expression is emitted verbatim. Any Python value interpolated into
    it must already be safe — validated with :func:`lua_ident` or serialised
    with :func:`lua_str`.
    """
    return f'print({lua_expr}); print("{SENTINEL}"); return'


# ---------------------------------------------------------------------------
# Ruleset compatibility
#
# Rise and Fall and Gathering Storm each add Lua APIs, GameInfo tables and
# enum members that are simply nil under an earlier ruleset (base-game
# "Standard Rules", or Rise and Fall without Gathering Storm). Calling one
# raises "function expected instead of nil" and aborts the whole chunk, so
# builders must feature-detect instead of assuming Gathering Storm.
#
# The game's own UI uses the same idiom (Base/Assets/UI/PortraitSupport.lua:
# ``if Game.GetEras ~= nil then``).
# ---------------------------------------------------------------------------

# Lua prelude, safe to prepend to any chunk (single line, no comments).
#   civmcpHas(obj, name)                -> true when obj[name] is not nil
#   civmcpCall(default, obj, name, ...) -> obj:name(...), or default when the
#                                          method is missing or returns nil
# Errors raised by a method that does exist still propagate, as before.
_LUA_COMPAT = (
    "local function civmcpHas(obj, name) "
    "if obj == nil then return false end "
    "local ok, v = pcall(function() return obj[name] end) "
    "return ok and v ~= nil end "
    "local function civmcpCall(default, obj, name, ...) "
    "if not civmcpHas(obj, name) then return default end "
    "local v = obj[name](obj, ...) "
    "if v == nil then return default end "
    "return v end"
)

UNSUPPORTED_PREFIX = "ERR:UNSUPPORTED|"

# Whole systems that do not exist in every ruleset, keyed by short name:
# (Lua expression that is truthy when the system exists, message for the agent).
# Each probe tests the symbols the gated builders go on to use, in the InGame
# context those builders run in.
_RULESET_FEATURES: dict[str, tuple[str, str]] = {
    "governors": (
        'civmcpHas(Players[Game.GetLocalPlayer()], "GetGovernors") '
        'and civmcpHas(GameInfo, "Governors")',
        "Governors are not available in this ruleset "
        "(requires Rise and Fall or Gathering Storm)",
    ),
    "dedications": (
        'civmcpHas(Game, "GetEras") and civmcpHas(GameInfo, "CommemorationTypes")',
        "Era score, ages and dedications are not available in this ruleset "
        "(requires Rise and Fall or Gathering Storm)",
    ),
    "world_congress": (
        'civmcpHas(Game, "GetWorldCongress")',
        "The World Congress is not available in this ruleset "
        "(requires Gathering Storm)",
    ),
    "alliance_types": (
        'civmcpHas(GameInfo, "Alliances")',
        "Alliance types are not available in this ruleset "
        "(requires Rise and Fall or Gathering Storm)",
    ),
    "favor_trading": (
        'civmcpHas(DealItemTypes, "FAVOR")',
        "Diplomatic Favor is not available in this ruleset (requires Gathering Storm)",
    ),
}


def _require_feature(feature: str) -> str:
    """Lua guard: bail with ``ERR:UNSUPPORTED|<reason>`` when a system is absent.

    Put it first in a builder's Lua body, before anything that can fail or
    change game state. It includes ``_LUA_COMPAT``, so ``civmcpHas`` and
    ``civmcpCall`` are available to the rest of the chunk.
    """
    probe, reason = _RULESET_FEATURES[feature]
    return (
        f"{_LUA_COMPAT} if not ({probe}) then {_bail(UNSUPPORTED_PREFIX + reason)} end"
    )


def raise_if_unsupported(lines: list[str]) -> None:
    """Raise ValueError when a read query bailed via ``_require_feature``.

    Action results already surface the line through ``_action_result``; read
    parsers call this so the tool returns the reason instead of an empty
    status. Other ``ERR:`` lines are left for the parser to handle.
    """
    for line in lines:
        if line.startswith(UNSUPPORTED_PREFIX):
            raise ValueError(line[len(UNSUPPORTED_PREFIX) :])


def _lookup_id(value: int, name: str, variable: str, lookup: str) -> str:
    """Resolve a slot and verify the full generation ID in the action frame.

    Some internal tools still pass a bare slot. Keep supporting those, but
    never silently downgrade a composite ID supplied by the player.
    """
    expected = lua_int(value, f"{name.lower()} ID")
    if not 0 <= expected <= 0xFFFFFFFF:
        raise ValueError(f"Invalid {name.lower()} ID: {expected}")
    check = ""
    if expected >= 65536:
        query = "get_units" if name == "UNIT" else "get_cities"
        stale = _bail(
            f"ERR:STALE_{name}|ID {expected} no longer matches. Refresh {query}."
        )
        check = f" if {variable}:GetID() ~= {expected} then {stale} end"
    resolved = lookup.format(index=expected % 65536)
    primary = f"local {variable} = {resolved} "
    if expected >= 65536:
        primary = (
            f"local {variable} = nil; pcall(function() {variable} = {resolved} end); "
        )
    # Managers traditionally take the low slot. Some core rosters only
    # resolve full IDs. Permit a read-only resolution fallback when the slot
    # is absent, never when an object with a different generation was found.
    fallback = ""
    if expected >= 65536:
        roster = "GetCities" if name == "CITY" else "GetUnits"
        fallback = f"""
if {variable}==nil then
    pcall(function()
        local roster=Players[me]:{roster}()
        if roster.FindID then
            local ok,exact=pcall(function() return roster:FindID({expected}) end)
            if ok and exact and exact:GetID()=={expected} then {variable}=exact; return end
        end
        if roster.Members then
            for _,candidate in roster:Members() do
                if candidate:GetID()=={expected} then {variable}=candidate; return end
            end
        end
    end)
end
"""
    return (
        "local me = Game.GetLocalPlayer() "
        + primary
        + fallback
        + f"if {variable} == nil then {_bail('ERR:' + name + '_NOT_FOUND')} end"
        + check
    )


def _lua_get_unit(unit_index: int) -> str:
    """Lua snippet: look up a unit in InGame context or bail."""
    return _lookup_id(unit_index, "UNIT", "unit", "UnitManager.GetUnit(me, {index})")


def _lua_get_unit_gamecore(unit_index: int) -> str:
    """Lua snippet: look up a unit in GameCore context or bail."""
    return _lookup_id(
        unit_index, "UNIT", "unit", "Players[me]:GetUnits():FindID({index})"
    )


def _lua_get_city(city_id: int) -> str:
    """Lua snippet: look up a city in InGame context or bail."""
    return _lookup_id(city_id, "CITY", "pCity", "CityManager.GetCity(me, {index})")


def _lua_get_city_gamecore(city_id: int) -> str:
    return _lookup_id(
        city_id, "CITY", "pCity", "Players[me]:GetCities():FindID({index})"
    )


# ---------------------------------------------------------------------------
# Parser helpers — reduce noise in pipe-delimited response parsers
# ---------------------------------------------------------------------------


def _int(s: str) -> int:
    """Parse a string that may be a float representation to int.

    Lua prints integers as floats (e.g. ``3.0``).  This avoids the
    ``int(float(x))`` pattern repeated across every parser.
    """
    return int(float(s))


# ---------------------------------------------------------------------------
# Shared Lua snippet constants — compose into builders via string concat.
# These are plain strings (NOT f-strings), so Lua braces are unescaped.
# Interpolate into f-string builders with {_LUA_RES_VISIBLE} etc.
# ---------------------------------------------------------------------------

# Resource visibility check — expects ``pTech`` in scope.
_LUA_RES_VISIBLE = """\
local function resVisible(resEntry)
    if not resEntry.PrereqTech then return true end
    local t = GameInfo.Technologies[resEntry.PrereqTech]
    return t and pTech:HasTech(t.Index)
end"""

# Victory-enabled check — prints VENABLED| lines for each enabled victory type.
# Yield label table + formatters for trade route yield display.
# fmtY: format array of {YieldIndex, Amount} objects (from GetOutgoingRoutes).
# fmtFlat/sumFlat: format/sum flat 6-element arrays (from Calculate* APIs).
# Both share the yN label table.
_LUA_YIELD_LABELS = 'local yN = {"F","P","G","S","C","A"}'

_LUA_FMT_Y = """\
local function fmtY(tbl)
    if not tbl then return "" end
    local s = ""
    for _, e in ipairs(tbl) do
        if e.Amount and e.Amount > 0 then
            local idx = e.YieldIndex + 1
            if idx >= 1 and idx <= 6 then
                local amt = e.Amount
                if amt == math.floor(amt) then amt = math.floor(amt) end
                s = s .. yN[idx] .. amt
            end
        end
    end
    return s
end"""

_LUA_FMT_FLAT = """\
local function sumFlat(...)
    local s = {0,0,0,0,0,0}
    for _, t in ipairs({...}) do
        if t then for j = 1, 6 do s[j] = s[j] + (t[j] or 0) end end
    end
    return s
end
local function fmtFlat(arr)
    if not arr then return "" end
    local s = ""
    for j = 1, 6 do
        local v = arr[j]
        if v and v > 0 then
            if v == math.floor(v) then v = math.floor(v) end
            s = s .. yN[j] .. v
        end
    end
    return s
end"""

# XP threshold calculation for unit promotions.
# Expects ``exp`` (unit:GetExperience()), ``promClass`` (PromotionClass string) in scope.
# Produces: xpPromoCount, xp, xpNeeded.
# Uses GetExperienceForNextLevel() directly — the game engine already
# accounts for current level when returning the threshold.
_LUA_XP_THRESHOLD = """\
local xpPromoCount = 0
if promClass ~= "" then
    for p in GameInfo.UnitPromotions() do
        if p.PromotionClass == promClass and exp:HasPromotion(p.Index) then
            xpPromoCount = xpPromoCount + 1
        end
    end
end
local xp = exp:GetExperiencePoints()
local xpNeeded = exp:GetExperienceForNextLevel()"""

# EndGameMenu uses both values returned by GetWinningTeam. Team 0 and
# victory index 0 are valid. This fragment also works in GameCore (no UI).
# A victory can arrive while a client is reading targets or taking a
# snapshot. One More Turn can leave IsTurnActive true after that point.
GAME_FINISHED = """
local function gameFinished(me)
    local ok,winner=pcall(function() return Game.GetWinningTeam() end)
    if ok and type(winner)=="number" and winner>=0 then return true end
    local known,alive=pcall(function() return Players[me]:IsAlive() end)
    return known and alive==false
end
"""

_LUA_WINNER = """
local me = Game.GetLocalPlayer()
local winTeam, victoryType = -1, "Unknown"
local winnerId, winnerName, winnerLeader = -1, "Unknown", "Unknown"
local meAlive, isDefeat = true, nil
local okWinner, team, victory = pcall(function() return Game.GetWinningTeam() end)
if okWinner and type(team) == "number" and team >= 0 then
    winTeam = team
    pcall(function()
        local row = GameInfo.Victories[victory]
        if row and row.VictoryType then victoryType = row.VictoryType end
    end)
    pcall(function()
        local localTeam=Players[me]:GetTeam()
        if type(localTeam)=="number" and localTeam>=0 then
            isDefeat=localTeam~=winTeam
        end
        local alive=Players[me]:IsAlive()
        if type(alive)=="boolean" then meAlive=alive end
    end)
    for i = 0, 62 do
        local p = Players[i]
        local ok,member=pcall(function()
            return p and p:IsMajor() and p:IsAlive() and p:GetTeam()==winTeam
        end)
        if ok and member then
            if winnerId < 0 or i == me then winnerId = i end
            if i == me then break end
        end
    end
    pcall(function()
        local cfg = PlayerConfigurations[winnerId]
        winnerName = Locale.Lookup(cfg:GetCivilizationShortDescription()):gsub("|", "/")
        winnerLeader = Locale.Lookup(cfg:GetLeaderName()):gsub("|", "/")
    end)
end
local function emitWinner()
    if isDefeat==nil then print("RESULT_UNCONFIRMED");return end
    print("GAME_OVER|" .. (isDefeat and "DEFEAT" or "VICTORY") .. "|" .. winnerName ..
          "|" .. victoryType .. "|" .. (meAlive and "alive" or "dead") ..
          "|" .. winnerLeader .. "|" .. winnerId)
end
"""

_LUA_VICTORY_ENABLED = """\
local _vtypes = {"VICTORY_TECHNOLOGY","VICTORY_CULTURE","VICTORY_RELIGIOUS","VICTORY_DIPLOMATIC","VICTORY_CONQUEST"}
for _, vt in ipairs(_vtypes) do
    local row = GameInfo.Victories[vt]
    if row then
        local ok, en = pcall(function() return Game.IsVictoryEnabled(row.Index) end)
        if ok and en then print("VENABLED|" .. vt) end
    end
end"""
