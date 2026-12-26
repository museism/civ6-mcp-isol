"""High-level game state API with server-side narration.

Wraps GameConnection + lua into typed async methods that return
both structured data and human-readable narrated text. Has ZERO MCP
dependency — enabling multi-agent architectures where specialist servers
import the same GameState class but expose different tool subsets.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING
from uuid import uuid4

from civ_mcp import lua as lq
from civ_mcp import world_congress
from civ_mcp.archaeology import ArtifactReview
from civ_mcp.binding import BindingError, current_scope
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.diary import DiaryIndex
from civ_mcp.diplomacy_overview import diplomacy_overview
from civ_mcp.narrate import (
    narrate_combat_estimate,
    narrate_move_discoveries,
    narrate_settle_candidates,
    narrate_test_trade,
    village_alerts,
)
from civ_mcp.readback import (
    check_attack,
    check_charge,
    check_effect,
    check_great_person,
    check_move,
    check_tile_work,
    check_trader,
    observe,
)
from civ_mcp.run_id import safe_filename_part
from civ_mcp.settings import simplified_chinese
from civ_mcp.unit_roster import read_units

if TYPE_CHECKING:
    from civ_mcp.binding import BindingStore, SaveScope, TurnReceipt
    from civ_mcp.spatial import SpatialTracker
    from civ_mcp.world_crisis import Crisis

log = logging.getLogger(__name__)

_ITEM_TYPES_ZH = {
    "单位": "UNIT",
    "建筑": "BUILDING",
    "区域": "DISTRICT",
    "项目": "PROJECT",
}
_YIELDS_ZH = {"金币": "YIELD_GOLD", "信仰": "YIELD_FAITH", "信仰值": "YIELD_FAITH"}


def _item_type(item_type: str, name: str, *, purchase: bool = False) -> str:
    if item_type.isascii() and isinstance(name, str) and name.isascii():
        return item_type.upper()
    # An unknown category must not fall back to producing a unit.
    kind = _ITEM_TYPES_ZH.get(item_type, item_type.upper())
    allowed = ("UNIT", "BUILDING") if purchase else _ITEM_TYPES_ZH.values()
    if kind not in allowed:
        raise ValueError(
            f"无效的项目类别 {item_type!r}，可选值为 {', '.join(allowed)}。"
        )
    return kind


class GameState:
    """High-level async API for Civ 6 game state + actions."""

    def __init__(self, connection: GameConnection):
        self.conn = connection
        self.spatial: SpatialTracker | None = None
        self._last_snapshot: lq.TurnSnapshot | None = None
        self._crisis_preview: Crisis | None = None
        self.artifact_review = ArtifactReview()
        self._reviewed_offers: dict[int, str] = {}
        self._attempted_replies: dict[int, str] = {}
        self._observed_turn: int | None = None  # last turn reported to the player
        self._game_identity: tuple[str, int] | None = None  # (civ_type, seed)
        self._diary_written_turn: int | None = (
            None  # guard against double-write per turn
        )
        self.diary_index = DiaryIndex()
        self._end_turn_blocked: bool = False  # last end_turn hit a blocker (diplo/WC)
        self._pending_end_turn: bool = False  # ACTION_ENDTURN already in flight
        self._turn_store: BindingStore | None = None
        self._turn_scope: SaveScope | None = None
        self._turn_receipt: TurnReceipt | None = None
        self._turn_acknowledged = False  # Lua returned after RequestAction
        self._unreported_advance: tuple[int, int] | None = None
        self._pending_end_turn_from: int | None = (
            None  # turn number when ACTION_ENDTURN was sent
        )
        self._high_water_turn: int = 0  # highest turn seen (for regression detection)
        self._hang_retry_active: bool = False  # guard against recursive hang recovery
        self._last_game_over: lq.GameOverStatus | None = (
            None  # captured by execute_end_turn for server.py
        )
        # (ts, turn, save_name) for each successful save load — used to detect
        # save scumming in _check_save_scumming(). Bounded to last 50 entries.
        self._save_load_history: list[tuple[float, int, str]] = []
        self._run_aborted: bool = False  # set when save scumming threshold is exceeded
        # Per-turn advisor call budget — prevents compulsive advisor loops
        # (e.g. Gemini Pro's 1,567 get_wonder_advisor calls in a single turn).
        # Reset in execute_end_turn on successful turn advance.
        self._advisor_calls_this_turn: int = 0
        # One-shot warning from the most recent advisor call, consumed and
        # cleared by the server wrapper.
        self._advisor_budget_warning: str | None = None

    async def get_game_identity(self) -> tuple[str, int]:
        """Return (civ_type_lower, random_seed) for the current game.

        Always queries the game so we detect new-game loads.  When the
        identity changes, all per-game cached state is reset.
        """
        if (scope := current_scope()) is not None:
            scope.check(await self.conn.read_game_key())
            return scope.game.civ, scope.game_seed
        code = (
            "local me = Game.GetLocalPlayer() "
            "local cfg = PlayerConfigurations[me] "
            'print("GAMESEED|" .. cfg:GetCivilizationTypeName() '
            '.. "|" .. tostring(GameConfiguration.GetValue("GAME_SYNC_RANDOM_SEED"))) '
            'print("---END---")'
        )
        lines = await self.conn.execute_write(code)
        for line in lines:
            if line.startswith("GAMESEED|"):
                parts = line.split("|")
                # civ ends up in diary/log file names — keep it a plain name
                civ = safe_filename_part(parts[1].replace("CIVILIZATION_", "").lower())
                seed = int(parts[2])
                new_id = (civ, seed)
                if self._game_identity is not None and new_id != self._game_identity:
                    log.info("Game changed: %s → %s", self._game_identity, new_id)
                    self._last_snapshot = None
                    self._observed_turn = None
                    self._crisis_preview = None
                    self.artifact_review.clear()
                    self._reviewed_offers.clear()
                    self._attempted_replies.clear()
                    self._unreported_advance = None
                    self._pending_end_turn = False
                    self._pending_end_turn_from = None
                    self._diary_written_turn = None
                    self._last_game_over = None
                    self._save_load_history = []
                    self._run_aborted = False
                    self._advisor_calls_this_turn = 0
                    self._advisor_budget_warning = None
                self._game_identity = new_id
                return self._game_identity
        return ("unknown", 0)

    # ------------------------------------------------------------------
    # Query methods
    # ------------------------------------------------------------------

    async def get_core_turn(self) -> int | None:
        """Read the simulation turn independently from the InGame UI."""
        try:
            lines = await self.conn.execute_read(
                'print(Game.GetCurrentGameTurn()); print("---END---")'
            )
        except LuaError:
            return None
        if len(lines) == 1 and re.fullmatch(r"[0-9]{1,10}", str(lines[0])):
            return int(lines[0])
        return None

    async def get_game_overview(self) -> lq.GameOverview:
        # InGame context needed for GetFavor() (nil in GameCore)
        lines = await self.conn.execute_write(lq.build_overview_query())
        ov = lq.parse_overview_response(lines)
        ov.core_turn = await self.get_core_turn()
        if ov.core_turn is not None and ov.core_turn != ov.turn:
            # UI data can still belong to the old turn while an event plays.
            # Keep the original baseline until the outstanding request settles.
            return ov
        # Bootstrap: capture baseline snapshot for first end_turn diff
        if self._last_snapshot is None and not self._pending_end_turn:
            try:
                self._last_snapshot = await self._take_snapshot(ov)
            except BindingError:
                raise
            except Exception:
                log.debug("Failed to bootstrap snapshot", exc_info=True)
        return ov

    async def get_diary_snapshot(self) -> lq.DiarySnapshot:
        """Full per-turn snapshot for diary JSONL. InGame context."""
        lines = await self.conn.execute_write(lq.build_diary_full_query())
        return lq.parse_diary_full_response(lines)

    async def get_rival_snapshot(self) -> list[lq.RivalSnapshot]:
        """Lightweight per-rival stats for diary entries."""
        lines = await self.conn.execute_write(lq.build_rival_snapshot_query())
        return lq.parse_rival_snapshot_response(lines)

    async def check_game_over(self) -> lq.GameOverStatus | None:
        """Check if the game has ended (victory/defeat screen showing).

        During an AI turn, keep repeated polling in GameCore. It also
        works as a fallback if the InGame context freezes at game end.
        """
        if self._last_game_over is not None:
            return self._last_game_over
        unresolved = False
        if not self._pending_end_turn:
            try:
                lines = await self.conn.execute_write(lq.build_gameover_check())
                winner = lq.parse_gameover_response(lines)
                if winner is not None or lines == ["GAME_ACTIVE"]:
                    return winner
                unresolved = any(
                    row.startswith(("RESULT_UNCONFIRMED", "GAME_OVER|"))
                    for row in lines
                )
            except BindingError:
                raise
            except (LuaError, OSError, EOFError, ValueError):
                log.debug(
                    "Game-over check failed in InGame, trying GameCore", exc_info=True
                )
        try:
            lines = await self.conn.execute_read(lq.build_gameover_check_gamecore())
            winner = lq.parse_gameover_response(lines)
            if winner is not None:
                return winner
            unresolved |= any(
                row.startswith(("RESULT_UNCONFIRMED", "GAME_OVER|")) for row in lines
            )
        except BindingError:
            raise
        except (LuaError, OSError, EOFError, ValueError):
            log.debug("Game-over check failed in GameCore", exc_info=True)
        if unresolved:
            raise LuaError(
                "RESULT_UNCONFIRMED | Winner declared but local outcome unavailable. Pause orders."
            )
        return None

    async def get_units(self) -> list[lq.UnitInfo]:
        return await read_units(self.conn)

    async def get_builder_tasks(
        self,
    ) -> tuple[list[lq.BuilderTask], list[lq.BuilderInfo]]:
        lines = await self.conn.execute_write(lq.build_builder_tasks_query())
        return lq.parse_builder_tasks(lines)

    async def get_spies(self) -> list[lq.SpyInfo]:
        lines = await self.conn.execute_write(lq.build_get_spies_query())
        return lq.parse_spies_response(lines)

    async def spy_travel(self, unit_index: int, target_x: int, target_y: int) -> str:
        lua = lq.build_spy_travel(unit_index, target_x, target_y)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    async def spy_mission(
        self, unit_index: int, mission_type: str, target_x: int, target_y: int
    ) -> str:
        lua = lq.build_spy_mission(unit_index, mission_type, target_x, target_y)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    async def get_threat_scan(self) -> list[lq.ThreatInfo]:
        lines = await self.conn.execute_read(lq.build_threat_scan_query())
        return lq.parse_threat_scan_response(lines)

    async def get_pathing_estimate(
        self, unit_index: int, target_x: int, target_y: int
    ) -> lq.PathingEstimate:
        lines = await self.conn.execute_write(
            lq.build_pathing_estimate_query(unit_index, target_x, target_y)
        )
        return lq.parse_pathing_estimate(lines)

    async def _victory_query(self, query: str) -> list[str]:
        """The end-game screen can tear down the UI before a full query finishes."""
        try:
            lines = await self.conn.execute_write(query)
        except (LuaError, ConnectionError, TimeoutError):
            core = await self.conn.execute_read(lq.build_gameover_check_gamecore())
            if lq.parse_gameover_response(core) is None:
                raise
            return core
        if not lines:
            return await self.conn.execute_read(lq.build_gameover_check_gamecore())
        return lines

    async def get_victory_progress(self) -> lq.VictoryProgress:
        lines = await self._victory_query(lq.build_victory_progress_query())
        report = lq.parse_victory_progress_response(lines)
        if report.game_over is not None:
            self._last_game_over = report.game_over
        return report

    async def get_cities(self) -> tuple[list[lq.CityInfo], list[str]]:
        lines = await self.conn.execute_write(lq.build_cities_query())
        return lq.parse_cities_response(lines)

    async def get_map_area(
        self, center_x: int, center_y: int, radius: int = 2
    ) -> list[lq.TileInfo]:
        lines = await self.conn.execute_read(
            lq.build_map_area_query(center_x, center_y, radius)
        )
        return lq.parse_map_response(lines)

    async def get_strategic_map(self) -> lq.StrategicMapData:
        lines = await self.conn.execute_read(lq.build_strategic_map_query())
        return lq.parse_strategic_map_response(lines)

    async def get_diplomacy(self) -> list[lq.CivInfo]:
        # Uses InGame context for GetDiplomaticAI access
        lines = await self.conn.execute_write(lq.build_diplomacy_query())
        return lq.parse_diplomacy_response(lines)

    async def get_tech_civics(self) -> lq.TechCivicStatus:
        lines = await self.conn.execute_read(lq.build_tech_civics_query())
        return lq.parse_tech_civics_response(lines)

    async def get_empire_resources(
        self,
    ) -> tuple[
        list[lq.ResourceStockpile],
        list[lq.OwnedResource],
        list[lq.NearbyResource],
        dict[str, int],
    ]:
        # InGame context needed for GetResourceStockpileCap etc.
        lines = await self.conn.execute_write(lq.build_empire_resources_query())
        return lq.parse_empire_resources_response(lines)

    # ------------------------------------------------------------------
    # Action methods (run in InGame context for UnitManager access)
    # ------------------------------------------------------------------

    async def _before_unit_order(self) -> str | None:
        """Never proceed through a pending turn or a screen asking for input."""
        if self._pending_end_turn:
            return "TURN_PENDING | Check get_turn_status. No unit order submitted."
        notice = await self.dismiss_popup()
        if notice.startswith("WAITING_FOR_USER|"):
            return notice
        if "unconfirmed" in notice or notice.startswith(
            (
                "Screen left open",
                "Trade view active",
                "Cinematic view active",
                "DIPLOMACY_",
                "Disaster report changed",
                "Natural wonder screen changed",
            )
        ):
            return f"ORDER_PAUSED | {notice} No order submitted. Check get_turn_status."
        return None

    async def move_unit(self, unit_index: int, target_x: int, target_y: int) -> str:
        if blocked := await self._before_unit_order():
            return blocked
        lua = lq.build_move_unit(unit_index, target_x, target_y)
        result = _action_result(await self.conn.execute_write(lua))
        if not result.startswith(("MOVING_TO|", "CAPTURE_MOVE|")):
            return result
        result, point = await check_move(
            self.conn, result, unit_index, target_x, target_y
        )
        if (
            point is not None
            and self.spatial is not None
            and self.spatial._revealed_seeded
        ):
            try:
                vis_lines = await self.conn.execute_read(
                    lq.build_post_move_visibility_query(point.x, point.y)
                )
                tiles = lq.parse_post_move_visibility(vis_lines)
                new = self.spatial.mark_revealed({(x, y) for x, y, _ in tiles})
                if new:
                    discoveries = narrate_move_discoveries(
                        [(x, y, meta) for x, y, meta in tiles if (x, y) in new],
                        len(new),
                        zh=simplified_chinese(),
                    )
                    if discoveries:
                        result += "\n" + discoveries
                    await self.spatial.record_discovery(
                        "unit_action", (point.x, point.y), new, 0
                    )
            except BindingError:
                raise
            except (LuaError, OSError, EOFError, ValueError):
                log.debug("Post-move visibility diff failed", exc_info=True)
        return result

    async def attack_unit(self, unit_index: int, target_x: int, target_y: int) -> str:
        if blocked := await self._before_unit_order():
            return blocked
        rows = await self.conn.execute_write(
            lq.build_attack_unit(unit_index, target_x, target_y)
        )
        result = _action_result(rows)
        if result.startswith(("RANGE_ATTACK|", "MELEE_ATTACK|", "AIR_ATTACK|")):
            verified = await check_attack(self.conn, result, target_x, target_y)
            preview = lq.parse_combat_estimate(rows, 0, 0)
            if preview:
                return verified + "\n" + narrate_combat_estimate(preview)
            return verified
        return result

    async def city_attack(
        self, city_id: int, target_x: int, target_y: int, *, district: bool = False
    ) -> str:
        if blocked := await self._before_unit_order():
            return blocked
        lua = lq.build_city_attack(city_id, target_x, target_y, district=district)
        result = _action_result(await self.conn.execute_write(lua))
        if result.startswith(("CITY_RANGE_ATTACK|", "DISTRICT_RANGE_ATTACK|")):
            return await check_attack(self.conn, result, target_x, target_y)
        return result

    async def resolve_city_capture(self, city_id: int, action: str) -> str:
        lua = lq.build_resolve_city_capture(action, city_id)
        result = _action_result(await self.conn.execute_write(lua))
        if not result.startswith(action.upper() + "|"):
            return result
        query = lq.build_pending_city_query()
        prefix = f"CITY_DECISION|{city_id}|"
        rows = await observe(
            lambda: self.conn.execute_write(query),
            lambda lines: len(lines) == 1 and lines[0].startswith(prefix),
        )
        if rows == ["CITY_DECISION|NONE"]:
            return result
        if (
            len(rows) == 1
            and re.fullmatch(r"CITY_DECISION\|[0-9]+\|(rebelled|captured)\|.+", rows[0])
            and not rows[0].startswith(prefix)
        ):
            return f"{result}\nNext {rows[0]}. Review get_cities before any decision."
        return f"CITY_DECISION_UNCONFIRMED|{city_id} {action}. Check get_cities before any new decision."

    async def found_city(self, unit_index: int) -> str:
        if blocked := await self._before_unit_order():
            return blocked
        result = _action_result(
            await self.conn.execute_write(lq.build_found_city(unit_index))
        )
        if match := re.fullmatch(r"FOUNDED\|([0-9]+),([0-9]+)", result):
            x, y = map(int, match.groups())
            verify = lq.build_verify_city_at(x, y)
            lines = await observe(
                lambda: self.conn.execute_read(verify),
                lambda rows: rows == ["OK:NO_CITY"],
                delays=(0.1, 0.25, 0.45),
            )
            if not lq.parse_verify_city_at(lines):
                return (
                    f"FOUND_UNCONFIRMED|({x},{y}) | Check get_cities and get_units. "
                    "Do not repeat the founding order."
                )
        if result.startswith("Error: CANNOT_FOUND"):
            try:
                result += "\n\n" + await self.get_settle_advisor(unit_index)
            except (LuaError, ValueError, ConnectionError):
                log.debug("Settle advisor unavailable", exc_info=True)
        return result

    async def get_settle_advisor(self, unit_index: int) -> str:
        lua = lq.build_settle_advisor_query(unit_index)
        lines = await self.conn.execute_read(lua)
        candidates = lq.parse_settle_advisor_response(lines)
        if candidates:
            return narrate_settle_candidates(candidates)
        # Auto-fallback to global scan when no local candidates
        try:
            global_candidates = await self.get_global_settle_scan()
            if global_candidates:
                header = "No valid settle locations within 5 tiles. Best sites on revealed map:\n"
                return header + narrate_settle_candidates(global_candidates[:5])
        except Exception:
            log.debug("Global settle fallback failed", exc_info=True)
        return "No valid settle locations found within 5 tiles or on revealed map."

    async def get_global_settle_scan(self) -> list[lq.SettleCandidate]:
        lua = lq.build_global_settle_scan()
        lines = await self.conn.execute_read(lua)
        return lq.parse_settle_advisor_response(lines)

    async def fortify_unit(self, unit_index: int) -> str:
        lua = lq.build_fortify_unit(unit_index)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    async def skip_unit(self, unit_index: int) -> str:
        if type(unit_index) is not int or unit_index < 0:
            return "Error: Invalid unit index."
        return await self._skip_moves(unit_index)

    async def skip_remaining_units(self) -> str:
        return await self._skip_moves(None)

    async def _skip_moves(self, unit_index: int | None) -> str:
        """Pin both phases to one turn, including when an event delays InGame."""
        from civ_mcp.lua.units import build_skip_unit_probe

        guidance = (
            "暂停下令，先用 get_game_overview 核对回合。确认回合一致后再用 get_units 检查剩余行动力。"
            if simplified_chinese()
            else "Pause orders. Check get_game_overview and verify movement with get_units once turns agree."
        )
        pending = f"Error: TURN_PROCESSING | {guidance}"
        if self._pending_end_turn:
            return pending
        turn = await self.get_core_turn()
        if self._pending_end_turn:
            return pending
        if turn is None:
            return f"Error: TURN_UNCONFIRMED | {guidance}"

        def confirmed(lines: list[str], pattern: str) -> str:
            replies = [
                line
                for line in lines
                if line.startswith(("OK:", "ERR:", lq.UNSUPPORTED_PREFIX))
            ]
            if len(replies) == 1:
                if re.fullmatch(pattern, replies[0]):
                    return _action_result(replies)
                if not replies[0].startswith("OK:"):
                    return f"{_action_result(replies)} | {guidance}"
            return f"Error: SKIP_UNCONFIRMED | {guidance}"

        batch = unit_index is None
        ui = (
            lq.build_fortify_remaining_units(turn)
            if batch
            else build_skip_unit_probe(turn)
        )
        try:
            first = confirmed(
                await self.conn.execute_write(ui),
                r"OK:FORTIFIED\|[0-9]+ fortified, [0-9]+ healing"
                if batch
                else "OK:SKIP_READY",
            )
        except (LuaError, TimeoutError):
            return f"Error: SKIP_UNCONFIRMED | {guidance}"
        if first.startswith("Error:"):
            return first
        if self._pending_end_turn:
            return pending

        # Fortifying the last unit may have advanced the turn. GameCore
        # must validate the original number again before calling FinishMoves.
        core = (
            lq.build_skip_remaining_units(turn)
            if unit_index is None
            else lq.build_skip_unit(unit_index, turn)
        )
        result = confirmed(
            await self.conn.execute_read(core),
            r"OK:SKIPPED\|[0-9]+ units" if batch else "OK:SKIPPED",
        )
        if not batch:
            return result
        if result.startswith("Error:"):
            return f"{result}\n{first}"
        return f"{first}\n{result}"

    async def automate_explore(self, unit_index: int) -> str:
        lua = lq.build_automate_explore(unit_index)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    async def heal_unit(self, unit_index: int) -> str:
        lua = lq.build_heal_unit(unit_index)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    async def alert_unit(self, unit_index: int) -> str:
        lua = lq.build_alert_unit(unit_index)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    async def sleep_unit(self, unit_index: int) -> str:
        lua = lq.build_sleep_unit(unit_index)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    async def delete_unit(self, unit_index: int) -> str:
        lua = lq.build_delete_unit(unit_index)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    async def improve_tile(self, unit_index: int, improvement_name: str) -> str:
        lua = lq.build_improve_tile(unit_index, improvement_name)
        lines = await self.conn.execute_write(lua)
        return await check_tile_work(self.conn, _action_result(lines))

    async def remove_feature(self, unit_index: int) -> str:
        lua = lq.build_remove_feature(unit_index)
        lines = await self.conn.execute_write(lua)
        return await check_tile_work(self.conn, _action_result(lines))

    async def repair_improvement(self, unit_index: int) -> str:
        lua = lq.build_repair_improvement(unit_index)
        lines = await self.conn.execute_write(lua)
        return await check_tile_work(self.conn, _action_result(lines))

    async def remove_improvement(self, unit_index: int) -> str:
        lua = lq.build_remove_improvement(unit_index)
        lines = await self.conn.execute_write(lua)
        return await check_tile_work(self.conn, _action_result(lines))

    async def sacrifice_builder_charges(self, unit_index: int) -> str:
        lua = lq.build_sacrifice_builder_charges(unit_index)
        lines = await self.conn.execute_write(lua)
        return await check_charge(self.conn, _action_result(lines))

    async def build_route(self, unit_index: int) -> str:
        lua = lq.build_build_route(unit_index)
        lines = await self.conn.execute_write(lua)
        return await check_tile_work(self.conn, _action_result(lines))

    async def _resolve_type(self, kind: str, name: str) -> str:
        """Resolve Chinese labels before issuing or verifying an action."""
        # Internal IDs take the original path with no extra FireTuner call.
        # Allow mixed labels such as P-51战斗机, but reject malformed arguments
        # before sending even the read-only lookup to the game.
        if not isinstance(name, str) or not re.search(r"[\u3400-\u9fff]", name):
            field = "tech_or_civic" if kind in ("TECH", "CIVIC") else "item_name"
            return lq.lua_ident(name, field)
        name = name.strip()
        if not re.fullmatch(r"[\w .·（）()：、“”《》—-]+", name):
            raise ValueError(f"无效的游戏名称 {name!r}，请使用游戏内全名或内部 ID。")
        lines = await self.conn.execute_read(lq.build_localized_type_query(kind, name))
        replies = [s for s in lines if s.startswith("LOCALIZED_TYPES|")]
        if len(replies) != 1:
            raise ValueError(f"未能确认“{name}”的内部 ID，请使用内部 ID 重试。")
        ids = replies[0].split("|")[1:]
        if ids == [""]:
            raise ValueError(f"未找到名为“{name}”的 {kind}，请核对名称或使用内部 ID。")
        for ident in ids:
            lq.lua_ident(ident)
        if len(ids) > 1:
            raise ValueError(f"“{name}”有多个匹配项，请指定内部 ID：{', '.join(ids)}。")
        return ids[0]

    async def set_city_production(
        self,
        city_id: int,
        item_type: str,
        item_name: str,
        target_x: int | None = None,
        target_y: int | None = None,
    ) -> str:
        itype = _item_type(item_type, item_name)
        item_name = await self._resolve_type(itype, item_name)

        lua = lq.build_produce_item(city_id, itype, item_name, target_x, target_y)
        lines = await self.conn.execute_write(lua)
        receipts = [
            line for line in lines if line.startswith(("OK:", "ERR:", "MAYBE:"))
        ]
        if len(receipts) != 1 or not receipts[0].startswith(
            (f"OK:PRODUCING|{item_name}|", f"MAYBE:PRODUCING|{item_name}|")
        ):
            return _action_result(lines)

        # The request can settle after the first frame. CanStartOperation
        # can also decline an item already in the queue. Only recheck state.
        query = lq.build_verify_production(city_id, item_name)
        verified = await observe(
            lambda: self.conn.execute_read(query),
            lambda rows: len(rows) == 1 and rows[0].startswith("NOT_SET|"),
        )
        # GameCore can lack CurrentlyBuilding() or fail to resolve a city
        # by slot. Cross-check the full city ID and actual queue head using
        # InGame, which also supplies get_cities. Never resubmit the order.
        core_observation = (
            verified[0].partition("|")[0] if len(verified) == 1 else "NO_SINGLE_REPLY"
        )
        if not verified or (
            len(verified) == 1
            and verified[0].startswith(
                (
                    "VERIFY_UNAVAILABLE|",
                    "ERR:CITY_NOT_FOUND",
                    "ERR:STALE_CITY",
                    "NOT_FOUND",
                )
            )
        ):
            ui_query = lq.build_verify_production_ui(city_id, itype, item_name)
            verified = await observe(
                lambda: self.conn.execute_write(ui_query),
                lambda rows: (
                    len(rows) == 1
                    and rows[0].startswith(("NOT_SET|", "VERIFY_UNAVAILABLE|"))
                ),
            )
        if len(verified) == 1 and re.fullmatch(
            r"CONFIRMED\|(?:[0-9]+|\?) turns", verified[0]
        ):
            turns = verified[0].partition("|")[2]
            return f"PRODUCING|{item_name}|{turns}"
        if len(verified) != 1 or not verified[0].startswith("NOT_SET|"):
            observation = (
                verified[0].partition("|")[0]
                if len(verified) == 1
                else "NO_SINGLE_REPLY"
            )
            return (
                f"Error: PRODUCTION_UNCONFIRMED|{item_name}. city_id={city_id}, "
                f"core={core_observation}, last={observation}. Check get_cities. Do not resend."
            )
        if receipts[0].startswith("OK:"):
            return (
                f"Error: SILENT_FAILURE|{item_name} is not the current production "
                f"({verified[0]}). Check get_cities and the queue before retrying."
            )
        hint = ""
        if itype == "DISTRICT":
            hint = f" Tried ({target_x},{target_y})."
            try:
                placements = await self.get_district_advisor(city_id, item_name)
                if isinstance(placements, list) and placements:
                    alts = ", ".join(
                        f"({p.x},{p.y}) Adj +{p.total_adjacency}"
                        for p in placements[:5]
                    )
                    hint += f" Valid tiles: {alts}."
            except (OSError, LuaError, ValueError):
                log.debug("District alternatives unavailable", exc_info=True)
            hint += " Use get_district_advisor for details."
        elif itype == "BUILDING":
            pillaged = receipts[0].partition("PILLAGED:")[2]
            if pillaged:
                hint = f" Check pillaged districts ({pillaged}) in get_cities and repair prerequisites."
            else:
                hint = " Check district and building prerequisites."
        return f"Error: CANNOT_START|{item_name} cannot start.{hint}"

    async def purchase_item(
        self,
        city_id: int,
        item_type: str,
        item_name: str,
        yield_type: str = "YIELD_GOLD",
    ) -> str:
        itype = _item_type(item_type, item_name, purchase=True)
        yield_type = lq.lua_ident(_YIELDS_ZH.get(yield_type, yield_type), "yield_type")
        item_name = await self._resolve_type(itype, item_name)
        lua = lq.build_purchase_item(city_id, itype, item_name, yield_type)
        result = _action_result(await self.conn.execute_write(lua))
        if not result.startswith("PURCHASE_REQUESTED|"):
            return result
        receipt = re.fullmatch(
            r"PURCHASE_REQUESTED\|([A-Z0-9_]+)\|(\d+)\|(-?\d+)\|(\d+)([gf])", result
        )
        if (
            receipt
            and receipt[1] == item_name
            and receipt[5] == ("f" if yield_type == "YIELD_FAITH" else "g")
        ):
            before, balance, cost = map(int, receipt.groups()[1:4])
            verify = lq.build_verify_purchase(city_id, itype, item_name, yield_type)

            def confirmed(rows: list[str]) -> bool:
                current = (
                    re.fullmatch(r"PURCHASE_STATE\|(\d+)\|(-?\d+)", rows[0])
                    if len(rows) == 1
                    else None
                )
                return bool(
                    current
                    and int(current[1]) == before + 1
                    and int(current[2]) == balance - cost
                )

            rows = await observe(
                lambda: self.conn.execute_write(verify),
                lambda lines: (
                    len(lines) == 1
                    and lines[0].startswith("PURCHASE_STATE|")
                    and not confirmed(lines)
                ),
            )
            if confirmed(rows):
                return f"PURCHASED|{item_name}|cost={cost}{receipt[5]} (had {balance}{receipt[5]})"
        query = "get_units" if itype == "UNIT" else "get_cities"
        return f"PURCHASE_UNCONFIRMED|{item_name} in city {city_id}. Check {query} and get_game_overview. Do not purchase twice."

    async def list_city_production(self, city_id: int) -> list[lq.ProductionOption]:
        lua = lq.build_city_production_query(city_id)
        # Must use InGame context — bq:CanProduce() throws "Not Implemented" in GameCore
        lines = await self.conn.execute_write(lua)
        return lq.parse_city_production_response(lines)

    async def set_research(self, tech_name: str) -> str:
        return await self._set_study("TECH", tech_name)

    async def set_civic(self, civic_name: str) -> str:
        return await self._set_study("CIVIC", civic_name)

    async def _set_study(self, kind: str, name: str) -> str:
        name = await self._resolve_type(kind, name)
        if kind == "TECH":
            submit, fallback = lq.build_set_research, lq.build_set_research_gamecore
            getter, table, prefix = (
                "GetTechs():GetResearchingTech()",
                "Technologies",
                "RESEARCHING",
            )
        else:
            submit, fallback = lq.build_set_civic, lq.build_set_civic_gamecore
            getter, table, prefix = (
                "GetCulture():GetProgressingCivic()",
                "Civics",
                "PROGRESSING",
            )
        result = _action_result(await self.conn.execute_write(submit(name)))
        if not result.startswith(prefix + "|"):
            return result
        verify = (
            "local id = Game.GetLocalPlayer(); "
            f'local idx = GameInfo.{table}["{name}"].Index; '
            f"local cur = Players[id]:{getter}; "
            "print(cur == idx and 'MATCH' or 'MISMATCH:'..tostring(cur)..'~='..tostring(idx)); "
            f'print("{lq.SENTINEL}")'
        )
        observations: list[str] = []

        def waiting(rows: list[str]) -> bool:
            if len(rows) == 1 and re.fullmatch(r"MISMATCH:-?[0-9]+~=[0-9]+", rows[0]):
                observations.append(rows[0])
                return True
            return False

        check = await observe(
            lambda: self.conn.execute_read(verify), waiting, delays=(0.1, 0.25)
        )
        if check == ["MATCH"]:
            return result
        if len(observations) == 3 and len(set(observations)) == 1:
            # Only use the existing fallback for a stable, confirmed mismatch.
            # Recheck that nothing else was selected in the dispatch frame.
            previous = int(observations[0].partition(":")[2].partition("~=")[0])
            return _action_result(
                await self.conn.execute_read(fallback(name, previous))
            )
        return f"Error: RESEARCH_UNCONFIRMED|{name}. Recheck get_game_overview. No fallback sent."

    # ------------------------------------------------------------------
    # Diplomacy methods
    # ------------------------------------------------------------------

    async def get_diplomacy_sessions(self) -> list[lq.DiplomacySession]:
        lua = lq.build_diplomacy_session_query()
        lines = await self.conn.execute_write(lua)
        return lq.parse_diplomacy_sessions(lines)

    async def diplomacy_respond(self, other_player_id: int, response: str) -> str:
        async def current_session() -> lq.DiplomacySession | None:
            sessions = await self.get_diplomacy_sessions()
            return next(
                (s for s in sessions if s.other_player_id == other_player_id), None
            )

        before = await current_session()
        if before is None:
            return "Error: NO_SESSION"
        if before.deal_summary:
            return "Error: A trade offer is open. Use respond_to_trade to answer it."

        response = response.upper()
        if response not in {"POSITIVE", "NEGATIVE", "EXIT"}:
            return "Error: Expected POSITIVE, NEGATIVE or EXIT."
        # If the farewell was already visible, never send a new answer should
        # the panel change while the request is in transit.
        lua = lq.build_diplomacy_respond(
            other_player_id,
            "EXIT" if before.buttons == "GOODBYE" else response,
            expected_session_id=before.session_id,
            expected_buttons=before.buttons or None,
        )
        lines = await self.conn.execute_write(lua)
        result = _action_result(lines)

        if not result.startswith("RESPONSE_SENT|"):
            return result

        # Allow the engine to process AddResponse before checking again.
        await asyncio.sleep(0.3)
        check_lines = await self.conn.execute_write(
            lq.build_check_diplomacy_session_state(other_player_id)
        )
        prefix = f"OK:RESPONDED|{response}|"
        if "SESSION_CLOSED" in check_lines:
            return prefix + "SESSION_CLOSED"
        if f"SESSION_OPEN|{before.session_id}" not in check_lines:
            return prefix + "SESSION_UNCONFIRMED — check get_pending_diplomacy."

        after = await current_session()
        # Cinema transitions temporarily hide the conversation. Retry reads,
        # never the answer, and never infer a farewell from elapsed time.
        for _ in range(2):
            if (
                not after
                or after.session_id != before.session_id
                or after.deal_summary
                or after.buttons
            ):
                break
            await asyncio.sleep(0.4)
            after = await current_session()
        if after is None:
            return prefix + "SESSION_UNCONFIRMED — check get_pending_diplomacy."
        if after.session_id != before.session_id:
            return prefix + "SESSION_CHANGED — check get_pending_diplomacy."
        if after.deal_summary or after.phase == "DEAL":
            return prefix + "SESSION_CONTINUES — check get_pending_trades."
        if after.buttons == "GOODBYE":
            close_lua = lq.build_diplomacy_respond(
                other_player_id, "EXIT", expected_session_id=before.session_id
            )
            closed = _action_result(await self.conn.execute_write(close_lua))
            if closed == "SESSION_CLOSED":
                return prefix + "SESSION_CLOSED (auto-closed goodbye phase)"
            return prefix + f"SESSION_UNCONFIRMED — {closed}"

        notes = [prefix + "SESSION_CONTINUES"]
        if after.dialogue_text:
            notes.append(f'Leader says: "{after.dialogue_text}"')
        if after.reason_text:
            notes.append(f"Reason/agenda: {after.reason_text}")
        if after.buttons:
            notes.append(f"Buttons: {after.buttons}")
        if not after.buttons or after.dialogue_text == before.dialogue_text:
            notes.append("Recheck get_pending_diplomacy before sending another reply.")
        return "\n".join(notes)

    async def send_diplomatic_action(self, other_player_id: int, action: str) -> str:
        if action.upper() == "OPEN_BORDERS":
            # Session-based OPEN_BORDERS causes AI turn hang.
            # Route through the trade deal API instead (mutual open borders).
            return await self.propose_trade(
                other_player_id,
                offer_items=[{"type": "AGREEMENT", "subtype": "OPEN_BORDERS"}],
                request_items=[{"type": "AGREEMENT", "subtype": "OPEN_BORDERS"}],
            )
        action = action.upper()
        return await self._request_diplomacy(
            other_player_id, action, lq.build_send_diplo_action(other_player_id, action)
        )

    async def _request_diplomacy(
        self, other_player_id: int, action: str, script: str
    ) -> str:
        """Submit once. Only close an observed farewell from this exact exchange."""
        result = _action_result(await self.conn.execute_write(script))
        if result.startswith("Error:") and not result.startswith(
            "Error: ACTION_UNCONFIRMED"
        ):
            return result
        pending = (
            f"PENDING|{action} with player {other_player_id} unconfirmed. "
            "Do not resend. Check get_pending_diplomacy, get_pending_trades and get_diplomacy."
        )
        request = re.fullmatch(r"(REQUESTED|PROPOSED)\|(-?\d+)\|(.+)", result)
        if not request:
            return pending
        _, sid, name = request.groups()
        query = lq.build_diplomatic_outcome(other_player_id, action)
        status = re.compile(
            r"OUTCOME\|(YES|UNKNOWN)\|(-?\d+)\|(IDLE|PENDING|WAIT|ACTIVE|DEAL|OTHER|GOODBYE)"
        )

        def waiting(lines: list[str]) -> bool:
            match = status.fullmatch(lines[0]) if len(lines) == 1 else None
            if not match:
                return False
            known, current, phase = match.groups()
            return (phase == "WAIT" and sid == current) or (
                phase in ("IDLE", "PENDING") and known == "UNKNOWN"
            )

        rows = await observe(
            lambda: self.conn.execute_write(query), waiting, delays=(0.1, 0.25, 0.5)
        )
        checked = status.fullmatch(rows[0]) if len(rows) == 1 else None
        if not checked:
            return pending
        known, current, phase = checked.groups()
        message = pending
        if known == "YES":
            if action.startswith("DECLARE_") and action != "DECLARE_FRIENDSHIP":
                message = f"WAR_DECLARED|{action} against {name} confirmed. Check combat availability next turn."
            else:
                message = f"CONFIRMED|{action} with {name}"
        if current != "-1" and current != sid:
            return f"{message}\nSESSION_CHANGED | Check get_pending_diplomacy and get_pending_trades."
        if phase == "GOODBYE" and current == sid and int(sid) >= 0:
            close = lq.build_diplomacy_respond(
                other_player_id, "EXIT", expected_session_id=int(sid)
            )
            closed = _action_result(await self.conn.execute_write(close))
            if closed != "SESSION_CLOSED":
                return f"{message}\nSESSION_UNCONFIRMED | Recheck get_pending_diplomacy. {closed}"
            message += "\nSESSION_CLOSED | Only the farewell was closed."
        elif phase == "DEAL":
            return f"{message}\nDEAL_VIEW | Check get_pending_trades before responding."
        elif phase != "IDLE":
            return f"{message}\nSESSION_CONTINUES | Check get_pending_diplomacy and get_pending_trades. Do not resend."
        overview = await diplomacy_overview(
            self.conn, close=True, expected_player=other_player_id
        )
        return f"{message}\n{overview}" if overview else message

    # ------------------------------------------------------------------
    # Trade deal methods (InGame context)
    # ------------------------------------------------------------------

    async def get_deal_options(self, other_player_id: int) -> lq.DealOptions:
        lua = lq.build_deal_options_query(other_player_id)
        lines = await self.conn.execute_write(lua)
        return lq.parse_deal_options_response(lines)

    async def get_pending_deals(
        self, *, include_waiting: bool = False, review: bool = False
    ) -> list[lq.PendingDeal]:
        if review:
            self._reviewed_offers.clear()
        lua = lq.build_pending_deals_query()
        lines = await self.conn.execute_write(lua)
        deals = lq.parse_pending_deals_response(lines, include_waiting=include_waiting)
        if review:
            # Only agent-visible terms authorize a reply. Background probes and
            # preview quotes must never replace what was actually presented.
            for deal in deals:
                pid = deal.other_player_id
                terms = [
                    row.split("|", 2)[2]
                    for row in lines
                    if row.startswith(f"TERMS|{pid}|")
                ]
                items = deal.items_from_us + deal.items_from_them
                if (
                    not deal.awaiting_reply
                    and len(terms) == 1
                    and items
                    and re.fullmatch(r"[0-9:;,\-]{1,8192}", terms[0])
                    and terms[0].count(";") + 1 == len(items)
                ):
                    if terms[0] == self._attempted_replies.get(pid):
                        deal.awaiting_reply = True
                    else:
                        self._reviewed_offers[pid] = terms[0]
        return deals

    async def respond_to_deal(self, other_player_id: int, accept: bool) -> str:
        expected = self._reviewed_offers.pop(other_player_id, None)
        if expected is None:
            return "PENDING|Review get_pending_trades first. No verified offer or the previous reply was already attempted. Nothing sent."
        lua = lq.build_respond_to_deal(other_player_id, accept, expected_terms=expected)
        self._attempted_replies[other_player_id] = expected
        lines = await self.conn.execute_write(lua)
        if len(lines) == 1 and lines[0].startswith(
            ("ERR:NO_DEAL|", "ERR:OFFER_CHANGED|", "ERR:REPLY_REFUSED|")
        ):
            self._attempted_replies.pop(other_player_id, None)
            return _action_result(lines)
        if len(lines) != 1 or not lines[0].startswith("OK:DEAL_"):
            return "PENDING|Trade reply unconfirmed. Check get_pending_trades. Do not resend."
        return (
            _action_result(lines)
            + " | Reply submitted. Check get_pending_trades and get_pending_diplomacy for any follow-up."
        )

    async def propose_trade(
        self,
        other_player_id: int,
        offer_items: list[dict],
        request_items: list[dict],
    ) -> str:
        lua = lq.build_propose_trade(other_player_id, offer_items, request_items)
        lines = await self.conn.execute_write(lua)
        result = _action_result(lines)
        if result.startswith("Error:") and not result.startswith(
            "Error: ACTION_UNCONFIRMED"
        ):
            return result
        if not result.startswith("PROPOSED|"):
            return (
                "PENDING|No acknowledgement. Check get_pending_trades and "
                "get_pending_diplomacy. Do not resend."
            )
        # A proposal can be followed by a counter-offer or a leader's
        # response. Leave both screens intact and inspect the next frame.
        await asyncio.sleep(0.3)
        try:
            status = await self.conn.execute_write(
                lq.build_trade_status_query(other_player_id)
            )
        except Exception:
            log.debug("Could not verify trade proposal", exc_info=True)
            status = []
        if any(i.get("subtype") == "OPEN_BORDERS" for i in offer_items + request_items):
            for line in status:
                borders = re.fullmatch(r"BORDERS\|(true|false)\|(true|false)", line)
                if borders:
                    ours, theirs = borders.groups()
                    result += f". Open borders granted by us: {ours}, by them: {theirs}"
                    break
        if "TRADE|OFFER" in status:
            return (
                f"{result}. A current offer is visible. Review get_pending_trades "
                f"before using respond_to_trade(other_player_id={other_player_id}, ...)."
            )
        if "TRADE|SESSION" in status:
            return f"{result}. Session open. Check get_pending_diplomacy and get_pending_trades."
        if [row for row in status if row.startswith("TRADE|")] != ["TRADE|IDLE"]:
            return (
                f"{result}. Reply pending or unconfirmed. Do not resend. "
                "Check get_pending_trades and get_pending_diplomacy."
            )
        message = f"{result}. No open session. Acceptance is unconfirmed."
        overview = await diplomacy_overview(
            self.conn, close=True, expected_player=other_player_id
        )
        return f"{message}\n{overview}" if overview else message

    async def test_trade(
        self,
        other_player_id: int,
        offer_items: list[dict],
        request_items: list[dict],
    ) -> str:
        token = uuid4().hex
        lua = lq.build_test_trade(
            other_player_id, offer_items, request_items, token=token
        )
        lines = await self.conn.execute_write(lua)
        if any(line.startswith("ERR:") for line in lines):
            return _action_result(lines)
        lq.raise_if_unsupported(lines)
        if "PREVIEW|OPENING" not in lines:
            return "Error: No confirmed preview. Check get_pending_diplomacy and get_pending_trades."

        # A preview spans several UI frames. Only the same request may poll
        # it, and a timeout must never be converted to a proposal or a reply.
        poll = lq.build_trade_preview_poll(token)
        finished = False
        try:
            for _ in range(16):
                await asyncio.sleep(0.15)
                lines = await self.conn.execute_write(poll)
                if any(line.startswith("ERR:") for line in lines):
                    finished = True
                    return _action_result(lines)
                if "PREVIEW_DONE" in lines and "AI_COUNTER" in lines:
                    finished = True
                    return narrate_test_trade(lq.parse_test_trade_response(lines))
                if not any(line.startswith("PREVIEW|") for line in lines):
                    break
        finally:
            if not finished:
                try:
                    await self.conn.execute_write(
                        lq.build_trade_preview_poll(token, cancel=True)
                    )
                except (ConnectionError, LuaError):
                    log.debug("Could not detach trade preview observers", exc_info=True)
        return (
            "PENDING|Trade preview not confirmed closed. No proposal submitted. "
            "Do not accept, reject or resend. Check get_pending_diplomacy and get_pending_trades."
        )

    async def propose_peace(self, other_player_id: int) -> str:
        return await self._request_diplomacy(
            other_player_id, "MAKE_PEACE", lq.build_propose_peace(other_player_id)
        )

    async def form_alliance(self, other_player_id: int, alliance_type: str) -> str:
        return await self._request_diplomacy(
            other_player_id,
            f"ALLIANCE_{alliance_type.upper()}",
            lq.build_form_alliance(other_player_id, alliance_type.upper()),
        )

    # ------------------------------------------------------------------
    # Policy methods (InGame context)
    # ------------------------------------------------------------------

    async def get_policies(self) -> lq.GovernmentStatus:
        lua = lq.build_policies_query()
        lines = await self.conn.execute_write(lua)
        return lq.parse_policies_response(lines)

    async def set_policies(self, assignments: dict[int, str]) -> str:
        lua = lq.build_set_policies(assignments)
        lines = await self.conn.execute_write(lua)
        result = _action_result(lines)
        if not result.startswith("POLICIES_SET|"):
            return result
        query = lq.build_policies_query()

        def matches(rows: list[str]) -> bool:
            status = lq.parse_policies_response(rows)
            slots = {s.slot_index: s.current_policy for s in status.slots}
            return len(slots) == len(status.slots) and all(
                idx in slots and slots[idx] == (None if pol.upper() == "NONE" else pol)
                for idx, pol in assignments.items()
            )

        rows = await observe(
            lambda: self.conn.execute_write(query),
            lambda lines: (
                any(r.startswith("SLOT|") for r in lines) and not matches(lines)
            ),
        )
        if matches(rows):
            return "POLICIES_SET|Verified all requested slots."
        return "POLICIES_UNCONFIRMED|Review get_policies before changing any cards. No changes resent."

    # ------------------------------------------------------------------
    # Governor methods (InGame context)
    # ------------------------------------------------------------------

    async def get_governors(self) -> lq.GovernorStatus:
        lua = lq.build_governors_query()
        lines = await self.conn.execute_write(lua)
        return lq.parse_governors_response(lines)

    async def appoint_governor(self, governor_type: str) -> str:
        lua = lq.build_appoint_governor(governor_type)
        lines = await self.conn.execute_write(lua)
        return await check_effect(
            self.conn,
            _action_result(lines),
            "APPOINT",
            "APPOINTED",
            f'return Players[me]:GetGovernors():HasGovernor(GameInfo.Governors["{governor_type}"].Hash)',
            "get_governors",
        )

    async def assign_governor(self, governor_type: str, city_id: int) -> str:
        lua = lq.build_assign_governor(governor_type, city_id)
        lines = await self.conn.execute_write(lua)
        return await check_effect(
            self.conn,
            _action_result(lines),
            "ASSIGN",
            "ASSIGNED",
            f"""
            local g=Players[me]:GetGovernors():GetGovernor(GameInfo.Governors["{governor_type}"].Hash)
            local dest=g and g:GetAssignedCity()
            local city=CityManager.GetCity(me,{lq.lua_int(city_id) % 65536})
            return city~=nil and dest~=nil and dest:GetID()==city:GetID() and
                ({lq.lua_int(city_id)}<65536 or dest:GetID()=={lq.lua_int(city_id)})
            """,
            "get_governors",
        )

    async def promote_governor(self, governor_type: str, promotion_type: str) -> str:
        # Both are also interpolated into the verification Lua below
        lq.lua_ident(governor_type, "governor_type")
        lq.lua_ident(promotion_type, "promotion_type")
        lua = lq.build_promote_governor(governor_type, promotion_type)
        lines = await self.conn.execute_write(lua)
        result = _action_result(lines)
        if result.startswith("PROMOTED|"):
            query = (
                f"local me = Game.GetLocalPlayer(); "
                f"local pGovs = Players[me]:GetGovernors(); "
                f'local gov = GameInfo.Governors["{governor_type}"]; '
                f'local promo = GameInfo.GovernorPromotions["{promotion_type}"]; '
                f"if gov and promo then "
                f"  local g = pGovs:GetGovernor(gov.Hash); "
                f"  if g and g:HasPromotion(promo.Index) then "
                f'    print("VERIFIED") '
                f"  else "
                f'    print("ERR:PROMOTION_FAILED|{promotion_type} was not applied") '
                f"  end "
                f"else "
                f'  print("ERR:LOOKUP_FAILED") '
                f"end; "
                f'print("{lq.SENTINEL}")'
            )
            verify = await observe(
                lambda: self.conn.execute_write(query),
                lambda rows: (
                    len(rows) == 1 and rows[0].startswith("ERR:PROMOTION_FAILED|")
                ),
            )
            if verify != ["VERIFIED"]:
                return f"GOVERNOR_UNCONFIRMED|{promotion_type}. Check get_governors before spending another title."
        return result

    # ------------------------------------------------------------------
    # Promotion methods
    # ------------------------------------------------------------------

    async def get_unit_promotions(self, unit_id: int) -> lq.UnitPromotionStatus:
        lua = lq.build_unit_promotions_query(unit_id)
        lines = await self.conn.execute_write(lua)
        return lq.parse_unit_promotions_response(lines)

    async def promote_unit(self, unit_id: int, promotion_type: str) -> str:
        lua = lq.build_promote_unit(unit_id, promotion_type)
        result = _action_result(await self.conn.execute_write(lua))
        receipt = re.fullmatch(r"PROMOTION_REQUESTED\|([0-9]{1,10})", result)
        if not receipt:
            return result
        actual = int(receipt[1])
        if actual == unit_id or (unit_id < 65536 and actual % 65536 == unit_id):
            verify = lq.build_verify_promotion(actual, promotion_type)
            lines = await observe(
                lambda: self.conn.execute_read(verify),
                lambda rows: rows == ["PROMOTION_PENDING"],
            )
            if lines == ["PROMOTION_CONFIRMED"]:
                return f"PROMOTED|{promotion_type} (id:{actual})"
        return f"PROMOTION_UNCONFIRMED|{promotion_type} (id:{unit_id}). Recheck get_units and get_unit_promotions before any new order."

    # ------------------------------------------------------------------
    # City-state / Envoy methods (InGame context)
    # ------------------------------------------------------------------

    async def get_city_states(self) -> lq.EnvoyStatus:
        lua = lq.build_city_states_query()
        lines = await self.conn.execute_write(lua)
        return lq.parse_city_states_response(lines)

    async def send_envoy(self, city_state_player_id: int) -> str:
        lua = lq.build_send_envoy(city_state_player_id)
        lines = await self.conn.execute_write(lua)
        result = _action_result(lines)
        receipt = re.fullmatch(r"ENVOY_REQUESTED\|(.+)\|before:(\d+),(\d+)", result)
        if not receipt:
            return result
        available, before = int(receipt[2]), int(receipt[3])
        query = (
            "local me = Game.GetLocalPlayer(); "
            f"local received = Players[{city_state_player_id}]:GetInfluence():GetTokensReceived(me); "
            'print("ENVOYS|" .. Players[me]:GetInfluence():GetTokensToGive() .. "|" .. received); '
            f'print("{lq.SENTINEL}")'
        )

        def verified(rows: list[str]) -> bool:
            if len(rows) != 1 or not (
                m := re.fullmatch(r"ENVOYS\|(\d+)\|(\d+)", rows[0])
            ):
                return False
            return int(m[1]) < available and int(m[2]) > before

        check = await observe(
            lambda: self.conn.execute_write(query), lambda rows: not verified(rows)
        )
        if verified(check):
            _, left, received = check[0].split("|")
            return f"ENVOY_SENT|{receipt[1]}|remaining:{left}|received:{received}"
        return "ENVOY_UNCONFIRMED | Check get_city_states before sending another envoy."

    # ------------------------------------------------------------------
    # Pantheon methods (InGame context)
    # ------------------------------------------------------------------

    async def get_pantheon_status(self) -> lq.PantheonStatus:
        lua = lq.build_pantheon_status_query()
        lines = await self.conn.execute_write(lua)
        return lq.parse_pantheon_status_response(lines)

    async def choose_pantheon(self, belief_type: str) -> str:
        lua = lq.build_choose_pantheon(belief_type)
        lines = await self.conn.execute_write(lua)
        return await check_effect(
            self.conn,
            _action_result(lines),
            "PANTHEON",
            "PANTHEON_FOUNDED",
            f'return Players[me]:GetReligion():GetPantheon()==GameInfo.Beliefs["{belief_type}"].Index',
            "get_pantheon_beliefs",
        )

    # ------------------------------------------------------------------
    # Religion founding methods (InGame context)
    # ------------------------------------------------------------------

    async def get_religion_founding_status(self) -> lq.ReligionFoundingStatus:
        lua = lq.build_religion_beliefs_query()
        lines = await self.conn.execute_write(lua)
        return lq.parse_religion_beliefs_response(lines)

    async def found_religion(
        self, religion_type: str, follower_belief: str, founder_belief: str
    ) -> str:
        lua = lq.build_found_religion(religion_type, follower_belief, founder_belief)
        lines = await self.conn.execute_write(lua)
        return await check_effect(
            self.conn,
            _action_result(lines),
            "RELIGION",
            "RELIGION_FOUNDED",
            f"""
            local wanted=GameInfo.Religions["{religion_type}"].Index
            if Players[me]:GetReligion():GetReligionTypeCreated()~=wanted then return false end
            for _,v in pairs(Game.GetReligion():GetReligions()) do
                if v.Religion==wanted and v.Founder==me then
                    local have={{}}
                    for _,b in pairs(v.Beliefs) do have[b]=true end
                    return have[GameInfo.Beliefs["{follower_belief}"].Index] and have[GameInfo.Beliefs["{founder_belief}"].Index]
                end
            end
            """,
            "get_religion_beliefs",
        )

    # ------------------------------------------------------------------
    # Unit upgrade methods (InGame context)
    # ------------------------------------------------------------------

    async def check_unit_upgrade(self, unit_id: int) -> str:
        lua = lq.build_unit_upgrade_query(unit_id)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    async def upgrade_unit(self, unit_id: int) -> str:
        lua = lq.build_upgrade_unit(unit_id)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    # ------------------------------------------------------------------
    # Dedications / Commemorations
    # ------------------------------------------------------------------

    async def get_dedications(self) -> lq.DedicationStatus:
        lua = lq.build_dedications_query()
        lines = await self.conn.execute_write(lua)
        return lq.parse_dedications_response(lines)

    async def choose_dedication(self, dedication_index: int) -> str:
        lua = lq.build_choose_dedication(dedication_index)
        lines = await self.conn.execute_write(lua)
        return await check_effect(
            self.conn,
            _action_result(lines),
            "DEDICATION",
            "DEDICATION_CHOSEN",
            f"""
            for _,v in pairs(Game.GetEras():GetPlayerActiveCommemorations(me) or {{}}) do
                if v=={lq.lua_int(dedication_index)} then return true end
            end
            """,
            "get_dedications",
        )

    # ------------------------------------------------------------------
    # District / wonder advisor (with per-turn budget)
    # ------------------------------------------------------------------

    # Pathological loops (Gemini Pro's 1,567 calls in one turn) motivate a
    # per-turn budget. Opus averages 2-4 advisor calls/turn so 20 leaves
    # 5x headroom for legitimate exploration.
    ADVISOR_BUDGET_SOFT = 10
    ADVISOR_BUDGET_HARD = 20

    def _advisor_budget_check(self) -> tuple[str | None, str | None]:
        """Check advisor budget. Returns (hard_error, soft_warning).

        - hard_error: short-circuit string if budget exceeded (caller returns it)
        - soft_warning: string to prepend to the result, or None
        """
        # Increment unconditionally — the hard-cap path stays sticky until
        # the end-of-turn reset, and reporting the true call count is more
        # honest for logs and telemetry.
        self._advisor_calls_this_turn += 1
        n = self._advisor_calls_this_turn
        if n > self.ADVISOR_BUDGET_HARD:
            return (
                f"ERR:ADVISOR_BUDGET_EXCEEDED|You have made {n} advisor calls "
                f"this turn (limit {self.ADVISOR_BUDGET_HARD}). The advisors "
                f"rank placements; they are not for brute-forcing every "
                f"wonder or district. Make a decision with the information "
                f"you already have, skip this step, or end your turn. Budget "
                f"resets next turn.",
                None,
            )
        if n >= self.ADVISOR_BUDGET_SOFT:
            return (
                None,
                f"ADVISOR BUDGET WARNING: {n}/{self.ADVISOR_BUDGET_HARD} "
                f"advisor calls this turn. Consolidate your queries — the "
                f"advisors rank placements, not iterate through options.",
            )
        return None, None

    async def get_district_advisor(
        self, city_id: int, district_type: str
    ) -> list[lq.DistrictPlacement] | str:
        """Returns placements list, or an error string if placement is impossible."""
        hard_err, soft_warn = self._advisor_budget_check()
        if hard_err:
            return hard_err
        lua = lq.build_district_advisor_query(city_id, district_type)
        lines = await self.conn.execute_write(lua)
        # Check for error bail lines (parser only looks for DPLOT| and silently
        # discards errors, losing the actual reason for failure)
        for line in lines:
            if line.startswith("ERR:"):
                return line  # propagate the specific error to the agent
        # Warning only attaches to the success path — error-string returns
        # bypass the server wrapper's narration branch and would otherwise
        # leave a stale warning for the next advisor call.
        self._advisor_budget_warning = soft_warn
        return lq.parse_district_advisor_response(lines)

    async def get_wonder_advisor(
        self, city_id: int, wonder_name: str
    ) -> list[lq.WonderPlacement] | str:
        """Returns placements list, or an error string if budget exceeded."""
        hard_err, soft_warn = self._advisor_budget_check()
        if hard_err:
            return hard_err
        lua = lq.build_wonder_advisor_query(city_id, wonder_name)
        lines = await self.conn.execute_write(lua)
        # Warning only attaches to the success path (same reason as above)
        self._advisor_budget_warning = soft_warn
        return lq.parse_wonder_advisor_response(lines)

    # ------------------------------------------------------------------
    # Tile purchase methods (InGame context)
    # ------------------------------------------------------------------

    async def get_purchasable_tiles(self, city_id: int) -> list[lq.PurchasableTile]:
        lua = lq.build_purchasable_tiles_query(city_id)
        lines = await self.conn.execute_write(lua)
        return lq.parse_purchasable_tiles_response(lines)

    async def purchase_tile(self, city_id: int, x: int, y: int) -> str:
        lua = lq.build_purchase_tile(city_id, x, y)
        result = _action_result(await self.conn.execute_write(lua))
        if not result.startswith("TILE_REQUESTED|"):
            return result
        receipt = re.fullmatch(r"TILE_REQUESTED\|(\d+),(\d+)\|(-?\d+)\|(\d+)", result)
        if receipt and (int(receipt[1]), int(receipt[2])) == (x, y):
            balance, cost = int(receipt[3]), int(receipt[4])
            verify = lq.build_verify_tile_purchase(x, y)
            expected = [f"TILE_STATE|OURS|{balance - cost}"]
            rows = await observe(
                lambda: self.conn.execute_write(verify),
                lambda lines: (
                    len(lines) == 1
                    and lines != expected
                    and lines[0].startswith(("TILE_STATE|FREE|", "TILE_STATE|OURS|"))
                ),
            )
            if rows == expected:
                return f"TILE_PURCHASED|({x},{y})|cost:{cost}"
        return f"TILE_UNCONFIRMED|({x},{y}). Check get_map_area and get_game_overview before another purchase."

    # ------------------------------------------------------------------
    # Government change (InGame context)
    # ------------------------------------------------------------------

    async def change_government(self, government_type: str) -> str:
        lua = lq.build_change_government(government_type)
        lines = await self.conn.execute_write(lua)
        return await check_effect(
            self.conn,
            _action_result(lines),
            "GOVERNMENT",
            "GOVERNMENT_CHANGED",
            f'return Players[me]:GetCulture():GetCurrentGovernment()==GameInfo.Governments["{government_type}"].Index',
            "get_policies",
        )

    # ------------------------------------------------------------------
    # Great People (InGame context)
    # ------------------------------------------------------------------

    async def get_great_people(self) -> list[lq.GreatPersonInfo]:
        lua = lq.build_great_people_query()
        lines = await self.conn.execute_write(lua)
        return lq.parse_great_people_response(lines)

    async def get_gp_advisor(self, unit_index: int) -> lq.GPAdvisorResult | None:
        lua = lq.build_gp_advisor_query(unit_index)
        lines = await self.conn.execute_write(lua)
        return lq.parse_gp_advisor_response(lines)

    async def recruit_great_person(self, individual_id: int) -> str:
        lua = lq.build_recruit_great_person(individual_id)
        lines = await self.conn.execute_write(lua)
        return await check_great_person(
            self.conn, _action_result(lines), individual_id, patronage=False
        )

    async def patronize_great_person(
        self, individual_id: int, yield_type: str = "YIELD_GOLD"
    ) -> str:
        lua = lq.build_patronize_great_person(individual_id, yield_type)
        lines = await self.conn.execute_write(lua)
        return await check_great_person(
            self.conn, _action_result(lines), individual_id, patronage=True
        )

    async def get_religion_status(self) -> lq.ReligionStatus:
        lines = await self._victory_query(lq.build_religion_status_query())
        report = lq.parse_religion_status_response(lines)
        if report.game_over is not None:
            self._last_game_over = report.game_over
        return report

    async def reject_great_person(self, individual_id: int) -> str:
        lua = lq.build_reject_great_person(individual_id)
        lines = await self.conn.execute_write(lua)
        return _action_result(lines)

    # ------------------------------------------------------------------
    # Trade route methods (InGame context)
    # ------------------------------------------------------------------

    async def get_trade_routes(self) -> lq.TradeRouteStatus:
        lua = lq.build_trade_routes_query()
        lines = await self.conn.execute_write(
            lua
        )  # InGame context (GetOutgoingRoutes is InGame-only)
        return lq.parse_trade_routes_response(lines)

    async def get_trade_destinations(
        self, unit_index: int
    ) -> list[lq.TradeDestination]:
        lua = lq.build_trade_destinations_query(unit_index)
        lines = await self.conn.execute_write(lua)
        return lq.parse_trade_destinations_response(lines)

    async def make_trade_route(
        self, unit_index: int, target_x: int, target_y: int
    ) -> str:
        lua = lq.build_make_trade_route(unit_index, target_x, target_y)
        lines = await self.conn.execute_write(lua)
        return await check_trader(self.conn, _action_result(lines), route=True)

    # ------------------------------------------------------------------
    # Great Person activation (InGame context)
    # ------------------------------------------------------------------

    async def activate_great_person(self, unit_index: int) -> str:
        lua = lq.build_activate_great_person(unit_index)
        lines = await self.conn.execute_write(lua)
        return await check_charge(self.conn, _action_result(lines))

    async def spread_religion(self, unit_index: int) -> str:
        lua = lq.build_spread_religion(unit_index)
        lines = await self.conn.execute_write(lua)
        return await check_charge(self.conn, _action_result(lines))

    # ------------------------------------------------------------------
    # Trader teleport (InGame context)
    # ------------------------------------------------------------------

    async def teleport_to_city(
        self, unit_index: int, target_x: int, target_y: int
    ) -> str:
        lua = lq.build_teleport_to_city(unit_index, target_x, target_y)
        lines = await self.conn.execute_write(lua)
        return await check_trader(self.conn, _action_result(lines), route=False)

    # ------------------------------------------------------------------
    # World Congress
    # ------------------------------------------------------------------

    async def get_world_congress(self) -> lq.WorldCongressStatus:
        return await world_congress.query(self)

    async def queue_wc_votes(
        self,
        votes: list[dict],
        *,
        allow_free_defaults: bool = False,
        proposal_votes: list[dict] | None = None,
        confirm_empty_legacy: bool = False,
        open_only: bool = False,
    ) -> str:
        return await world_congress.queue(
            self,
            votes,
            allow_free_defaults=allow_free_defaults,
            proposal_votes=proposal_votes,
            confirm_empty_legacy=confirm_empty_legacy,
            open_only=open_only,
        )

    # ------------------------------------------------------------------
    # City yield focus (InGame context)
    # ------------------------------------------------------------------

    async def set_city_focus(self, city_id: int, focus: str) -> str:
        lua = lq.build_set_yield_focus(city_id, focus)
        result = _action_result(await self.conn.execute_write(lua))
        receipt = re.fullmatch(r"FOCUS_REQUESTED\|(\d+)\|([A-Z]+)", result)
        if not receipt:
            return result
        target, key = receipt.groups()
        query = lq.build_city_yield_focus_query(int(target))

        def confirmed(rows: list[str]) -> bool:
            seen = set()
            for row in rows:
                parts = row.split("|")
                if (
                    len(parts) != 3
                    or parts[0] != "FOCUS"
                    or parts[1] in seen
                    or parts[2] not in {"neutral", "favored", "disfavored"}
                ):
                    return False
                seen.add(parts[1])
                if (parts[1] == "YIELD_" + key) != (parts[2] == "favored") or (
                    key == "DEFAULT" and parts[2] != "neutral"
                ):
                    return False
            return seen == {
                "YIELD_FOOD",
                "YIELD_PRODUCTION",
                "YIELD_GOLD",
                "YIELD_SCIENCE",
                "YIELD_CULTURE",
                "YIELD_FAITH",
            }

        rows = await observe(
            lambda: self.conn.execute_write(query),
            lambda r: not confirmed(r) and all(s.startswith("FOCUS|") for s in r),
        )
        if not confirmed(rows):
            return f"FOCUS_UNCONFIRMED|city_id={target}. Review get_cities. Do not repeat the command."
        return (
            "FOCUS_CLEARED|All priorities cleared"
            if key == "DEFAULT"
            else f"FOCUS_SET|YIELD_{key}|favored"
        )

    # ------------------------------------------------------------------
    # Notifications
    # ------------------------------------------------------------------

    async def get_notifications(self) -> list[lq.GameNotification]:
        lua = lq.build_notifications_query()
        lines = await self.conn.execute_write(lua)
        return lq.parse_notifications_response(lines)

    # ------------------------------------------------------------------
    # Snapshot-diff for turn event detection
    # ------------------------------------------------------------------

    async def _take_snapshot(
        self, overview: lq.GameOverview | None = None
    ) -> lq.TurnSnapshot:
        """Capture current game state for diffing."""
        if overview is None:
            ov_lines = await self.conn.execute_write(lq.build_overview_query())
            overview = lq.parse_overview_response(ov_lines)

        # Ranged attack checks in the unit query require the InGame context.
        units = await self.get_units()

        city_lines = await self.conn.execute_write(lq.build_cities_query())
        cities, _ = lq.parse_cities_response(city_lines)

        try:
            stk_lines = await self.conn.execute_write(lq.build_stockpile_query())
            stockpiles = lq.parse_stockpile_response(stk_lines)
        except Exception:
            log.debug("Stockpile query failed", exc_info=True)
            stockpiles = []

        return lq.TurnSnapshot(
            turn=overview.turn,
            units={u.unit_id: u for u in units},
            cities={
                c.city_id: lq.CitySnapshot(
                    city_id=c.city_id,
                    name=c.name,
                    population=c.population,
                    currently_building=c.currently_building,
                    food_surplus=c.food_surplus,
                    turns_to_grow=c.turns_to_grow,
                    loyalty=c.loyalty,
                    loyalty_per_turn=c.loyalty_per_turn,
                )
                for c in cities
            },
            current_research=overview.current_research,
            current_civic=overview.current_civic,
            stockpiles=stockpiles,
        )

    @staticmethod
    def _diff_snapshots(
        before: lq.TurnSnapshot, after: lq.TurnSnapshot
    ) -> list[lq.TurnEvent]:
        """Compare two snapshots and generate events."""
        events: list[lq.TurnEvent] = []

        # Auto-exploration moves between turns, without a move_unit response.
        known_villages = {
            (x, y)
            for unit in before.units.values()
            for x, y, _ in unit.nearby_goody_huts
        }
        for pos, alert in village_alerts(
            list(after.units.values()), zh=simplified_chinese()
        ).items():
            if pos not in known_villages:
                events.append(lq.TurnEvent(priority=1, category="unit", message=alert))

        # --- Unit events ---
        for uid, ub in before.units.items():
            if uid not in after.units:
                events.append(
                    lq.TurnEvent(
                        priority=1,
                        category="unit",
                        message=f"{ub.name} ({ub.unit_type}, id:{uid}) left the roster. Last seen at ({ub.x},{ub.y}). Check get_notifications for the cause.",
                    )
                )
            else:
                ua = after.units[uid]
                dmg = ub.health - ua.health
                if dmg > 0:
                    events.append(
                        lq.TurnEvent(
                            priority=2,
                            category="unit",
                            message=f"Your {ua.name} ({ua.unit_type}) took {dmg} damage! HP: {ua.health}/{ua.max_health} at ({ua.x},{ua.y}).",
                        )
                    )
                elif dmg < 0:
                    events.append(
                        lq.TurnEvent(
                            priority=3,
                            category="unit",
                            message=f"Your {ua.name} ({ua.unit_type}) healed {-dmg} HP. HP: {ua.health}/{ua.max_health}.",
                        )
                    )

        for uid, ua in after.units.items():
            if uid not in before.units:
                events.append(
                    lq.TurnEvent(
                        priority=3,
                        category="unit",
                        message=f"New unit: {ua.name} ({ua.unit_type}) at ({ua.x},{ua.y}).",
                    )
                )

        # --- City events ---
        for cid, cb in before.cities.items():
            if cid not in after.cities:
                events.append(
                    lq.TurnEvent(
                        priority=1,
                        category="city",
                        message=f"City {cb.name} is missing from the latest snapshot. Check get_cities and get_notifications.",
                    )
                )
            else:
                ca = after.cities[cid]
                if ca.population > cb.population:
                    events.append(
                        lq.TurnEvent(
                            priority=3,
                            category="city",
                            message=f"{ca.name} grew to population {ca.population}.",
                        )
                    )
                if (
                    cb.currently_building != "NONE"
                    and ca.currently_building != cb.currently_building
                ):
                    now = ca.currently_building
                    if now in ("NONE", "nothing"):
                        now = "nothing"
                    elif now == "CORRUPTED_QUEUE":
                        now = "nothing (queue invalidated — set new production)"
                    events.append(
                        lq.TurnEvent(
                            priority=2,
                            category="city",
                            message=f"{ca.name} finished building {cb.currently_building}. Now: {now}.",
                        )
                    )

        for cid, ca in after.cities.items():
            if cid not in before.cities:
                events.append(
                    lq.TurnEvent(
                        priority=2,
                        category="city",
                        message=f"New city founded: {ca.name}!",
                    )
                )

        # --- Research/civic events ---
        if (
            before.current_research != "None"
            and after.current_research != before.current_research
        ):
            events.append(
                lq.TurnEvent(
                    priority=2,
                    category="research",
                    message=f"Research complete: {before.current_research}! Now: {after.current_research}.",
                )
            )

        if (
            before.current_civic != "None"
            and after.current_civic != before.current_civic
        ):
            events.append(
                lq.TurnEvent(
                    priority=2,
                    category="civic",
                    message=f"Civic complete: {before.current_civic}! Now: {after.current_civic}.",
                )
            )

        # --- Stockpile events ---
        before_stk = {s.name: s for s in before.stockpiles}
        after_stk = {s.name: s for s in after.stockpiles}
        for name, sa in after_stk.items():
            sb = before_stk.get(name)
            if sb and sb.amount > 0 and sa.amount == 0:
                net = sa.per_turn - sa.demand + sa.imported
                events.append(
                    lq.TurnEvent(
                        priority=2,
                        category="resources",
                        message=f"DEPLETED: {name} stockpile hit 0 ({net:+d}/t) — units requiring {name} may be disbanded.",
                    )
                )

        events.sort(key=lambda e: e.priority)
        return events

    @staticmethod
    def _build_turn_report(
        turn_before: int,
        turn_after: int,
        events: list[lq.TurnEvent],
        notifications: list[lq.GameNotification],
        stockpiles: list[lq.ResourceStockpile] | None = None,
        score: int | None = None,
    ) -> str:
        """Format turn events and notifications into a scannable report."""
        header = f"Turn {turn_before} -> {turn_after}"
        if score is not None:
            header += f" | Score: {score}"
        lines = [header]

        if stockpiles:
            visible = [
                s for s in stockpiles if s.amount > 0 or s.per_turn > 0 or s.demand > 0
            ]
            if visible:
                parts = []
                for s in visible:
                    if s.cap <= 0:
                        # No stockpile economy before Gathering Storm
                        parts.append(f"{s.name} {s.amount}")
                        continue
                    net = s.per_turn - s.demand + s.imported
                    parts.append(f"{s.name} {s.amount}/{s.cap} ({net:+d}/t)")
                lines.append(f"Resources: {', '.join(parts)}")

        if events:
            lines.append("")
            lines.append("== Events ==")
            icons = {1: "!!!", 2: ">>", 3: "--"}
            for e in events:
                icon = icons.get(e.priority, "--")
                lines.append(f"  {icon} {e.message}")

        # Use the enriched is_action_required field from the parser
        action_required = [n for n in notifications if n.is_action_required]
        # Only show informational notifications from the last 2 turns — older ones
        # are stale (e.g. "Wonder Completed" from 3 turns ago) and clutter the report.
        recent_cutoff = (turn_after or 0) - 2
        info_notifs = [
            n
            for n in notifications
            if not n.is_action_required and n.turn >= recent_cutoff
        ]

        if action_required:
            lines.append("")
            lines.append("== Action Required ==")
            for n in action_required:
                hint = f"  -> Use: {n.resolution_hint}" if n.resolution_hint else ""
                lines.append(f"  * {n.message}{hint}")

        if info_notifs:
            lines.append("")
            lines.append("== Notifications ==")
            for n in info_notifs:
                lines.append(f"  - {n.message}")

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Turn management
    # ------------------------------------------------------------------

    def sync_turn(self, store: BindingStore, scope: SaveScope) -> None:
        """Restore only in a verified bound session, before any new order."""
        if self._turn_scope is not None and self._turn_scope != scope:
            raise BindingError("对局发生变化，已停止操作。")
        self._turn_store, self._turn_scope = store, scope
        receipt = store.pending_turn(scope)
        if receipt == self._turn_receipt:
            return
        self._turn_receipt = receipt
        self._pending_end_turn = receipt is not None
        self._pending_end_turn_from = receipt.turn if receipt else None
        self._turn_acknowledged = False
        self._unreported_advance = None
        self._last_snapshot = None

    def begin_turn_request(self, turn: int) -> None:
        """Pin the intent before dispatch, including cancellation during the write."""
        if self._turn_store is not None and self._turn_scope is not None:
            self._turn_receipt = self._turn_store.reserve_turn(self._turn_scope, turn)
        self._pending_end_turn = True
        self._pending_end_turn_from = turn
        self._turn_acknowledged = False

    def finish_turn_request(self) -> None:
        """Keep the receipt through reporting, including if the client disconnects."""
        if self._pending_end_turn or self._unreported_advance is not None:
            return
        if (
            self._turn_receipt is not None
            and self._turn_store is not None
            and self._turn_scope is not None
        ):
            self._turn_store.finish_turn(self._turn_scope, self._turn_receipt)
            self._turn_receipt = None

    async def end_turn(self, *, expected_turn: int | None = None) -> str:
        """End the turn with snapshot-diff event detection."""
        from civ_mcp.end_turn import execute_end_turn

        return await execute_end_turn(self, expected_turn=expected_turn)

    async def dismiss_popup(self) -> str:
        """Dismiss any blocking popup or UI overlay."""
        from civ_mcp.game_lifecycle import dismiss_popup

        return await dismiss_popup(self.conn)

    async def list_saves(self) -> str:
        """List available save files."""
        from civ_mcp.game_lifecycle import list_saves

        return await list_saves(self.conn)

    async def load_save(self, save_index: int) -> str:
        """Load a save file by index."""
        from civ_mcp.game_lifecycle import load_save

        result = await load_save(self.conn, save_index)
        if not result.startswith(("Error", "ERR", "FAILED")):
            self._record_save_load(f"index:{save_index}")
        return result

    async def load_game_save(self, save_name: str) -> str:
        """Load a save file by name (no list_saves prerequisite)."""
        from civ_mcp.game_lifecycle import load_game_save

        result = await load_game_save(self.conn, save_name)
        if not result.startswith(("Error", "ERR", "FAILED")):
            self._record_save_load(save_name)
        return result

    def _record_save_load(self, save_name: str) -> None:
        """Record a successful save load for scumming detection."""
        import time

        # Neither a named nor an indexed load may inherit a diplomacy wait.
        self._observed_turn = None
        self._crisis_preview = None
        self.artifact_review.clear()
        self._reviewed_offers.clear()
        self._attempted_replies.clear()
        self._unreported_advance = None
        self._pending_end_turn = False
        self._pending_end_turn_from = None
        self._end_turn_blocked = False
        self._last_snapshot = None
        self._last_game_over = None
        self._diary_written_turn = None
        ts = time.time()
        turn = self._high_water_turn
        self._save_load_history.append((ts, turn, save_name))
        # Keep bounded
        if len(self._save_load_history) > 50:
            self._save_load_history = self._save_load_history[-50:]

    async def execute_lua(self, code: str, context: str = "gamecore") -> str:
        """Escape hatch: run arbitrary Lua code."""
        from civ_mcp.game_lifecycle import execute_lua

        return await execute_lua(self.conn, code, context)


def _action_result(lines: list[str]) -> str:
    """Require an explicit, unambiguous receipt for a mutating operation."""
    receipts = [s for s in lines if s.startswith(("OK:", "ERR:"))]
    if len(receipts) != 1 or receipts[0] in {"OK:", "ERR:"}:
        return "Error: ACTION_UNCONFIRMED | No single action receipt. Check the game state before retrying."
    line = receipts[0]
    if line.startswith(lq.UNSUPPORTED_PREFIX):
        return f"Error: {line[len(lq.UNSUPPORTED_PREFIX) :]}"
    if line.startswith("ERR:"):
        return f"Error: {line[4:]}"
    return line[3:]
