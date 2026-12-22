"""Exercise the generated fog queries against a north-up, odd-row hex map."""

import pytest

from civ_mcp import lua as lq
from civ_mcp import narrate as nr
from civ_mcp.lua.map import build_strategic_map_query, parse_strategic_map_response
from civ_mcp.lua.units import build_fog_neighbor_query, parse_fog_neighbor_response

lua51 = pytest.importorskip("lupa.lua51")


MAP_STUB = """
Game = {GetLocalPlayer = function() return 0 end}
Locale = {Lookup = function(name) return name end}
local city = {
    GetX = function() return cx end,
    GetY = function() return cy end,
    GetName = function() return "长安" end,
}
Players = {[0] = {
    GetTechs = function() return {} end,
    GetCities = function() return {Members = function() return ipairs({city}) end} end,
}}
local function visible(self, x, y)
    local index = y and (y * width + x) or x
    return not hidden[index]
end
PlayersVisibility = {[0] = {IsRevealed = visible, IsVisible = visible}}
Map = {GetGridSize = function() return width, height end}
function Map.GetPlot(x, y)
    if y < 0 or y >= height or x < 0 or x >= width then return nil end
    return {
        GetX = function() return x end,
        GetY = function() return y end,
        GetIndex = function() return y * width + x end,
        GetOwner = function() return 0 end,
    }
end
-- DirectionTypes order: NE, E, SE, SW, W, NW. Only longitude wraps.
function Map.GetAdjacentPlot(x, y, direction)
    local odd = y % 2
    local dx = {odd, 1, odd, odd - 1, -1, odd - 1}
    local dy = {1, 0, -1, -1, 0, 1}
    return Map.GetPlot((x + dx[direction+1]) % width, y + dy[direction+1])
end
"""


def run_query(query, city, hidden):
    lua = lua51.LuaRuntime()
    env = lua.globals()
    env.width = env.height = 40
    env.cx, env.cy = city
    env.hidden = lua.table_from({y * env.width + x: True for x, y in hidden})
    lines = []
    env.print = lines.append
    lua.execute(MAP_STUB)
    lua.execute(query)
    return lines


def test_even_row_distances_and_exploration_labels():
    # E has two hidden tiles. NW reaches the final tile of the 15-step scan.
    hidden = [(20, 21), (22, 20), (25, 20), (21, 17), (18, 16), (15, 20), (12, 35)]
    lines = run_query(build_strategic_map_query(), (20, 20), hidden)
    data = parse_strategic_map_response(lines)
    assert data.fog_boundaries[0].fog_distances == [1, 2, 3, 4, 5, 15]
    text = nr.narrate_strategic_map(data)
    assert "NE:1 E:2 SE:3 SW:4 W:5 NW:15" in text
    assert "EXPLORE NE/E/SE/SW/W!" in text
    assert " N:" not in text and " S:" not in text


@pytest.mark.parametrize(
    "city,hidden,expected",
    [
        # Odd start row. The tile 16 steps due east is out of range.
        (
            (20, 21),
            [(22, 24), (36, 21), (21, 20), (19, 18), (18, 21), (20, 22)],
            [3, -1, 1, 3, 2, 1],
        ),
        # No unexplored terrain at the poles. East and west cross the seam.
        ((39, 39), [(1, 39)], [-1, 2, -1, -1, -1, -1]),
        ((0, 0), [(38, 0)], [-1, -1, -1, -1, 2, -1]),
    ],
)
def test_alternating_rows_and_map_edges(city, hidden, expected):
    lines = run_query(build_strategic_map_query(), city, hidden)
    data = parse_strategic_map_response(lines)
    assert data.fog_boundaries[0].fog_distances == expected


def test_neighbor_query_points_at_same_hidden_tile_from_all_six_sides():
    expected = {
        (19, 19): ["NE"],
        (19, 20): ["E"],
        (19, 21): ["SE"],
        (20, 21): ["SW"],
        (21, 20): ["W"],
        (20, 19): ["NW"],
    }
    query = build_fog_neighbor_query(list(expected))
    lines = run_query(query, (20, 20), [(20, 20)])
    assert parse_fog_neighbor_response(lines) == expected


def test_chinese_exploration_directions_and_resource_positions():
    # From an even row, (20,21) is NE and (19,19) is SW.
    lines = run_query(build_strategic_map_query(), (20, 20), [(20, 21), (19, 19)])
    lines.append("UNCLAIMED|RESOURCE_IRON|18,22|RESOURCECLASS_STRATEGIC")
    text = nr.narrate_strategic_map(parse_strategic_map_response(lines), zh=True)
    assert "东北 1 格 东已探索 东南已探索 西南 1 格 西已探索 西北已探索" in text
    assert "建议探索东北、西南方向" in text
    assert "IRON* (18,22)" in text


@pytest.mark.parametrize("zh", [True, False])
def test_map_rows_display_north_first_without_flipping_game_coordinates(zh):
    coords = [(9, 22), (10, 24), (9, 24), (9, 26)]
    tiles = [
        lq.TileInfo(x, y, "TERRAIN_PLAINS", None, None, False, False, False, None, -1)
        for x, y in coords
    ]
    header, *rows = nr.narrate_map(tiles, zh=zh).splitlines()
    assert ("Y 增大向北" if zh else "+Y north") in header
    assert [row.strip().split(":")[0] for row in rows] == [
        "(9,26)",
        "(9,24)",
        "(10,24)",
        "(9,22)",
    ]
    assert [(tile.x, tile.y) for tile in tiles] == coords
