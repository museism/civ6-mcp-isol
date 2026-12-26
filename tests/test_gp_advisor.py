"""The individual's activation rule can differ from the class point district."""

import pytest
from lupa import lua51

from civ_mcp import lua as lq
from civ_mcp.narrate import narrate_gp_advisor


@pytest.fixture
def engineer():
    vm = lua51.LuaRuntime()
    results = []
    vm.globals().print = results.append
    vm.execute("""
        local function val(a)return function()return a end end
        Game={GetLocalPlayer=val(0)}
        Locale={Lookup=function(s)return s end}
        person={GreatPersonClassType="GREAT_PERSON_CLASS_ENGINEER",
            ActionRequiresCompletedDistrictType="DISTRICT_CITY_CENTER"}
        GameInfo={Units={[1]={UnitType="UNIT_GREAT_ENGINEER"}},
            GreatPersonIndividuals={[2]=person},
            Yields={YIELD_PRODUCTION={Index=1}},
            UnitCommands={UNITCOMMAND_ACTIVATE_GREAT_PERSON={Hash=77}}}
        local gp={GetIndividual=val(2),GetActionCharges=val(1),IsGreatPerson=val(true),
            GetActivationHighlightPlots=function()return {99,100} end}
        actor={GetID=val(5898269),GetName=val("米马尔·希南"),
            GetType=val(1),GetX=val(77),GetY=val(41),GetGreatPerson=val(gp)}
        local city={GetID=val(65536),GetX=val(77),GetY=val(41),GetName=val("巴比伦"),GetYield=val(42)}
        Players={[0]={
            GetUnits=function()return {Members=function()return ipairs({actor})end}end,
            GetCities=function()return {Members=function()return ipairs({city})end}end}}
        PlayersVisibility={[0]={IsRevealed=function(_,id)return id==99 end}}
        Map={GetPlotDistance=val(0),GetPlotByIndex=function(i)
            assert(i==99)
            return {GetX=val(78),GetY=val(42)} end}
        enabled=true
        requests=0
        UnitManager={
            GetUnit=function()return nil end,
            CanStartCommand=function(u,h) assert(u==actor and h==77);return enabled,{{"需在市中心"}} end,
            RequestCommand=function()requests=requests+1 end}
    """)

    def check(unit_id):
        results.clear()
        vm.execute(lq.build_gp_advisor_query(unit_id))
        assert results.pop() == lq.SENTINEL
        return lq.parse_gp_advisor_response(results)

    yield vm, check
    assert vm.globals().requests == 0


@pytest.mark.parametrize("unit_id", [29, 5898269])
def test_mimar_sinan_uses_the_city_center(engineer, unit_id):
    _, check = engineer
    result = check(unit_id)
    assert result.unit_id == 5898269 and result.gp_name == "米马尔·希南"
    assert result.charges == 1 and result.target_district == "DISTRICT_CITY_CENTER"
    assert result.can_activate_here and result.cities[0].can_activate
    assert result.highlights == [(78, 42)]
    text = narrate_gp_advisor(result)
    assert "CAN ACTIVATE HERE" in text and "巴比伦" in text
    assert "Industrial Zone" not in text


def test_highlight_is_not_permission_to_activate(engineer):
    vm, check = engineer
    vm.execute(
        "enabled=false; person.ActionRequiresIncompleteWonder=true; person.ActionRequiresCompletedDistrictType=nil"
    )
    result = check(29)
    assert result.target_district == "INCOMPLETE_WONDER" and not result.cities
    assert not result.can_activate_here and result.highlights
    text = narrate_gp_advisor(result)
    assert "需在市中心" in text and "CAN ACTIVATE HERE" not in text


def test_reused_slot_does_not_reassign_a_full_id(engineer):
    vm, check = engineer
    vm.execute(
        "UnitManager.GetUnit=function()return {GetID=function()return 65565 end} end"
    )
    with pytest.raises(ValueError, match="STALE_UNIT"):
        check(5898269)
    with pytest.raises(ValueError, match="UNIT_NOT_FOUND"):
        check(30)


def test_missing_individual_does_not_invent_an_industrial_zone(engineer):
    vm, check = engineer
    vm.execute("GameInfo.GreatPersonIndividuals={};GameInfo.UnitCommands={}")
    result = check(29)
    assert result.gp_class == "GREAT_PERSON_CLASS_ENGINEER"
    assert result.can_activate_here is None and not result.cities


def test_sanitized_text_keeps_utf8_bytes_and_removes_wire_delimiters(engineer):
    vm, check = engineer
    vm.execute(r"""actor.GetName=function()return "米马尔·希南|大工程师\n已招募" end""")
    assert check(29).gp_name == "米马尔·希南 大工程师 已招募"


def test_lua_text_filters_never_treat_high_utf8_bytes_as_control_characters():
    # Lua 5.1's %c depends on the Windows locale. Unit names can contain
    # UTF-8 continuation bytes which appear to be control characters.
    from pathlib import Path

    root = Path(lq.__file__).parent.parent
    unsafe = [
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if any(
            "gsub" in line and "%c" in line
            for line in path.read_text(encoding="utf8").splitlines()
        )
    ]
    assert unsafe == []
