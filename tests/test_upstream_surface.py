"""Public compatibility with lmwilki/civ6-mcp at b7b07ea.

The fixture stores parameter names, types and defaults, in order. Adding a
required parameter or changing the meaning of an existing call breaks
clients that cached the tools when their conversation began.
"""

import asyncio
import inspect
from typing import get_args, get_type_hints

from civ_mcp import server

UPSTREAM = {
    "get_game_overview": "",
    "get_units": "",
    "get_spies": "",
    "spy_action": "unit_id:int action:str target_x:int target_y:int",
    "get_cities": "",
    "get_city_production": "city_id:int",
    "get_map_area": "center_x:int center_y:int radius:int=2",
    "get_settle_advisor": "unit_id:int",
    "get_pathing_estimate": "unit_id:int target_x:int target_y:int",
    "get_global_settle_advisor": "",
    "get_builder_tasks": "",
    "get_empire_resources": "",
    "get_strategic_map": "",
    "get_diplomacy": "",
    "get_tech_civics": "",
    "get_pending_trades": "",
    "get_policies": "",
    "get_notifications": "",
    "get_pending_diplomacy": "",
    "get_governors": "",
    "appoint_governor": "governor_type:str",
    "assign_governor": "governor_type:str city_id:int",
    "promote_governor": "governor_type:str promotion_type:str",
    "get_unit_promotions": "unit_id:int",
    "promote_unit": "unit_id:int promotion_type:str",
    "get_city_states": "",
    "send_envoy": "player_id:int",
    "get_pantheon_beliefs": "",
    "choose_pantheon": "belief_type:str",
    "get_religion_beliefs": "",
    "found_religion": "religion_type:str follower_belief:str founder_belief:str",
    "upgrade_unit": "unit_id:int",
    "get_dedications": "",
    "choose_dedication": "dedication_index:int",
    "get_trade_options": "other_player_id:int",
    "respond_to_trade": "other_player_id:int accept:bool",
    "propose_trade": "other_player_id:int offer_gold:int=0 offer_gold_per_turn:int=0 offer_resources:str='' offer_favor:int=0 offer_open_borders:bool=False request_gold:int=0 request_gold_per_turn:int=0 request_resources:str='' request_favor:int=0 request_open_borders:bool=False joint_war_target:int=0 mode:str='send'",
    "propose_peace": "other_player_id:int",
    "set_policies": "assignments:str",
    "respond_to_diplomacy": "other_player_id:int response:str",
    "send_diplomatic_action": "other_player_id:int action:str",
    "form_alliance": "other_player_id:int alliance_type:str='MILITARY'",
    "city_action": "city_id:int action:str target_x:int?=None target_y:int?=None",
    "unit_action": "unit_id:int action:str target_x:int?=None target_y:int?=None improvement:str?=None",
    "skip_remaining_units": "",
    "set_city_production": "city_id:int item_type:str item_name:str target_x:int?=None target_y:int?=None",
    "purchase_item": "city_id:int item_type:str item_name:str yield_type:str='YIELD_GOLD'",
    "set_research": "tech_or_civic:str category:str='tech'",
    "end_turn": "tactical:str='' strategic:str='' tooling:str='' planning:str='' hypothesis:str=''",
    "get_diary": "last_n:int=5 turn:int?=None from_turn:int?=None to_turn:int?=None",
    "get_trade_routes": "",
    "get_trade_destinations": "unit_id:int",
    "get_district_advisor": "city_id:int district_type:str",
    "get_wonder_advisor": "city_id:int wonder_name:str",
    "get_purchasable_tiles": "city_id:int",
    "purchase_tile": "city_id:int x:int y:int",
    "change_government": "government_type:str",
    "get_great_people": "",
    "get_gp_advisor": "unit_index:int",
    "recruit_great_person": "individual_id:int",
    "patronize_great_person": "individual_id:int yield_type:str='YIELD_GOLD'",
    "reject_great_person": "individual_id:int",
    "get_world_congress": "",
    "queue_wc_votes": "votes:str",
    "get_victory_progress": "",
    "get_religion_spread": "",
    "set_city_focus": "city_id:int focus:str",
    "dismiss_popup": "",
    "run_lua": "code:str context:str='gamecore'",
    "list_saves": "",
    "load_save": "save_index:int",
    "load_game_save": "save_name:str",
    "kill_game": "",
    "launch_game": "",
    "load_save_from_menu": "save_name:str?=None",
    "restart_and_load": "save_name:str?=None",
}


def _describe(fn):
    params = inspect.signature(fn).parameters
    types = get_type_hints(fn)
    names = []
    for arg in params.values():
        if arg.name == "ctx":
            continue
        kind = types[arg.name]
        optional = type(None) in get_args(kind)
        if optional:
            (kind,) = [tp for tp in get_args(kind) if tp is not type(None)]
        field = f"{arg.name}:{kind.__name__}" + ("?" if optional else "")
        if arg.default is not inspect.Parameter.empty:
            field += f"={arg.default!r}"
        names.append(field)
    return names


def test_upstream_parameters_are_preserved_in_order():
    tools = asyncio.run(server.mcp.list_tools())
    public = {tool.name: tool for tool in tools}
    assert len(public) == len(tools)
    assert len(UPSTREAM) == 76
    assert UPSTREAM.keys() <= public.keys()
    for name, signature in UPSTREAM.items():
        expected = signature.split()
        current = _describe(getattr(server, name))
        assert current[: len(expected)] == expected, name
        extensions = current[len(expected) :]
        assert all("=" in arg for arg in extensions), name
        required = {field.partition(":")[0] for field in expected if "=" not in field}
        assert set(public[name].input_schema.get("required", [])) == required, name
