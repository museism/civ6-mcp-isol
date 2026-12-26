"""Leader encounters, trade terms and city-state decisions."""

import asyncio
import re
from typing import TYPE_CHECKING

from mcp.server.mcpserver import Context

from civ_mcp import narrate as nr
from civ_mcp.binding import BindingError
from civ_mcp.connection import LuaError
from civ_mcp.diplomacy_overview import diplomacy_overview
from civ_mcp.leader_speech import inspect_leader
from civ_mcp.tools.runtime import _get_game, _logged, _narrate
from civ_mcp.turn_panels import LEADER_PANELS

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState
    from civ_mcp.orders import PanelBeforeOrder


async def _preview_interruption(gs: "GameState", panel: "PanelBeforeOrder") -> str:
    """Return a live leader choice, without touching the session or offer cache."""
    name = panel.status.partition("|")[2]
    if name not in LEADER_PANELS or name == "DiplomacyDealView":
        return ""
    try:
        sessions = await gs.get_diplomacy_sessions()
        if not sessions and name == "DiplomacyActionView":
            view = await diplomacy_overview(gs.conn, expected_turn=panel.turn)
            if view and view.startswith("DIPLOMACY_OVERVIEW |"):
                return view if await gs.get_core_turn() == panel.turn else ""
        if len(sessions) != 1:
            return ""
        current = sessions[0]
        if current.panels_hidden or current.deal_summary:
            return ""
        decision = (
            current.phase == "ACTIVE"
            and current.buttons
            and current.buttons != "GOODBYE"
        )
        goodbye = (
            current.phase == "GOODBYE"
            and current.buttons == "GOODBYE"
            and not current.choices
        )
        if not (decision or goodbye) or await gs.get_core_turn() != panel.turn:
            return ""
        return nr.narrate_diplomacy_sessions(sessions)
    except BindingError:
        raise
    except (OSError, EOFError, LuaError, ValueError):
        return ""


async def get_diplomacy(ctx: Context) -> str:
    """Get diplomatic status with all known civilizations.

    Shows diplomatic state (Friendly/Neutral/Unfriendly), relationship modifiers
    with scores and reasons, grievances, delegations/embassies, and available
    diplomatic actions you can take. Also shows visible enemy city details
    (name, population, loyalty, walls).
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_diplomacy",
        {},
        lambda: _narrate(gs.get_diplomacy, nr.narrate_diplomacy),
    )


async def get_pending_trades(ctx: Context) -> str:
    """Check for pending trade deal offers from other civilizations.

    Shows what each civ is offering and what they want in return.
    Only use respond_to_trade to answer a visible offer. PENDING without
    actionable terms is a status report. Do not accept or submit again.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_pending_trades",
        {},
        lambda: _narrate(
            lambda: gs.get_pending_deals(include_waiting=True, review=True),
            nr.narrate_pending_deals,
        ),
    )


async def get_pending_diplomacy(ctx: Context) -> str:
    """Check for pending diplomacy encounters (e.g. first meeting with a civ).

    Returns open sessions and visible choices. A hidden negotiation can
    outlive a preview. Do not reply to it. When ready to finish the turn,
    end_turn checks the game for an actual decision before proceeding.
    DIPLOMACY_OVERVIEW means an idle leader information screen. Use
    dismiss_popup to return to the map without sending a reply or offer.
    """
    gs = _get_game(ctx)

    async def _run():
        sessions = await gs.get_diplomacy_sessions()
        # The speech-to-conversation fade briefly removes all interactive
        # controls. Only sample reads, never replay a diplomatic action.
        detail = ""
        for delay in (0.0, 0.3, 0.7):
            if delay:
                await asyncio.sleep(delay)
                sessions = await gs.get_diplomacy_sessions()
            detail = ""
            if len(sessions) != 1:
                break
            current = sessions[0]
            if (
                current.panels_hidden
                or current.buttons
                or current.choices
                or current.deal_summary
                or current.phase not in {"WAIT", "OTHER"}
            ):
                break
            stage, turn = await inspect_leader(gs.conn, current)
            if not stage:
                break
            detail = f"\nLEADER_VIEW | stage={stage}, turn={turn}, session={current.session_id}, player={current.other_player_id}"
            if stage == "SPEECH":
                detail += "\nDIPLOMACY_SPEECH | Leader speech is still showing. Use recover_turn once to reveal choices. No response sent."
                break
            if stage not in {"FADING", "WAIT", "CHOICES_HIDDEN", "CHOICES_0_0"}:
                break
        if not sessions:
            overview = await diplomacy_overview(gs.conn)
            if overview:
                return overview
        return nr.narrate_diplomacy_sessions(sessions) + detail

    return await _logged(ctx, "get_pending_diplomacy", {}, _run)


