"""Exercise village visibility and messaging in Lua without touching a game."""

import pytest

from civ_mcp import lua as lq
from civ_mcp import narrate

lua51 = pytest.importorskip("lupa.lua51")


@pytest.fixture
def world():
    lua = lua51.LuaRuntime()
    lines = []
    lua.globals().print = lines.append
    lua.execute("""
        Game = {GetLocalPlayer = function() return 0 end}
        Locale = {Lookup = function(s) return s end}
        GameInfo = {
            Units = {[0]={UnitType="UNIT_SCOUT"}, [1]={UnitType="UNIT_WARRIOR"}},
            Terrains = {[0]={TerrainType="TERRAIN_PLAINS"}},
            Improvements = {
                [0]={ImprovementType="IMPROVEMENT_GOODY_HUT"},
                [1]={ImprovementType="IMPROVEMENT_BARBARIAN_CAMP"},
                [2]={ImprovementType="IMPROVEMENT_FARM"},
            }
        }
        local function zero() return 0 end
        local function none() return -1 end
        local function no() return false end
        local function unit(id, kind, name, x)
            return {
                GetName=function() return name end, GetID=function() return id end,
                GetX=function() return x end, GetY=function() return 7 end,
                GetType=function() return kind end, GetGreatPerson=function() end,
                GetMovesRemaining=zero, GetMaxMoves=function() return 3 end,
                GetMaxDamage=function() return 100 end, GetDamage=zero, GetBuildCharges=zero
            }
        end
        -- Both units have exhausted their moves. A warrior is closer.
        local units = {unit(4, 1, "勇士", 10), unit(5, 0, "侦察兵", 9)}
        Players = {[0] = {
            GetTechs=function() return {} end,
            GetUnits=function() return {Members=function() return ipairs(units) end} end
        }}
        local function idx(x, y) return y and y * 20 + x or x end
        local function visible(self, x, y) return idx(x, y) == 151 or idx(x, y) == 152 end
        local function revealed(self, x, y) return idx(x, y) ~= 153 end
        PlayersVisibility = {[0] = {IsRevealed=revealed, IsVisible=visible}}
        improvements = {[11]=0, [12]=1, [13]=0, [14]=0}
        Map = {}
        function Map.GetPlot(x, y)
            if y ~= 7 or not improvements[x] then return nil end
            return {
                GetIndex=function() return idx(x,y) end,
                GetX=function() return x end, GetY=function() return y end,
                GetImprovementType=function()
                    assert(x ~= 13, "unrevealed plot was inspected")
                    return improvements[x]
                end,
                GetTerrainType=zero, GetFeatureType=none, GetResourceType=none,
                GetDistrictType=none, GetOwner=none, GetYield=zero, GetRouteType=none,
                IsHills=no, IsCity=no, IsRiver=no, IsCoastalLand=no, IsFreshWater=no,
                IsImprovementPillaged=no,
            }
        end
        function Map.GetPlotDistance(x, y, tx, ty)
            assert(y == ty)
            return math.abs(tx - x)
        end
    """)

    def query(source):
        lines.clear()
        lua.execute(source)
        assert lines[-1] == lq.SENTINEL
        return lines[:-1]

    return lua, query


@pytest.mark.parametrize("zh, label", [(False, "Tribal Village"), (True, "部落村庄")])
def test_units_report_visible_village_once_and_prefer_scout(world, zh, label):
    lua, query = world
    units = lq.parse_units_response(query(lq.build_units_query()))
    assert [u.nearby_goody_huts for u in units] == [[(11, 7, 1)], [(11, 7, 2)]]
    report = narrate.narrate_units(units, zh=zh)
    assert report.count(label) == 1
    note = next(line for line in report.splitlines() if label in line)
    assert "(11,7)" in note and "侦察兵 #5 (9,7)" in note
    assert ("2 格" if zh else "2 hexes") in note
    # A collected village is no longer a target on the next query.
    lua.execute("improvements[11] = -1")
    current = lq.parse_units_response(query(lq.build_units_query()))
    assert not any(u.nearby_goody_huts for u in current)


def test_auto_exploration_notifies_on_first_sighting_only(world, monkeypatch):
    from civ_mcp.game_state import GameState

    monkeypatch.setenv("CIV_MCP_LANGUAGE", "zh-Hans")
    lua, query = world

    def snapshot(turn):
        units = lq.parse_units_response(query(lq.build_units_query()))
        return lq.TurnSnapshot(turn, {u.unit_id: u for u in units}, {}, "", "")

    lua.execute("improvements[11] = -1")
    before = snapshot(40)
    lua.execute("improvements[11] = 0")
    after = snapshot(41)
    alerts = GameState._diff_snapshots(before, after)
    assert sum("部落村庄 (11,7)" in e.message for e in alerts) == 1
    assert not GameState._diff_snapshots(after, snapshot(42))
    lua.execute("improvements[11] = -1")
    assert not GameState._diff_snapshots(after, snapshot(43))


@pytest.mark.parametrize("zh, label", [(False, "Tribal Village"), (True, "部落村庄")])
def test_map_and_discovery_distinguish_village_camp_fog_and_unknown(world, zh, label):
    _, query = world
    tiles = lq.parse_map_response(query(lq.build_map_area_query(11, 7, 3)))
    assert {t.x: t.improvement for t in tiles} == {
        11: "IMPROVEMENT_GOODY_HUT",
        12: "IMPROVEMENT_BARBARIAN_CAMP",
        14: None,
    }
    text = narrate.narrate_map(tiles, zh=zh)
    assert text.count(label) == 1
    assert "(11,7)" in next(line for line in text.splitlines() if label in line)
    result = lq.parse_post_move_visibility(
        query(lq.build_post_move_visibility_query(11, 7))
    )
    assert {x: (m["goody_hut"], m["camp"]) for x, _, m in result} == {
        11: (True, False),
        12: (False, True),
        14: (False, False),
    }
    village = [tile for tile in result if tile[2]["goody_hut"]]
    note = narrate.narrate_move_discoveries(village, 1, zh=zh)
    assert label in note and "(11,7)" in note
    assert "no notable" not in note


def test_legacy_queries_and_invalid_optional_coordinates_have_no_villages():
    row = "1|1|Scout|UNIT_SCOUT|9,7|3/3|100/100|10|0|0||0|0||0||"
    for suffix in ("", "|bad;1,2;5,5,0;5,5,5;-1,1,1"):
        assert lq.parse_units_response([row + suffix])[0].nearby_goody_huts == []
    legacy = "TILE|9,7|TERRAIN_PLAINS|none|none|0|0|none|none"
    assert not lq.parse_post_move_visibility([legacy])[0][2]["goody_hut"]


def test_multiple_villages_respect_native_distance_and_keep_other_improvements(world):
    lua, query = world
    lua.execute("""
        improvements[12] = 0
        improvements[14] = 2
        function Map.GetPlotDistance(x, y, tx, ty)
            if x == 9 and tx == 12 then return 5 end
            return math.abs(tx - x)
        end
    """)
    warrior, scout = lq.parse_units_response(query(lq.build_units_query()))
    assert warrior.nearby_goody_huts == [(11, 7, 1), (12, 7, 2)]
    assert scout.nearby_goody_huts == [(11, 7, 2)]
    report = narrate.narrate_units([warrior, scout], zh=True)
    assert report.count("部落村庄") == 2
    assert "勇士 #4" in next(line for line in report.splitlines() if "(12,7)" in line)
    tiles = lq.parse_map_response(query(lq.build_map_area_query(11, 7, 3)))
    assert next(t for t in tiles if t.x == 14).improvement == "IMPROVEMENT_FARM"
