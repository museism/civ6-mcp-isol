"""Shared visibility checks for the HUD, popup VMs and camera."""

from civ_mcp.lua._helpers import _LUA_WONDER_VISIBLE

# The UI resolves Lua contexts directly under InGame on many versions.
# Also check the containers declared in the original and expansion InGame.xml.
# Never treat a decision dialog or a leader's 3D scene as a notification.
PROTECTED_POPUPS = {
    "DiplomacyActionView": "Diplomacy",
    "DiplomacyDealView": "Diplomacy",
    "LeaderScene": "Diplomacy",
    "DeclareWarPopup": "Diplomacy",
    "WorldCongressIntro": "Diplomacy",
    "WorldCongressPopup": "Diplomacy",
    "WorldCongressBetweenTurns": "Diplomacy",
    "WorldCrisisPopup": "AdditionalUserInterfaces",
    "InGamePopup": "FakePopups",
    "GenericPopup": "FakePopups",
    "PopupDialog": "FakePopups",
    "qd_dealpopup": "Screens",
    "ChooseArtifact": "FakePopups",
}
NOTICE_POPUPS = {
    "TechCivicCompletedPopup": "WorldPopups",
    "BoostUnlockedPopup": "WorldPopups",
    "NaturalDisasterPopup": "WorldPopups",
    "WonderBuiltPopup": "WorldPopups",
    "EraCompletePopup": "WorldPopups",
    "ProjectBuiltPopup": "WorldPopups",
    "RockBandPopup": "WorldPopups",
    "RockBandMoviePopup": "WorldPopups",
    "HistoricMoments": "Screens",
    "GreatWorkShowcase": "Screens",
}
POPUP_VISIBILITY = (
    _LUA_WONDER_VISIBLE
    + """
local function popupVisible(short, full)
    if not ContextPtr then return nil end
    local direct = ContextPtr:LookUpControl(short)
    if direct and direct:IsHidden() == false then return true end
    local nested = ContextPtr:LookUpControl(full)
    if nested and nested:IsHidden() == false then return true end
    if (direct or nested) and (not direct or direct:IsHidden() == true)
        and (not nested or nested:IsHidden() == true) then return false end
    return nil
end
"""
)


def popup_check(name: str) -> str:
    """Generate a lookup only for hardcoded, known game contexts."""
    parent = NOTICE_POPUPS.get(name) or PROTECTED_POPUPS[name]
    return f'popupVisible("/InGame/{name}", "/InGame/{parent}/{name}")'


PROTECTED_VISIBLE = " or ".join(popup_check(name) for name in PROTECTED_POPUPS)

POPUP_VISIBILITY += f"""
local function naturalDisasterVisible()
    return {popup_check("NaturalDisasterPopup")} == true
end
"""

# When the turn is in flight do not switch through every popup VM. A
# single HUD read can give the agent a specific panel to inspect.
TURN_POPUP_PROBE = (
    POPUP_VISIBILITY
    + "local function turnPopup()\n"
    + "if not ContextPtr then return nil end\n"
    + "".join(
        f'if {popup_check(name)} then return "PANEL|{name}" end\n'
        for name in PROTECTED_POPUPS
    )
    # Don't suggest dismissing a discovery when a decision is also visible.
    + 'if naturalWonderVisible() then return "NATURAL_WONDER" end\n'
    + "".join(
        f'if {popup_check(name)} then return "PANEL|{name}" end\n'
        for name in NOTICE_POPUPS
    )
    + "end\n"
)