async def get_city_states(ctx: Context) -> str:
    """List known city-states with envoy counts and types.

    Shows envoy tokens available, each city-state's type (Scientific,
    Industrial, etc.), how many envoys you've sent, and who is suzerain.
    Use send_envoy to send an envoy.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "get_city_states",
        {},
        lambda: _narrate(gs.get_city_states, nr.narrate_city_states),
    )


async def send_envoy(ctx: Context, player_id: int) -> str:
    """Send an envoy to a city-state.

    Args:
        player_id: The city-state's player ID (from get_city_states)

    Requires available envoy tokens. Use get_city_states to see options.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx, "send_envoy", {"player_id": player_id}, lambda: gs.send_envoy(player_id)
    )


async def get_trade_options(ctx: Context, other_player_id: int) -> str:
    """See what both sides can trade — like opening the trade screen.

    Args:
        other_player_id: The player ID (from get_diplomacy output)

    Shows gold, resources, favor, open borders status, and alliance eligibility
    for both you and the other civilization. Use before propose_trade to see
    what's available.
    """
    gs = _get_game(ctx)

    async def _run():
        opts = await gs.get_deal_options(other_player_id)
        return nr.narrate_deal_options(opts)

    return await _logged(
        ctx, "get_trade_options", {"other_player_id": other_player_id}, _run
    )


async def respond_to_trade(ctx: Context, other_player_id: int, accept: bool) -> str:
    """Accept or reject a pending trade deal.

    Args:
        other_player_id: The player ID of the civilization (from get_pending_trades)
        accept: True to accept the deal, False to reject it

    Use get_pending_trades first. A change in terms or session invalidates that review.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "respond_to_trade",
        {"other_player_id": other_player_id, "accept": accept},
        lambda: gs.respond_to_deal(other_player_id, accept),
    )


async def propose_trade(
    ctx: Context,
    other_player_id: int,
    offer_gold: int = 0,
    offer_gold_per_turn: int = 0,
    offer_resources: str = "",
    offer_favor: int = 0,
    offer_open_borders: bool = False,
    request_gold: int = 0,
    request_gold_per_turn: int = 0,
    request_resources: str = "",
    request_favor: int = 0,
    request_open_borders: bool = False,
    joint_war_target: int = 0,
    mode: str = "send",
) -> str:
    """Propose a trade deal to another civilization.

    Args:
        other_player_id: The player ID (from get_diplomacy output)
        offer_gold: Lump sum gold to give them
        offer_gold_per_turn: Gold per turn to give them (30-turn duration)
        offer_resources: Comma-separated resource types to offer, e.g. "RESOURCE_SILK,RESOURCE_TEA"
        offer_favor: Diplomatic favor to offer
        offer_open_borders: True to offer our open borders
        request_gold: Lump sum gold to request from them
        request_gold_per_turn: Gold per turn to request (30-turn duration)
        request_resources: Comma-separated resource types to request
        request_favor: Diplomatic favor to request from them
        request_open_borders: True to request their open borders
        joint_war_target: Positive ID of a third civ. Zero omits war. Requires a unique native war option.
        mode: "send" to submit once, "test" to preview AI's counter-offer without committing

    PROPOSED or PENDING means the trade is unconfirmed. Check get_pending_trades
    and get_pending_diplomacy before acting. Do not submit it again.
    Examples: Gift 100 gold: offer_gold=100. Trade silk for 3 gpt: offer_resources="RESOURCE_SILK", request_gold_per_turn=3.
    Mutual open borders: offer_open_borders=True, request_open_borders=True.
    Use mode="test" to see what the AI thinks is fair, then mode="send" to submit.
    """
    gs = _get_game(ctx)

    if mode not in {"test", "send"}:
        return "Error: mode must be 'test' or 'send'. No negotiation opened."
    amounts = (
        offer_gold,
        offer_gold_per_turn,
        offer_favor,
        request_gold,
        request_gold_per_turn,
        request_favor,
    )
    if any(type(n) is not int or not 0 <= n < 2**31 for n in amounts):
        return "Error: invalid trade amount. No negotiation opened."
    if not 0 <= joint_war_target <= 62 or (
        joint_war_target and joint_war_target == other_player_id
    ):
        return "Error: invalid joint war target. No negotiation opened."

    def resources(raw: str) -> list[str]:
        return [name.strip() for name in raw.split(",")] if raw else []

    offered, requested = resources(offer_resources), resources(request_resources)
    names = offered + requested
    if len(names) != len(set(names)) or any(
        not re.fullmatch(r"RESOURCE_[A-Z0-9_]+", name) for name in names
    ):
        return "Error: use distinct RESOURCE_ names separated by commas. No negotiation opened."
    offer_items: list[dict] = []
    request_items: list[dict] = []
    if offer_gold > 0:
        offer_items.append({"type": "GOLD", "amount": offer_gold, "duration": 0})
    if offer_gold_per_turn > 0:
        offer_items.append(
            {"type": "GOLD", "amount": offer_gold_per_turn, "duration": 30}
        )
    for res in offered:
        offer_items.append(
            {"type": "RESOURCE", "name": res, "amount": 1, "duration": 30}
        )
    if offer_favor > 0:
        offer_items.append({"type": "FAVOR", "amount": offer_favor})
    if offer_open_borders:
        offer_items.append({"type": "AGREEMENT", "subtype": "OPEN_BORDERS"})
    if request_gold > 0:
        request_items.append({"type": "GOLD", "amount": request_gold, "duration": 0})
    if request_gold_per_turn > 0:
        request_items.append(
            {"type": "GOLD", "amount": request_gold_per_turn, "duration": 30}
        )
    for res in requested:
        request_items.append(
            {"type": "RESOURCE", "name": res, "amount": 1, "duration": 30}
        )
    if request_favor > 0:
        request_items.append({"type": "FAVOR", "amount": request_favor})
    if request_open_borders:
        request_items.append({"type": "AGREEMENT", "subtype": "OPEN_BORDERS"})
    if joint_war_target > 0:
        # The agreement picker adds one parameterized item. The game handles the other side.
        offer_items.append(
            {"type": "AGREEMENT", "subtype": "JOINT_WAR", "target": joint_war_target}
        )

    if not offer_items and not request_items:
        return "Error: must specify at least one offer or request item"

    if mode == "test":
        return await _logged(
            ctx,
            "test_trade",
            {
                "other_player_id": other_player_id,
                "offer_items": offer_items,
                "request_items": request_items,
            },
            lambda: gs.test_trade(other_player_id, offer_items, request_items),
        )

    return await _logged(
        ctx,
        "propose_trade",
        {
            "other_player_id": other_player_id,
            "offer_items": offer_items,
            "request_items": request_items,
        },
        lambda: gs.propose_trade(other_player_id, offer_items, request_items),
    )


async def propose_peace(ctx: Context, other_player_id: int) -> str:
    """Propose white peace to a civilization you're at war with.

    Args:
        other_player_id: The player ID (from get_diplomacy output)

    Requires being at war and past the 10-turn war cooldown.
    On PENDING check get_pending_trades and get_pending_diplomacy. Do not resend.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "propose_peace",
        {"other_player_id": other_player_id},
        lambda: gs.propose_peace(other_player_id),
    )


async def respond_to_diplomacy(
    ctx: Context, other_player_id: int, response: str
) -> str:
    """Respond to a pending diplomacy encounter.

    Args:
        other_player_id: The player ID of the other civilization (from get_pending_diplomacy)
        response: "POSITIVE" (friendly), "NEGATIVE" (dismissive), or "EXIT" for a verified Goodbye

    The tool closes a verified, sole Goodbye for the same session. For
    SESSION_CONTINUES, recheck get_pending_diplomacy and the current choices
    before replying. Do not repeat a response to unchanged dialogue.
    Use respond_to_trade only for a confirmed live offer.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "respond_to_diplomacy",
        {"other_player_id": other_player_id, "response": response},
        lambda: gs.diplomacy_respond(other_player_id, response),
    )


async def send_diplomatic_action(
    ctx: Context, other_player_id: int, action: str
) -> str:
    """Send a proactive diplomatic action to another civilization.

    Args:
        other_player_id: The player ID (from get_diplomacy output)
        action: One of: DIPLOMATIC_DELEGATION, DECLARE_FRIENDSHIP, DENOUNCE,
                RESIDENT_EMBASSY, OPEN_BORDERS,
                DECLARE_SURPRISE_WAR, DECLARE_FORMAL_WAR, DECLARE_HOLY_WAR,
                DECLARE_LIBERATION_WAR, DECLARE_RECONQUEST_WAR,
                DECLARE_PROTECTORATE_WAR, DECLARE_COLONIAL_WAR,
                DECLARE_TERRITORIAL_WAR

    Delegations cost 25 gold and can be rejected if the civ dislikes you.
    Embassies require Writing tech. Use get_diplomacy to see available actions.
    Surprise war is always available if not allied/friends. Other war types
    (casus belli) require specific civics and conditions.
    On PENDING check get_pending_diplomacy and get_pending_trades. Do not resend.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "send_diplomatic_action",
        {"other_player_id": other_player_id, "action": action},
        lambda: gs.send_diplomatic_action(other_player_id, action),
    )


async def form_alliance(
    ctx: Context, other_player_id: int, alliance_type: str = "MILITARY"
) -> str:
    """Form an alliance with another civilization.

    Args:
        other_player_id: The player ID (from get_diplomacy output)
        alliance_type: One of: MILITARY, RESEARCH, CULTURAL, ECONOMIC, RELIGIOUS

    Requires declared friendship and Diplomatic Service civic.
    Use get_trade_options to check alliance eligibility first.
    On PENDING inspect get_pending_trades and get_pending_diplomacy. Do not resend.
    """
    gs = _get_game(ctx)
    return await _logged(
        ctx,
        "form_alliance",
        {"other_player_id": other_player_id, "alliance_type": alliance_type},
        lambda: gs.form_alliance(other_player_id, alliance_type.upper()),
    )
