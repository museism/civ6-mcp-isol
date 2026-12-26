"""Server-side narration — human-readable text formatting for LLM consumption.

All functions are pure: data in, string out. No side effects, no I/O.
"""

from __future__ import annotations

from civ_mcp import lua as lq
from civ_mcp.turn_panels import panel_guidance

_VICTORY_NAMES = {
    "VICTORY_TECHNOLOGY": ("Science", "科技"),
    "VICTORY_CONQUEST": ("Domination", "征服"),
    "VICTORY_CULTURE": ("Culture", "文化"),
    "VICTORY_RELIGIOUS": ("Religious", "宗教"),
    "VICTORY_DIPLOMATIC": ("Diplomatic", "外交"),
}


def narrate_game_over_zh(status: lq.GameOverStatus) -> str:
    kind = status.victory_type
    if kind in _VICTORY_NAMES:
        outcome = _VICTORY_NAMES[kind][1] + "胜利"
    else:
        outcome = {
            "VICTORY_SCORE": "分数胜利",
            "Elimination": "我方已被淘汰",
            "TurnLimit": "已达到回合上限",
            "Unknown": "胜利方式未知",
        }.get(kind, kind)
    if not status.is_defeat:
        return f"*** 游戏结束，我方获胜 ***\n{outcome}"
    winner = status.winner_name
    if winner and winner != "Unknown":
        if status.winner_leader and status.winner_leader != "Unknown":
            winner += f"（{status.winner_leader}）"
        outcome = f"{winner}获胜，{outcome}"
    return f"*** 游戏结束，我方战败 ***\n{outcome}。无法继续操作。"


def narrate_result(status: lq.GameOverStatus, *, zh: bool = False) -> str:
    """Only describe a result read from the game. Preserve protocol markers."""
    if zh:
        return (
            "GAME OVER — "
            + ("DEFEAT" if status.is_defeat else "VICTORY")
            + "\n"
            + narrate_game_over_zh(status)
        )
    if status.victory_type == "Elimination":
        return "GAME OVER — DEFEAT. Your civilization was eliminated."
    kind = _VICTORY_NAMES.get(status.victory_type, ("", ""))[0]
    if status.victory_type == "VICTORY_SCORE":
        kind = "Score"
    victory = f"a {kind} victory" if kind else "the game (victory type unavailable)"
    if status.is_defeat:
        winner = (
            status.winner_name
            if status.winner_name and status.winner_name != "Unknown"
            else "Another team"
        )
        if status.winner_leader and status.winner_leader != "Unknown":
            winner = f"{status.winner_leader} of {winner}"
        return f"GAME OVER — DEFEAT. {winner} won {victory}. No further orders."
    return f"GAME OVER — VICTORY! You won {victory}."


def narrate_overview(ov: lq.GameOverview, *, zh: bool = False) -> str:
    """Localize the summary labels, keeping names as returned by the game."""
    turn = f"{ov.turn}/{ov.max_turns}" if ov.max_turns else str(ov.turn)
    if zh:
        header = f"回合 {turn} | {ov.civ_name}（{ov.leader_name}） | 得分 {ov.score}"
        gold = f"金币 {ov.gold:.0f}（每回合 {ov.gold_per_turn:+.0f}）"
        research = "未选择" if ov.current_research == "None" else ov.current_research
        civic = "未选择" if ov.current_civic == "None" else ov.current_civic
        progress = f"科技 {research} | 市政 {civic}"
        empire = (
            f"城市 {ov.num_cities} | 人口 {ov.total_population} | 单位 {ov.num_units}"
        )
    else:
        header = f"Turn {turn} | {ov.civ_name} ({ov.leader_name}) | Score: {ov.score}"
        gold = f"Gold: {ov.gold:.0f} ({ov.gold_per_turn:+.0f}/turn)"
        progress = f"Research: {ov.current_research} | Civic: {ov.current_civic}"
        empire = f"Cities: {ov.num_cities} | Population: {ov.total_population} | Units: {ov.num_units}"
    if ov.difficulty:
        header += f" | 难度 {ov.difficulty}" if zh else f" | {ov.difficulty}"
    if ov.game_speed_name:
        header += (
            f" | 速度 {ov.game_speed_name}" if zh else f" | {ov.game_speed_name} speed"
        )
        if ov.speed_cost_multiplier != 100:
            cost = f"{ov.speed_cost_multiplier}%"
            header += f"（成本 {cost}）" if zh else f" ({cost} costs)"
    if ov.gold_income > 0 or ov.total_maintenance > 0:
        gold += (
            f" | 收入 {ov.gold_income:.0f} | 维护费 -{ov.total_maintenance:.0f}（其中单位 {ov.unit_maintenance}）"
            if zh
            else f" | Income: {ov.gold_income:.0f} | Maintenance: -{ov.total_maintenance:.0f} (units: {ov.unit_maintenance})"
        )
    gold += (
        f" | 科技值 {ov.science_yield:.1f} | 文化值 {ov.culture_yield:.1f}"
        f" | 信仰值 {ov.faith:.0f} | 外交支持 {ov.diplomatic_favor}（每回合 {ov.favor_per_turn:+d}）"
        if zh
        else f" | Science: {ov.science_yield:.1f} | Culture: {ov.culture_yield:.1f}"
        f" | Faith: {ov.faith:.0f} | Favor: {ov.diplomatic_favor} ({ov.favor_per_turn:+d}/turn)"
    )
    sep = "、" if zh else ", "
    if ov.unit_breakdown:
        units = sorted(ov.unit_breakdown.items(), key=lambda x: x[1], reverse=True)
        empire += " — " + sep.join(
            f"{name} ×{count}" if zh else f"{count} {name}" for name, count in units
        )
    lines = [header, gold, progress, empire]
    if ov.visible_panel and ov.core_turn == ov.turn:
        status = f"PANEL|{ov.visible_panel}"
        lines.insert(1, f"{status} | {panel_guidance(status, zh=zh)}")
    elif ov.natural_wonder_visible:
        lines.insert(
            1,
            "发现自然奇观的弹窗仍在显示。调用 dismiss_popup 关闭并核对回合，不要重复提交。"
            if zh
            else "Natural wonder discovery is on screen. Use dismiss_popup and verify the turn before continuing.",
        )
    elif ov.natural_disaster_visible:
        lines.insert(
            1,
            "NATURAL_DISASTER_VISIBLE | 自然灾害报告仍在显示。调用一次 dismiss_popup，再核对回合。不要重复提交结算。"
            if zh
            else "NATURAL_DISASTER_VISIBLE | A disaster report is on screen. Use dismiss_popup once and check the turn. Do not resubmit.",
        )
    if ov.core_turn is not None and ov.core_turn != ov.turn:
        guidance = (
            "界面与引擎尚未同步，以下是界面读数。暂停单位指令，不要跳过单位或结束回合。"
            "检查一次 dismiss_popup 后再核对回合。若仍不一致，请用户确认当前画面。"
            if zh
            else "The UI and simulation disagree. Values below are from the UI. "
            "Do not issue orders, skip units or end the turn. Check dismiss_popup once, "
            "then verify the turn. If still inconsistent, ask the player to check the screen."
        )
        lines.insert(
            0, f"TURN_CHANGED | InGame={ov.turn}, GameCore={ov.core_turn} | {guidance}"
        )
    if ov.total_land > 0:
        pct = ov.explored_land * 100 // ov.total_land
        lines.append(
            f"已探索陆地 {pct}%（{ov.explored_land}/{ov.total_land} 格）"
            if zh
            else f"Explored: {pct}% of land ({ov.explored_land}/{ov.total_land} tiles)"
        )
    if ov.religions_max > 0:
        if ov.our_religion:
            lines.append(
                f"宗教 {ov.our_religion}（已创立 {ov.religions_founded}/{ov.religions_max} 个宗教）"
                if zh
                else f"Religion: {ov.our_religion} ({ov.religions_founded}/{ov.religions_max} slots)"
            )
        elif ov.religions_founded >= ov.religions_max:
            others = sep.join(
                f"{r.civ_name}的{r.religion_name}"
                if zh
                else f"{r.civ_name}: {r.religion_name}"
                for r in (ov.founded_religions or [])
            )
            if zh:
                detail = f"（{others}）" if others else ""
                lines.append(f"未创立宗教，{ov.religions_max} 个名额已满{detail}")
            else:
                lines.append(
                    f"Religion: NONE — all {ov.religions_max} slots filled ({others})"
                )
        else:
            remaining = ov.religions_max - ov.religions_founded
            lines.append(
                f"尚未创立宗教，剩余名额 {remaining}/{ov.religions_max}，需要大预言家"
                if zh
                else f"Religion: none yet ({remaining}/{ov.religions_max} slots remaining — Great Prophet needed)"
            )
    if ov.enabled_victories:
        vname_map = {k: cn if zh else en for k, (en, cn) in _VICTORY_NAMES.items()}
        enabled = sep.join(
            name for v, name in vname_map.items() if v in ov.enabled_victories
        )
        disabled = sep.join(
            name for v, name in vname_map.items() if v not in ov.enabled_victories
        )
        victory = f"胜利方式 {enabled}" if zh else f"Victory: {enabled} only"
        if disabled:
            victory += f"（已禁用 {disabled}）" if zh else f" (disabled: {disabled})"
        lines.append(victory)
    if ov.era_name:
        score_status = ""
        if ov.era_score >= ov.era_golden_threshold:
            score_status = "，已达到黄金时代门槛" if zh else " -> GOLDEN AGE"
        elif ov.era_score < ov.era_dark_threshold:
            deficit = ov.era_dark_threshold - ov.era_score
            score_status = (
                f"，还需 {deficit} 分才能避免黑暗时代"
                if zh
                else f" !! {deficit} short of avoiding Dark Age"
            )
        lines.append(
            f"时代 {ov.era_name} | 时代得分 {ov.era_score}（普通 {ov.era_dark_threshold}，黄金 {ov.era_golden_threshold}）{score_status}"
            if zh
            else f"Era: {ov.era_name} | Score: {ov.era_score} (Dark: {ov.era_dark_threshold}, Golden: {ov.era_golden_threshold}){score_status}"
        )
    if ov.rankings:
        all_scores = [(ov.civ_name, ov.score)] + [
            (r.civ_name, r.score) for r in ov.rankings
        ]
        all_scores.sort(key=lambda x: x[1], reverse=True)
        rank_strs = [f"{name} {score}" for name, score in all_scores]
        lines.append(("得分排名 " if zh else "Rankings: ") + " > ".join(rank_strs))
    return "\n".join(lines)


_RANK_NAMES = {1: "Recruit", 2: "Agent", 3: "Special Agent", 4: "Senior Agent"}


def narrate_spies(spies: list[lq.SpyInfo]) -> str:
    if not spies:
        return "No spies available yet."
    lines = [f"Spies ({len(spies)}):"]
    for s in spies:
        rank_name = _RANK_NAMES.get(s.rank, f"Rank {s.rank}")
        loc = f"({s.x},{s.y})"
        if s.city_name != "none":
            owner_tag = " [own]" if s.city_owner == 0 else ""
            loc = f"{s.city_name}{owner_tag} ({s.x},{s.y})"
        ops = ", ".join(s.available_ops) if s.available_ops else "none"
        mission_tag = (
            f" | mission: {s.current_mission}" if s.current_mission != "none" else ""
        )
        escape_tag = " ** [ESCAPING — needs escape route] **" if s.is_escaping else ""
        lines.append(
            f"  id:{s.unit_id} [{rank_name}] {s.name} — at {loc} | moves:{s.moves:g}"
            f" | xp:{s.xp}{mission_tag} | ops: {ops}{escape_tag}"
        )
    lines.append("")
    lines.append("Actions:")
    lines.append(
        "  Travel: spy_action(unit_id, action='travel', target_x, target_y)"
        " — send spy to own city or city-state"
    )
    lines.append(
        "  Mission: spy_action(unit_id, action=MISSION_TYPE, target_x, target_y)"
        " — spy must already be in target city"
    )
    lines.append(
        "  Mission types: COUNTERSPY, GAIN_SOURCES, SIPHON_FUNDS, STEAL_TECH_BOOST,"
        " SABOTAGE_PRODUCTION, GREAT_WORK_HEIST, RECRUIT_PARTISANS,"
        " NEUTRALIZE_GOVERNOR, FABRICATE_SCANDAL"
    )
    return "\n".join(lines)


def village_alerts(
    units: list[lq.UnitInfo], *, zh: bool = False
) -> dict[tuple[int, int], str]:
    """One alert per visible village, shared by unit lists and turn changes."""
    alerts = {}
    villages: dict[tuple[int, int], list[tuple[int, lq.UnitInfo]]] = {}
    for u in units:
        for x, y, distance in u.nearby_goody_huts:
            villages.setdefault((x, y), []).append((distance, u))
    for (x, y), nearby in sorted(villages.items()):
        # A scout is a useful candidate, but the distance is not a path cost.
        distance, unit = min(
            nearby,
            key=lambda pair: (
                pair[1].unit_type != "UNIT_SCOUT",
                pair[0],
                pair[1].unit_id,
            ),
        )
        who = f"{unit.name} #{unit.unit_id} ({unit.x},{unit.y})"
        alerts[x, y] = (
            f"**部落村庄 ({x},{y})** · {who} 距离 {distance} 格，检查路线安全后可进入领取奖励。"
            if zh
            else f"**Tribal Village ({x},{y})** · {who} is {distance} hexes away. Check safety before entering for the reward."
        )
    return alerts


def narrate_units(
    units: list[lq.UnitInfo],
    threats: list[lq.ThreatInfo] | None = None,
    trade_status: lq.TradeRouteStatus | None = None,
    *,
    zh: bool = False,
) -> str:
    if not units:
        return "No units."
    # Build trader route lookup: unit_id -> TraderInfo
    trader_routes: dict[int, lq.TraderInfo] = {}
    if trade_status:
        for t in trade_status.traders:
            if t.on_route:
                trader_routes[t.unit_id] = t
    lines = [f"{len(units)} units:"]
    lines.extend("  " + alert for alert in village_alerts(units, zh=zh).values())
    for u in units:
        strength = ""
        if u.combat_strength > 0:
            strength = f" CS:{u.combat_strength}"
            if u.ranged_strength > 0:
                strength += f" RS:{u.ranged_strength}"
        status = ""
        if u.health < u.max_health:
            status = f" [HP: {u.health}/{u.max_health}]"
        if u.moves_remaining < 0.01:
            status += " (no moves)"
        elif u.ready_to_move is True and not u.queued_destination:
            status += " [READY]"
        elif u.ready_to_move is False:
            status += " [not ready]"
        if u.activity and u.activity != "AWAKE":
            status += f" [activity={u.activity}]"
        if u.fortify_turns is not None and (
            u.fortify_turns > 0 or u.activity == "SENTRY"
        ):
            status += f" [fortify_turns={u.fortify_turns}]"
        if u.activity == "SENTRY" and u.ready_to_move is False:
            status += " [无需新指令]" if zh else " [no new order needed]"
        if u.can_excavate:
            status += " [可发掘 excavate]" if zh else " [can excavate]"
        if u.embarked:
            status += " [已登船]" if zh else " [embarked]"
        if (
            u.stationary_actions is not None
            and not u.queued_destination
            and u.ready_to_move is not False
        ):
            options = ", ".join(u.stationary_actions) or ("无" if zh else "none")
            status += f" [可原地执行 {options}]" if zh else f" [in place: {options}]"
        if u.queued_destination:
            status += f" [ROUTE_QUEUED → ({u.queued_destination})]"
        elif u.route_verified and (u.from_simulation or u.ready_to_move is True):
            status += (
                " [QUEUE_EMPTY 队列已核实为空"
                if zh
                else " [QUEUE_EMPTY queue verified empty"
            )
            status += f" {u.queue_evidence}]" if u.queue_evidence else "]"
        elif not u.route_verified and (
            u.from_simulation or u.ready_to_move is True or u.queue_evidence
        ):
            status += (
                " [QUEUE_UNKNOWN 队列未确认，勿覆盖"
                if zh
                else " [QUEUE_UNKNOWN, preserve existing orders"
            )
            status += f" {u.queue_evidence}]" if u.queue_evidence else "]"
        if u.from_simulation and not (u.route_verified and u.ready_to_move is not None):
            status += (
                " [已按模拟层更新，界面仍在同步]"
                if zh
                else " [GameCore position, HP and moves, UI catching up]"
            )
        # Annotate traders on active routes
        route_flag = ""
        if u.unit_id in trader_routes:
            tr = trader_routes[u.unit_id]
            route_type = "Domestic" if tr.is_domestic else "International"
            route_flag = (
                f" [ON ROUTE: {tr.route_origin} -> {tr.route_dest} ({route_type})]"
            )
        charges = f" charges:{u.build_charges}" if u.build_charges > 0 else ""
        religion_flag = ""
        if u.religion:
            short = u.religion.replace("RELIGION_", "")
            religion_flag = f" [{short}]"
        promo_flag = " **NEEDS PROMOTION**" if u.needs_promotion else ""
        upgrade_flag = ""
        if u.can_upgrade:
            upgrade_flag = f" **CAN UPGRADE to {u.upgrade_target} ({u.upgrade_cost}g)**"
        moves_disp = f"{u.moves_remaining:g}/{u.max_moves:g}"
        lines.append(
            f"  {u.name} ({u.unit_type}) at ({u.x},{u.y}) —{strength} "
            f"moves {moves_disp}{charges}{religion_flag}{status}{route_flag}{promo_flag}{upgrade_flag} "
            f"[id:{u.unit_id}, idx:{u.unit_index}]"
        )
        if u.targets:
            mode = f" [{u.attack_mode}]" if u.attack_mode else ""
            for t in u.targets:
                lines.append(f"    >> CAN ATTACK: {t}{mode}")
        if u.valid_improvements:
            lines.append(f"    >> Can build: {', '.join(u.valid_improvements)}")
    if threats:
        lines.append("")
        lines.append(f"Nearby threats ({len(threats)}):")
        # Group threats by owner
        from collections import defaultdict

        by_owner: dict[int, list[lq.ThreatInfo]] = defaultdict(list)
        for t in threats:
            by_owner[t.owner_id].append(t)
        # Sort: at-war/barbarian owners first, then by unit count
        for owner_id in sorted(
            by_owner.keys(),
            key=lambda oid: (0 if oid == 63 else 1, -len(by_owner[oid])),
        ):
            owner_threats = by_owner[owner_id]
            owner_name = owner_threats[0].owner_name
            if owner_id == 63:
                label = f"Barbarian ({len(owner_threats)} unit{'s' if len(owner_threats) != 1 else ''}):"
            else:
                cs_tag = " (city-state)" if owner_threats[0].is_city_state else ""
                label = f"{owner_name}{cs_tag} ({len(owner_threats)} unit{'s' if len(owner_threats) != 1 else ''}):"
            lines.append(f"  {label}")
            for t in sorted(owner_threats, key=lambda t: t.distance):
                rs_str = f" RS:{t.ranged_strength}" if t.ranged_strength > 0 else ""
                lines.append(
                    f"    {t.unit_type} at ({t.x},{t.y}) — CS:{t.combat_strength}{rs_str} "
                    f"HP:{t.hp}/{t.max_hp} ({t.distance} tiles away) [owner:{t.owner_id}, id:{t.unit_id}]"
                )
    return "\n".join(lines)


def narrate_builder_tasks(
    tasks: list[lq.BuilderTask], builders: list[lq.BuilderInfo]
) -> str:
    if not builders:
        return "No builders with charges available."
    idle = [b for b in builders if b.idle]
    lines = [f"=== BUILDER TASKS ({len(tasks)} tasks, {len(idle)} idle builders) ==="]
    if not tasks:
        lines.append("")
        lines.append("No tiles need improvement in your territory.")
        lines.append("")
        _append_builder_list(lines, builders)
        return "\n".join(lines)

    # Group by priority
    by_priority: dict[str, list[lq.BuilderTask]] = {
        "urgent": [],
        "high": [],
        "normal": [],
    }
    for t in tasks:
        by_priority.setdefault(t.priority, []).append(t)

    for pri, label in [("urgent", "URGENT"), ("high", "HIGH"), ("normal", "NORMAL")]:
        group = by_priority.get(pri, [])
        if not group:
            continue
        lines.append("")
        lines.append(f"{label}:")
        # Sort by distance so nearest tasks come first
        for t in sorted(group, key=lambda t: t.distance):
            if t.resource_class == "pillaged":
                action = f"repair {t.resource}"
            else:
                imp_label = t.improvement.replace("IMPROVEMENT_", "")
                suffix = ""
                if t.resource_class == "luxury":
                    suffix = "+"
                elif t.resource_class == "strategic":
                    suffix = "*"
                res_prefix = f"{t.resource}{suffix} — " if t.resource else ""
                action = f"{res_prefix}build {imp_label}"

            builder_str = ""
            if t.nearest_builder_id >= 0:
                builder_str = f" — nearest builder id:{t.nearest_builder_id}, {t.distance} tile{'s' if t.distance != 1 else ''}"
            lines.append(
                f"  ({t.x},{t.y}): {action} [city: {t.city_name}]{builder_str}"
            )

    lines.append("")
    _append_builder_list(lines, builders)
    return "\n".join(lines)


def _append_builder_list(lines: list[str], builders: list[lq.BuilderInfo]) -> None:
    idle = [b for b in builders if b.idle]
    busy = [b for b in builders if not b.idle]
    lines.append(f"IDLE BUILDERS ({len(idle)}):")
    for b in idle:
        lines.append(
            f"  id:{b.unit_id} at ({b.x},{b.y}) — {b.charges} charges, {b.moves:g} moves"
        )
    if busy:
        lines.append(f"OTHER BUILDERS ({len(busy)}):")
        for b in busy:
            if b.route and b.route != "NONE":
                status = f"ROUTE_QUEUED → ({b.route})"
            elif b.moves <= 0:
                status = "no moves"
            elif b.ready_to_move is False:
                status = "not ready"
            else:
                status = "orders unverified, preserve route"
            lines.append(
                f"  id:{b.unit_id} at ({b.x},{b.y}) — {b.charges} charges, {b.moves:g} moves [{status}]"
            )


def narrate_cities(
    cities: list[lq.CityInfo], distances: list[str] | None = None
) -> str:
    if not cities:
        return "No cities."
    lines = [f"{len(cities)} cities:"]
    for c in cities:
        building = (
            c.currently_building
            if c.currently_building not in ("NONE", "nothing")
            else "nothing"
        )
        prod_str = f"Building: {building}"
        if building != "nothing" and c.production_turns_left > 0:
            prod_str += f" ({c.production_turns_left} turns)"
        defense = ""
        if c.yield_focus:
            prod_str += f" | Focus {c.yield_focus}"
        if c.wall_max_hp > 0:
            defense = (
                f" | Walls {c.wall_hp}/{c.wall_max_hp}"
                f" Garrison {c.garrison_hp}/{c.garrison_max_hp}"
                f" Def:{c.defense_strength}"
            )
        elif c.garrison_max_hp > 0:
            defense = (
                f" | HP:{c.garrison_hp}/{c.garrison_max_hp} Def:{c.defense_strength}"
            )
        elif c.defense_strength > 0:
            defense = f" | Def:{c.defense_strength}"
        garrison_str = (
            c.garrison_unit.replace("UNIT_", "") if c.garrison_unit else "none"
        )
        if defense:
            defense += f" Gar:{garrison_str}"
        else:
            defense = f" | Gar:{garrison_str}"
        loyalty_str = ""
        if c.loyalty_per_turn < 0 or c.loyalty < 75:
            flip_info = (
                f", flips in {c.turns_to_loyalty_flip} turns"
                if c.turns_to_loyalty_flip > 0
                else ""
            )
            loyalty_str = f" | !! Loyalty: {c.loyalty:.0f}/{c.loyalty_max:.0f} ({c.loyalty_per_turn:+.1f}/turn{flip_info})"
        # Growth display: show surplus and progress, not just turns
        if c.turns_to_grow <= 0 or c.food_surplus <= 0:
            growth_str = f"STAGNANT ({c.food_surplus:+.1f} food/t)"
        elif c.turns_to_grow <= 5:
            growth_str = f"{c.food_stored:.0f}/{c.growth_threshold} food ({c.turns_to_grow}t, {c.food_surplus:+.1f}/t)"
        else:
            growth_str = f"{c.food_stored:.0f}/{c.growth_threshold} food ({c.turns_to_grow}t, {c.food_surplus:+.1f}/t)"
        lines.append(
            f"  {c.name} (pop {c.population}) at ({c.x},{c.y}) — "
            f"Food {c.food:.0f} Prod {c.production:.0f} Gold {c.gold:.0f} "
            f"Sci {c.science:.0f} Cul {c.culture:.0f} | "
            f"Housing {c.housing:.0f} Amenities {c.amenities} | "
            f"Growth: {growth_str} | {prod_str}{defense}{loyalty_str} "
            f"[id:{c.city_id}]"
        )
        # Growth warnings
        if c.food_surplus < 0:
            lines.append(
                f"    !! STARVING: {c.food_surplus:+.1f} food/t — city will lose population!"
            )
        elif c.food_surplus == 0 and c.turns_to_grow <= 0:
            lines.append(
                "    !! STAGNANT: 0 food surplus — needs farm, granary, or trade route"
            )
        elif c.turns_to_grow > 15:
            lines.append(
                f"    !! SLOW GROWTH: {c.turns_to_grow} turns to next pop — needs farm, granary, or trade route"
            )
        if c.currently_building == "CORRUPTED_QUEUE":
            lines.append(
                "    !! QUEUE EMPTY (stale entry cleared) — set new production with set_city_production"
            )
        for t in c.attack_targets:
            lines.append(f"    >> CAN ATTACK: {t}")
        for t in c.district_targets:
            lines.append(
                f'    >> CITY DISTRICT (city_action action="district_attack"): {t}'
            )
        if c.districts:
            dist_strs = []
            for d in c.districts:
                dtype, coords = d.split("@")
                short = dtype.replace("DISTRICT_", "")
                dist_strs.append(f"{short}({coords})")
            lines.append(f"    Districts: {' '.join(dist_strs)}")
        if c.buildings:
            lines.append(f"    Buildings: {', '.join(c.buildings)}")
        if c.pillaged_districts or c.pillaged_buildings:
            pill_names = [d.replace("DISTRICT_", "") for d in c.pillaged_districts]
            pill_bldgs = [b.replace("BUILDING_", "") for b in c.pillaged_buildings]
            all_pillaged = pill_names + pill_bldgs
            lines.append(
                f"    !! PILLAGED: {', '.join(all_pillaged)}"
                " (repair via set_city_production)"
            )
        if c.pillaged_improvements:
            pill_imps = [p.split("@")[0] for p in c.pillaged_improvements]
            lines.append(
                f"    !! PILLAGED TILES: {', '.join(pill_imps)} (send builder to repair)"
            )
        if c.unimproved_resources:
            res_names = [r.split("@")[0] for r in c.unimproved_resources]
            lines.append(f"    Needs builder: {', '.join(res_names)} (unimproved)")
    if distances:
        lines.append("")
        lines.append("City Distances:")
        for d in distances:
            lines.append(f"  {d}")
    return "\n".join(lines)


def narrate_pathing_estimate(est: lq.PathingEstimate) -> str:
    if est.turns == -4:
        reason = est.blocked_by or "UNAVAILABLE"
        return f"MOVE_NOT_AVAILABLE | {reason}. A path exists, but the destination failed the command check. No order sent."
    if est.turns == -2:
        return "Unit has no moves remaining this turn."
    if est.turns == -3:
        return "PATH_UNCONFIRMED | The game returned no usable route data."
    if est.turns < 0:
        return "NO_PATH | The game found no route to this destination. Cause unknown."
    if not est.total_tiles:
        return "ALREADY_AT | Unit is on the destination tile."
    if est.turns == 0:
        return f"Reachable this turn ({est.total_tiles} tiles)."
    now = est.reachable_this_turn
    waypoint = est.waypoints[now - 1] if now and len(est.waypoints) >= now else "none"
    if not now and est.native:
        return f"NO_STEP_THIS_TURN | First step lies on a later turn, {est.total_tiles} tiles. No move available on this route this turn."
    if not now:
        return "PATH_UNCONFIRMED | No confirmed first step this turn."
    source = "Native path" if est.native else "Estimated path"
    return (
        f"{source} | {est.turns} additional turn(s), {est.total_tiles} tiles. "
        f"{now} reachable this turn, last reachable={waypoint}."
    )


def narrate_combat_estimate(est: lq.CombatEstimate) -> str:
    if est.native_mode:
        return (
            f"Pre-combat preview ({est.native_mode}, estimated HP loss only) | "
            f"{est.attacker_type} CS:{est.attacker_cs} ~{est.est_damage_to_attacker}/{est.attacker_hp}, "
            f"{est.defender_type} CS:{est.defender_cs} ~{est.est_damage_to_defender}/{est.defender_hp}"
        )
    atk_type = "Ranged" if est.is_ranged else "Melee"
    mods_str = ", ".join(est.modifiers) if est.modifiers else "none"
    lines = [
        f"Combat Estimate ({atk_type}):",
        f"  {est.attacker_type} (CS:{est.attacker_cs}, HP:{est.attacker_hp}) vs "
        f"{est.defender_type} (CS:{est.defender_cs}, HP:{est.defender_hp})",
        f"  Modifiers: {mods_str}",
        f"  Est damage to defender: ~{est.est_damage_to_defender}",
    ]
    if not est.is_ranged:
        lines.append(f"  Est damage to attacker: ~{est.est_damage_to_attacker}")
    if est.est_damage_to_defender >= est.defender_hp:
        lines.append("  -> LIKELY KILL")
    elif not est.is_ranged and est.est_damage_to_attacker >= est.attacker_hp:
        lines.append("  -> WARNING: attacker likely dies!")
    return "\n".join(lines)


def narrate_city_production(
    options: list[lq.ProductionOption], *, zh: bool = False
) -> str:
    if not options:
        return (
            "没有可用的生产或购买选项。"
            if zh
            else "No production or purchase options available."
        )

    def price(currency: str, cost: int, state: str) -> str:
        label = (
            {
                "AVAILABLE": "可购买",
                "BLOCKED": "暂不可购",
                "UNAFFORDABLE": "余额不足或当前无法支付",
            }.get(state, state)
            if zh
            else state
        )
        return f"{currency} {cost} {label}".rstrip()

    def display(o: lq.ProductionOption) -> str:
        items = []
        tag = " [REPAIR]" if o.is_repair else ""
        if o.is_repair and o.repair_x is not None:
            tag += f" ({o.repair_x},{o.repair_y})"
        if o.purchase_only:
            tag += " [PURCHASE_ONLY 仅限购买]" if zh else " [PURCHASE_ONLY]"
        else:
            items.append(f"生产力 {o.cost}" if zh else f"cost {o.cost}")
            if o.turns > 0:
                items.append(f"{o.turns} 回合" if zh else f"{o.turns} turns")
        if o.gold_cost >= 0:
            items.append(price("YIELD_GOLD", o.gold_cost, o.gold_state))
        if o.faith_cost >= 0:
            items.append(price("YIELD_FAITH", o.faith_cost, o.faith_state))
        return f"  {o.item_name}{tag} ({', '.join(items)})"

    lines = []
    for key, en, cn in [
        ("UNIT", "Units", "单位"),
        ("BUILDING", "Buildings", "建筑"),
        ("DISTRICT", "Districts", "区域"),
        ("PROJECT", "Projects", "项目"),
        ("REPAIR", "Repairs", "修复"),
    ]:
        section = [
            display(o)
            for o in options
            if ("REPAIR" if o.is_repair else o.category) == key
        ]
        if section:
            lines.append(f"== {cn if zh else en} ==")
            lines.extend(section)
    return "\n".join(lines)


def narrate_map(tiles: list[lq.TileInfo], *, zh: bool = False) -> str:
    if not tiles:
        return "没有地块。" if zh else "No tiles."
    lines = [
        f"共 {len(tiles)} 格，按从北到南排列（Y 增大向北，X 增大向东，奇数行向东偏半格）"
        if zh
        else f"{len(tiles)} tiles: north to south (+Y north, +X east, odd rows offset half a tile east)"
    ]
    for t in sorted(tiles, key=lambda tile: (-tile.y, tile.x)):
        parts = [t.terrain.replace("TERRAIN_", "")]
        if t.is_hills:
            parts.append("Hills")
        if t.feature:
            parts.append(t.feature.replace("FEATURE_", ""))
        if t.resource:
            res_label = t.resource.replace("RESOURCE_", "")
            if t.resource_class == "strategic":
                res_label += "*"
            elif t.resource_class == "luxury":
                res_label += "+"
            parts.append(f"[{res_label}]")
        if t.is_river:
            parts.append("River")
        if t.is_coastal:
            parts.append("Coast")
        if t.is_fresh_water and not t.is_river:
            # Fresh water from lake/oasis (river already implies fresh water)
            parts.append("FreshWater")
        if t.improvement == "IMPROVEMENT_GOODY_HUT":
            parts.append(
                "**[部落村庄 · 进入可获奖励]**"
                if zh
                else "**[Tribal Village · GOODY_HUT]**"
            )
        elif t.improvement:
            imp_label = t.improvement.replace("IMPROVEMENT_", "")
            if t.is_pillaged:
                imp_label += " PILLAGED"
            parts.append(f"({imp_label})")
        if t.route_type >= 0:
            route_name = "Railroad" if t.route_type == 4 else "Road"
            parts.append(f"({route_name})")
        if t.district:
            parts.append(f"[{t.district.replace('DISTRICT_', '')}]")
        if t.yields:
            f, p, g = t.yields[0], t.yields[1], t.yields[2]
            yield_str = f"F:{f} P:{p}"
            if g > 0:
                yield_str += f" G:{g}"
            # Include science/culture/faith only if non-zero
            for label, val in [
                ("S", t.yields[3]),
                ("C", t.yields[4]),
                ("Fa", t.yields[5]),
            ]:
                if val > 0:
                    yield_str += f" {label}:{val}"
            parts.append(f"{{{yield_str}}}")
        if t.owner_id < 0:
            owner = ""
        elif t.owner_name:
            label = t.owner_name.replace(":CS", " [City-State]")
            owner = f" (owned by {label})"
        else:
            owner = f" (owned by player {t.owner_id})"
        vis_tag = ""
        if t.visibility == "revealed":
            vis_tag = " [fog]"
        unit_str = ""
        if t.units:
            unit_str = f" **[{', '.join(t.units)}]**"
        own_str = ""
        if t.own_units:
            own_str = f" [my: {', '.join(t.own_units)}]"
        mv_str = ""
        if t.movement_cost > 1:
            mv_str = f" [mv:{t.movement_cost}]"
        lines.append(
            f"  ({t.x},{t.y}): {' '.join(parts)}{owner}{vis_tag}{mv_str}{own_str}{unit_str}"
        )
    return "\n".join(lines)


def narrate_strategic_map(data: lq.StrategicMapData, *, zh: bool = False) -> str:
    dir_names = lq.HEX_DIRECTIONS
    if zh:
        labels = {
            "NE": "东北",
            "E": "东",
            "SE": "东南",
            "SW": "西南",
            "W": "西",
            "NW": "西北",
        }
        dir_names = tuple(labels[d] for d in dir_names)
    lines = ["=== 战略地图（Y 增大向北）===" if zh else "=== STRATEGIC MAP ===", ""]

    # Fog boundaries
    lines.append(
        "各方向距首个未探索地块的格数（最多查看 15 格，抵达地图边缘即停止）"
        if zh
        else "FOG BOUNDARIES (steps to first unexplored tile, up to 15 or the map edge):"
    )
    for fb in data.fog_boundaries:
        dir_strs = []
        explore_dirs = []
        for i, d in enumerate(fb.fog_distances):
            label = dir_names[i] if i < len(dir_names) else f"D{i}"
            if d == -1:
                dir_strs.append(f"{label}已探索" if zh else f"{label}:clear")
            else:
                dir_strs.append(f"{label} {d} 格" if zh else f"{label}:{d}")
                if d <= 5:
                    explore_dirs.append(label)
        suffix = ""
        if explore_dirs:
            suffix = (
                f" — 建议探索{'、'.join(explore_dirs)}方向"
                if zh
                else f" <- EXPLORE {'/'.join(explore_dirs)}!"
            )
        lines.append(
            f"  {fb.city_name} ({fb.city_x},{fb.city_y}): {' '.join(dir_strs)}{suffix}"
        )

    # Unclaimed resources
    luxuries = [r for r in data.unclaimed_resources if "LUXURY" in r.resource_class]
    strategics = [
        r for r in data.unclaimed_resources if "STRATEGIC" in r.resource_class
    ]
    if luxuries or strategics:
        lines.append("")
        lines.append(
            "已发现的无主资源" if zh else "UNCLAIMED RESOURCES (revealed, unowned):"
        )
        for r in luxuries:
            name = r.resource_type.replace("RESOURCE_", "")
            lines.append(
                f"  {name}+ ({r.x},{r.y}) — 奢侈资源"
                if zh
                else f"  {name}+ at ({r.x},{r.y}) — luxury"
            )
        for r in strategics:
            name = r.resource_type.replace("RESOURCE_", "")
            lines.append(
                f"  {name}* ({r.x},{r.y}) — 战略资源"
                if zh
                else f"  {name}* at ({r.x},{r.y}) — strategic"
            )
    elif not data.fog_boundaries:
        lines.append("\n暂无数据。" if zh else "\nNo data available.")

    return "\n".join(lines)


def narrate_settle_candidates(candidates: list[lq.SettleCandidate]) -> str:
    if not candidates:
        return "No valid settle locations found within 5 tiles."
    lines = [f"Top {len(candidates)} settle locations:"]
    _WATER = {"fresh": "fresh water", "coast": "coast", "none": "no water"}
    for i, c in enumerate(candidates, 1):
        water = _WATER.get(c.water_type, c.water_type)
        loy_warn = ""
        if c.loyalty_pressure < -1:
            loy_warn = (
                f" | !! Loyalty: ~{c.loyalty_pressure:+.0f}/turn (enemy pressure)"
            )
        header = f"  #{i} ({c.x},{c.y}): Score {c.score:.0f} — F:{c.total_food} P:{c.total_prod} — {water}, defense:{c.defense_score}{loy_warn}"
        lines.append(header)
        if c.resources:
            # Format: [S] IRON, [L] DIAMONDS, [B] WHEAT
            res_parts = []
            for r in c.resources:
                if ":" in r:
                    prefix, name = r.split(":", 1)
                    res_parts.append(f"[{prefix}] {name}")
                else:
                    res_parts.append(r)
            lines.append(f"     {', '.join(res_parts)}")
    return "\n".join(lines)


def narrate_empire_resources(
    stockpiles: list[lq.ResourceStockpile],
    owned: list[lq.OwnedResource],
    nearby: list[lq.NearbyResource],
    luxuries: dict[str, int],
) -> str:
    if not stockpiles and not owned and not nearby and not luxuries:
        return "No resources found in or near your empire."
    _CLASS_PREFIX = {"strategic": "S", "luxury": "L", "bonus": "B"}
    lines = ["Empire Resources:"]
    # Strategic stockpiles
    visible_strats = [s for s in stockpiles]
    if visible_strats:
        lines.append("\nStrategic Stockpiles:")
        for s in visible_strats:
            if s.cap <= 0:
                # No stockpile economy before Gathering Storm: the amount is
                # simply the number of copies owned.
                lines.append(f"  {s.name}: {s.amount}")
                continue
            net = s.per_turn - s.demand
            net_str = f"+{net}" if net >= 0 else str(net)
            parts = [f"  {s.name}: {s.amount}/{s.cap} ({net_str}/turn)"]
            details = []
            if s.per_turn > 0:
                details.append(f"income {s.per_turn}")
            if s.imported > 0:
                details.append(f"import {s.imported}")
            if s.demand > 0:
                details.append(f"demand {s.demand}")
            if details:
                parts.append(f" [{', '.join(details)}]")
            lines.append("".join(parts))
    # Luxury summary
    if luxuries:
        lines.append("\nLuxury Resources:")
        for name, count in sorted(luxuries.items()):
            extra = f" ({count - 1} tradeable)" if count > 1 else ""
            lines.append(f"  {name}: {count}{extra}")
    # Owned tile resources grouped by class
    for cls, label in [
        ("strategic", "Strategic Tiles"),
        ("luxury", "Luxury Tiles"),
        ("bonus", "Bonus Tiles"),
    ]:
        items = [r for r in owned if r.resource_class == cls]
        if not items:
            continue
        lines.append(f"\n{label}:")
        for r in items:
            if r.improved:
                lines.append(f"  {r.name} — improved at ({r.x},{r.y})")
            elif cls in ("luxury", "strategic"):
                lines.append(
                    f"  !! {r.name} — UNIMPROVED at ({r.x},{r.y}) — needs builder!"
                )
            else:
                lines.append(f"  {r.name} — UNIMPROVED at ({r.x},{r.y})")
    # Nearby unclaimed
    if nearby:
        lines.append("\nNearby Unclaimed:")
        for r in nearby:
            prefix = _CLASS_PREFIX.get(r.resource_class, "?")
            lines.append(
                f"  [{prefix}] {r.name} at ({r.x},{r.y}) — {r.distance} tiles from {r.nearest_city}"
            )
    return "\n".join(lines)


def narrate_diplomacy(civs: list[lq.CivInfo]) -> str:
    if not civs:
        return "No known civilizations."
    lines = [f"{len(civs)} civilizations:"]
    for c in civs:
        if not c.has_met:
            lines.append(f"  {c.civ_name} ({c.leader_name}) — not met")
            continue
        # Header with state and score
        war_str = " **AT WAR**" if c.is_at_war else ""
        if c.alliance_type:
            level_str = f" Lv{c.alliance_level}" if c.alliance_level > 0 else ""
            alliance_str = f" ({c.alliance_type} alliance{level_str})"
        else:
            alliance_str = ""
        lines.append(
            f"  {c.civ_name} ({c.leader_name}) — {c.diplomatic_state} ({c.relationship_score:+d}){war_str}{alliance_str} [player {c.player_id}]"
        )
        # City details
        if c.num_cities > 0:
            if c.visible_cities:
                city_parts = []
                for vc in c.visible_cities:
                    loy_warn = ""
                    if vc.loyalty_per_turn < -0.5 or vc.loyalty < 50:
                        loy_warn = (
                            f" !! loy {vc.loyalty:.0f} ({vc.loyalty_per_turn:+.1f}/t)"
                        )
                    walls_str = " [walls]" if vc.has_walls else ""
                    city_parts.append(
                        f"{vc.name} pop {vc.population} ({vc.x},{vc.y}){walls_str}{loy_warn}"
                    )
                hidden = c.num_cities - len(c.visible_cities)
                fog_str = f" + {hidden} in fog" if hidden > 0 else ""
                lines.append(
                    f"    Cities ({c.num_cities}): {'; '.join(city_parts)}{fog_str}"
                )
            else:
                lines.append(f"    Cities: {c.num_cities} (all in fog)")
        # Military strength comparison
        if c.military_strength > 0:
            # Find our military strength from the MILITARY line (stored per-civ parse)
            our_mil = getattr(c, "_our_military", 0)
            if our_mil > 0:
                ratio = c.military_strength / our_mil
                ratio_str = f" ({ratio:.1f}x)" if ratio >= 1.2 or ratio <= 0.8 else ""
                threat_flag = ""
                if ratio >= 1.5 and c.diplomatic_state in (
                    "UNFRIENDLY",
                    "DENOUNCED",
                    "WAR",
                ):
                    threat_flag = " !! MILITARY THREAT"
                elif ratio >= 2.0:
                    threat_flag = " !! MUCH STRONGER"
                lines.append(
                    f"    Military: {c.military_strength} vs our {our_mil}{ratio_str}{threat_flag}"
                )
            else:
                lines.append(f"    Military: {c.military_strength}")
        # Access: delegations/embassies
        access = []
        if c.has_delegation:
            access.append("we have delegation")
        if c.they_have_delegation:
            access.append("they have delegation")
        if c.has_embassy:
            access.append("we have embassy")
        if c.they_have_embassy:
            access.append("they have embassy")
        if c.grievances > 0:
            access.append(f"grievances: {c.grievances}")
        if access:
            lines.append(f"    Access: {', '.join(access)}")
        # Relationship modifiers
        if c.modifiers:
            for m in c.modifiers:
                lines.append(f"    {m.score:+d} {m.text}")
        # Defensive pacts
        if c.defensive_pacts:
            pact_names = []
            for pid in c.defensive_pacts:
                # Find the civ name for this player ID
                pact_civ = next((ci for ci in civs if ci.player_id == pid), None)
                if pact_civ:
                    pact_names.append(f"{pact_civ.civ_name} (player {pid})")
                else:
                    pact_names.append(f"player {pid}")
            lines.append(f"    !! DEFENSIVE PACTS with: {', '.join(pact_names)}")
        # Agendas
        if c.agendas:
            for a in c.agendas:
                if a.name == "???":
                    lines.append(f"    Agenda: [Hidden] — {a.description}")
                else:
                    prefix = "[Hidden] " if a.category == "HIDDEN" else ""
                    lines.append(f"    Agenda: {prefix}{a.name} — {a.description}")
        # Available actions
        if c.available_actions:
            actions_str = ", ".join(
                a.replace("_", " ").title() for a in c.available_actions
            )
            lines.append(f"    Can: {actions_str}")
    return "\n".join(lines)


def narrate_diplomacy_sessions(sessions: list[lq.DiplomacySession]) -> str:
    if not sessions:
        return "No pending diplomacy sessions."
    lines = [f"{len(sessions)} open diplomacy session(s):"]
    for s in sessions:
        lines.append(
            f"  {s.other_civ_name} ({s.other_leader_name}) — "
            f"session {s.session_id}, player {s.other_player_id}"
        )
        if s.dialogue_text:
            lines.append(f'  Says: "{s.dialogue_text}"')
        if s.reason_text:
            lines.append(f"  Reason: {s.reason_text}")
        if s.buttons:
            lines.append(f"  Buttons: {s.buttons}")
        # Phase-appropriate guidance
        if s.deal_summary:
            lines.append(f"  Deal: {s.deal_summary}")
            lines.append(
                f"  Review get_pending_trades, then use respond_to_trade(other_player_id={s.other_player_id}, accept=True/False) for the current offer."
            )
        elif s.phase == "DEAL":
            lines.append(
                "  Trade view open. Check get_pending_trades for an actionable offer. Do not send a dialogue reply."
            )
        elif s.buttons == "GOODBYE":
            lines.append(
                f'  Phase: GOODBYE — respond_to_diplomacy(other_player_id={s.other_player_id}, response="EXIT")'
            )
        elif s.phase == "WAIT" and s.panels_hidden:
            lines.append(
                "  Background session. Both panels are hidden. No confirmed choice. "
                "Do not reply or resend. When ready, end_turn will verify whether play can continue."
            )
        elif s.phase in ("WAIT", "OTHER"):
            detail = (
                f"action={s.view_states[0]}, deal={s.view_states[1]}"
                if s.view_states
                else "view unknown"
            )
            lines.append(
                f"  DIPLOMACY_WAIT | phase={s.phase}, {detail}. No confirmed choices. Do not close. Use respond_to_diplomacy only after get_pending_diplomacy shows a new choice."
            )
        else:
            lines.append(
                "  Use respond_to_diplomacy with POSITIVE or NEGATIVE for a new choice. Recheck unchanged dialogue before replying again."
            )
    return "\n".join(lines)


def narrate_tech_civics(tc: lq.TechCivicStatus) -> str:
    lines = []
    completed = ""
    if tc.completed_tech_count > 0 or tc.completed_civic_count > 0:
        completed = f" | Completed: {tc.completed_tech_count} techs, {tc.completed_civic_count} civics"
    if tc.current_research != "None":
        lines.append(
            f"Researching: {tc.current_research} ({tc.current_research_turns} turns){completed}"
        )
    else:
        lines.append(f"No technology being researched!{completed}")
    if tc.current_civic != "None":
        lines.append(f"Civic: {tc.current_civic} ({tc.current_civic_turns} turns)")
    else:
        lines.append("No civic being progressed!")
    if tc.available_techs:
        lines.append("\nAvailable techs:")
        for t in sorted(tc.available_techs, key=lambda x: x.turns):
            boost_str = " BOOSTED" if t.boosted else ""
            boost_desc = f" [Boost: {t.boost_desc}]" if t.boost_desc else ""
            unlocks = f" -> {t.unlocks}" if t.unlocks else ""
            era_str = f" [{t.era.replace('ERA_', '')}]" if t.era else ""
            prereq_str = f" (needs: {t.prereqs})" if t.prereqs else ""
            flag = " !! GRAB THIS" if t.turns <= 2 else ""
            lines.append(
                f"  {t.name} ({t.tech_type}){era_str} — {t.progress_pct}%, {t.turns} turns{boost_str}{boost_desc}{unlocks}{prereq_str}{flag}"
            )
    if tc.available_civics:
        lines.append("\nAvailable civics:")
        for c in sorted(tc.available_civics, key=lambda x: x.turns):
            boost_str = " BOOSTED" if c.boosted else ""
            boost_desc = f" [Boost: {c.boost_desc}]" if c.boost_desc else ""
            era_str = f" [{c.era.replace('ERA_', '')}]" if c.era else ""
            prereq_str = f" (needs: {c.prereqs})" if c.prereqs else ""
            flag = " !! GRAB THIS" if c.turns <= 2 else ""
            lines.append(
                f"  {c.name} ({c.civic_type}){era_str} — {c.progress_pct}%, {c.turns} turns{boost_str}{boost_desc}{prereq_str}{flag}"
            )
    era_order = [
        "ERA_ANCIENT",
        "ERA_CLASSICAL",
        "ERA_MEDIEVAL",
        "ERA_RENAISSANCE",
        "ERA_INDUSTRIAL",
        "ERA_MODERN",
        "ERA_ATOMIC",
        "ERA_INFORMATION",
        "ERA_FUTURE",
    ]
    era_rank = {e: i for i, e in enumerate(era_order)}

    if tc.locked_techs:
        lines.append("\nLocked techs (prerequisites missing):")
        by_era: dict[str, list[str]] = {}
        for lt in tc.locked_techs:
            era = lt.era or "UNKNOWN"
            boost = " BOOSTED" if lt.boosted else ""
            boost_desc = f" [Boost: {lt.boost_desc}]" if lt.boost_desc else ""
            line = f"  {lt.name} ({lt.tech_type}) — needs: {', '.join(lt.missing_prereqs)}{boost}{boost_desc}"
            by_era.setdefault(era, []).append(line)
        for era in sorted(by_era, key=lambda e: era_rank.get(e, 99)):
            label = era.replace("ERA_", "")
            lines.append(f"  -- {label} --")
            lines.extend(by_era[era])

    if tc.locked_civics:
        lines.append("\nLocked civics (prerequisites missing):")
        by_era_c: dict[str, list[str]] = {}
        for lc in tc.locked_civics:
            era = lc.era or "UNKNOWN"
            boost = " BOOSTED" if lc.boosted else ""
            boost_desc = f" [Boost: {lc.boost_desc}]" if lc.boost_desc else ""
            line = f"  {lc.name} ({lc.civic_type}) — needs: {', '.join(lc.missing_prereqs)}{boost}{boost_desc}"
            by_era_c.setdefault(era, []).append(line)
        for era in sorted(by_era_c, key=lambda e: era_rank.get(e, 99)):
            label = era.replace("ERA_", "")
            lines.append(f"  -- {label} --")
            lines.extend(by_era_c[era])

    return "\n".join(lines)


def narrate_pending_deals(deals: list[lq.PendingDeal]) -> str:
    if not deals:
        return "No pending trade deals."
    lines = [f"{len(deals)} trade status update(s):"]
    for d in deals:
        if d.awaiting_reply:
            lines.append(
                f"  PENDING: {d.other_player_name} [player {d.other_player_id}]. "
                "No actionable terms. Do not accept, reject or resend. "
                "A pending flag alone does not require a reply."
            )
            continue
        lines.append(
            f"\n  From: {d.other_player_name} ({d.other_leader_name}) [player {d.other_player_id}]"
        )

        # Detect mutual items (same name on both sides — alliances, open borders, joint wars)
        their_names = {i.name for i in d.items_from_them}
        our_names = {i.name for i in d.items_from_us}
        mutual_names = their_names & our_names

        mutual = [i for i in d.items_from_them if i.name in mutual_names]
        their_only = [i for i in d.items_from_them if i.name not in mutual_names]
        our_only = [i for i in d.items_from_us if i.name not in mutual_names]

        if mutual:
            lines.append("  Mutual:")
            for item in mutual:
                dur = f" for {item.duration} turns" if item.duration > 0 else ""
                lines.append(f"    = {item.name}{dur}")
        if their_only:
            lines.append("  They offer:")
            for item in their_only:
                dur = f" for {item.duration} turns" if item.duration > 0 else ""
                amt = (
                    f" x{item.amount}"
                    if item.amount > 1 or item.item_type == "GOLD"
                    else ""
                )
                lines.append(f"    + {item.name}{amt}{dur}")
        if our_only:
            lines.append("  They want:")
            for item in our_only:
                dur = f" for {item.duration} turns" if item.duration > 0 else ""
                amt = (
                    f" x{item.amount}"
                    if item.amount > 1 or item.item_type == "GOLD"
                    else ""
                )
                lines.append(f"    - {item.name}{amt}{dur}")
        lines.append(
            f"  -> respond_to_trade(other_player_id={d.other_player_id}, accept=True/False)"
        )
    return "\n".join(lines)


def narrate_deal_options(opts: lq.DealOptions) -> str:
    lines = [
        f"Trade options with {opts.other_civ_name} (player {opts.other_player_id}):"
    ]
    lines.append("\nEconomy:")
    lines.append(
        f"  Our gold: {opts.our_gold} ({opts.our_gpt:+d}/turn) | Favor: {opts.our_favor}"
    )
    lines.append(
        f"  Their gold: {opts.their_gold} ({opts.their_gpt:+d}/turn) | Favor: {opts.their_favor}"
    )
    if opts.our_luxuries or opts.our_strategics:
        lines.append("\nOur tradeable resources:")
        if opts.our_luxuries:
            lines.append(f"  Luxuries: {', '.join(opts.our_luxuries)}")
        if opts.our_strategics:
            lines.append(f"  Strategics: {', '.join(opts.our_strategics)}")
    if opts.their_luxuries or opts.their_strategics:
        lines.append("\nTheir tradeable resources:")
        if opts.their_luxuries:
            lines.append(f"  Luxuries: {', '.join(opts.their_luxuries)}")
        if opts.their_strategics:
            lines.append(f"  Strategics: {', '.join(opts.their_strategics)}")
    if opts.our_cities:
        lines.append(f"\nOur cities ({len(opts.our_cities)}):")
        for c in opts.our_cities:
            cap = " (CAPITAL)" if c.is_capital else ""
            lines.append(f"  {c.name} (id={c.city_id}, pop {c.population}){cap}")
    if opts.their_cities:
        lines.append(f"\nTheir cities ({len(opts.their_cities)}):")
        for c in opts.their_cities:
            cap = " (CAPITAL)" if c.is_capital else ""
            lines.append(f"  {c.name} (id={c.city_id}, pop {c.population}){cap}")
    lines.append("\nAgreements:")
    ob_status = "active" if opts.has_open_borders else "not active (available)"
    lines.append(f"  Open borders: {ob_status}")
    if opts.current_alliance:
        lines.append(f"  Alliance: {opts.current_alliance} (active)")
    elif opts.alliance_eligible:
        lines.append(
            "  Alliance: eligible (MILITARY, RESEARCH, CULTURAL, ECONOMIC, RELIGIOUS)"
        )
    else:
        lines.append(
            "  Alliance: not eligible (requires declared friendship + Diplomatic Service civic)"
        )
    return "\n".join(lines)


def _describe_trade_item(item: lq.TestTradeItem) -> str:
    """Human-readable description of a trade deal item."""
    if item.item_type == "GOLD":
        if item.duration > 0:
            return f"{item.amount} gold/turn ({item.duration} turns)"
        return f"{item.amount} gold"
    elif item.item_type == "RESOURCE":
        name = item.value_id.replace("RESOURCE_", "").replace("_", " ").title()
        dur = f" ({item.duration} turns)" if item.duration > 0 else ""
        amt = f" x{item.amount}" if item.amount > 1 else ""
        return f"{name}{amt}{dur}"
    elif item.item_type == "AGREEMENT":
        sub = item.subtype_id.replace("DIPLOACTION_", "").replace("_", " ").title()
        return sub
    elif item.item_type == "FAVOR":
        return f"{item.amount} diplomatic favor"
    elif item.item_type == "CITY":
        return f"City (id={item.value_id})"
    return f"{item.item_type} ({item.amount})"


def narrate_test_trade(result: lq.TestTradeResult) -> str:
    lines = [
        f"Trade test with {result.other_civ_name} (player {result.other_player_id}):"
    ]

    our_proposed = [i for i in result.proposed if i.side == "US"]
    their_proposed = [i for i in result.proposed if i.side == "THEM"]
    lines.append("\nYour proposal:")
    if our_proposed:
        lines.append(
            "  We offer: " + ", ".join(_describe_trade_item(i) for i in our_proposed)
        )
    if their_proposed:
        lines.append(
            "  We request: "
            + ", ".join(_describe_trade_item(i) for i in their_proposed)
        )

    if result.rejected:
        lines.append("\nAI response: REJECTED — will not trade at all")
    else:
        our_counter = [i for i in result.counter if i.side == "US"]
        their_counter = [i for i in result.counter if i.side == "THEM"]
        # Check if counter matches proposal
        proposed_key = sorted(
            (i.side, i.item_type, i.amount, i.duration) for i in result.proposed
        )
        counter_key = sorted(
            (i.side, i.item_type, i.amount, i.duration) for i in result.counter
        )
        if proposed_key == counter_key:
            lines.append(
                "\nAI response: ACCEPTABLE — this deal would be accepted as-is"
            )
        else:
            lines.append("\nAI counter-offer (what they consider fair):")
            if our_counter:
                lines.append(
                    "  We give: "
                    + ", ".join(_describe_trade_item(i) for i in our_counter)
                )
            if their_counter:
                lines.append(
                    "  They give: "
                    + ", ".join(_describe_trade_item(i) for i in their_counter)
                )
            lines.append(
                "\nAdjust your proposal to match or exceed the counter-offer, then use mode='send' to commit."
            )

    return "\n".join(lines)


def narrate_policies(gov: lq.GovernmentStatus) -> str:
    lines = [f"Government: {gov.government_name} ({gov.government_type})"]

    if gov.slots:
        lines.append(f"\n{len(gov.slots)} policy slots:")
        for s in gov.slots:
            slot_label = s.slot_type.replace("SLOT_", "").title()
            if s.current_policy:
                lines.append(
                    f"  Slot {s.slot_index} ({slot_label}): {s.current_policy_name} ({s.current_policy})"
                )
            else:
                lines.append(f"  Slot {s.slot_index} ({slot_label}): EMPTY")

    if gov.available_policies:
        by_type: dict[str, list[lq.PolicyInfo]] = {}
        for p in gov.available_policies:
            by_type.setdefault(p.slot_type, []).append(p)
        lines.append("\nAvailable policies:")
        for slot_type in [
            "SLOT_MILITARY",
            "SLOT_ECONOMIC",
            "SLOT_DIPLOMATIC",
            "SLOT_WILDCARD",
        ]:
            policies = by_type.get(slot_type, [])
            if policies:
                label = slot_type.replace("SLOT_", "").title()
                lines.append(f"  {label}:")
                for p in policies:
                    lines.append(f"    {p.name} ({p.policy_type}): {p.description}")

    lines.append(
        "\nUse set_policies with slot assignments, e.g. '0=POLICY_AGOGE,1=POLICY_URBAN_PLANNING'"
    )
    lines.append("Wildcard slots can accept any policy type.")
    return "\n".join(lines)


def narrate_governors(gov: lq.GovernorStatus) -> str:
    lines = [
        f"Governor Points: {gov.points_available} available, {gov.points_spent} spent"
    ]
    if gov.can_appoint:
        lines.append("** Can appoint a new governor! **")

    if gov.appointed:
        lines.append(f"\nAppointed ({len(gov.appointed)}):")
        for g in gov.appointed:
            if g.assigned_city_id >= 0:
                est = (
                    " (established)"
                    if g.is_established
                    else f" ({g.turns_to_establish} turns to establish)"
                )
                lines.append(
                    f"  {g.name} ({g.governor_type}) — {g.assigned_city_name}{est}"
                )
            else:
                lines.append(f"  {g.name} ({g.governor_type}) — Unassigned")
            if g.available_promotions:
                lines.append("    Available promotions:")
                for p in g.available_promotions:
                    lines.append(
                        f"      {p.name} ({p.promotion_type}): {p.description}"
                    )

    if gov.available_to_appoint:
        lines.append(f"\nAvailable to appoint ({len(gov.available_to_appoint)}):")
        for g in gov.available_to_appoint:
            lines.append(f"  {g.name} — {g.title} ({g.governor_type})")
            if g.description:
                lines.append(f"    {g.description}")
            if g.base_ability:
                lines.append(f"    Base: {g.base_ability} — {g.base_ability_desc}")
            if g.promotions:
                for p in sorted(g.promotions, key=lambda x: (x.level, x.column)):
                    lines.append(
                        f"    L{p.level}: {p.name} ({p.promotion_type}) — {p.description}"
                    )

    lines.append(
        "\nUse appoint_governor/assign_governor/promote_governor(governor_type, promotion_type)."
    )
    return "\n".join(lines)


def narrate_unit_promotions(status: lq.UnitPromotionStatus) -> str:
    if not status.promotions:
        return f"No promotions available for {status.unit_type} (id:{status.unit_id})."
    lines = [f"Promotions for {status.unit_type} (id:{status.unit_id}):"]
    for p in status.promotions:
        lines.append(f"  {p.name} ({p.promotion_type}): {p.description}")
    lines.append("\nUse promote_unit(unit_id, promotion_type) to apply.")
    return "\n".join(lines)


def narrate_city_states(status: lq.EnvoyStatus) -> str:
    lines = [f"Envoy tokens available: {status.tokens_available}"]
    if not status.city_states:
        lines.append("No known city-states.")
    else:
        lines.append(f"\n{len(status.city_states)} known city-states:")
        for cs in status.city_states:
            suz = f" (Suzerain: {cs.suzerain_name})" if cs.suzerain_id >= 0 else ""
            can = (
                " [can send]"
                if cs.can_send_envoy and status.tokens_available > 0
                else ""
            )
            lines.append(
                f"  {cs.name} ({cs.city_state_type}) — {cs.envoys_sent} envoys{suz}{can} [player {cs.player_id}]"
            )
    if status.tokens_available > 0:
        lines.append("\nUse send_envoy(player_id) to send an envoy.")
    return "\n".join(lines)


def narrate_pantheon_status(status: lq.PantheonStatus) -> str:
    lines = []
    if status.has_pantheon:
        lines.append(
            f"Pantheon: {status.current_belief_name} ({status.current_belief})"
        )
        lines.append(f"Faith: {status.faith_balance:.0f}")
    else:
        lines.append(f"No pantheon selected. Faith: {status.faith_balance:.0f}")
        if status.available_beliefs:
            lines.append(f"\n{len(status.available_beliefs)} available beliefs:")
            for b in status.available_beliefs:
                lines.append(f"  {b.name} ({b.belief_type}): {b.description}")
            lines.append("\nUse choose_pantheon(belief_type) to found a pantheon.")
        else:
            lines.append("No beliefs available (all taken or insufficient faith).")
    return "\n".join(lines)


def narrate_religion_founding_status(status: lq.ReligionFoundingStatus) -> str:
    lines = []
    if status.has_religion:
        lines.append(f"Religion: {status.religion_name} ({status.religion_type})")
        lines.append(f"Faith: {status.faith_balance:.0f}")
        lines.append("You have already founded a religion.")
    else:
        lines.append(f"No religion founded. Faith: {status.faith_balance:.0f}")
        if status.pantheon_index >= 0:
            lines.append(f"Pantheon: index {status.pantheon_index}")
        else:
            lines.append("No pantheon selected.")

        if status.available_religions:
            lines.append(f"\nAvailable religions ({len(status.available_religions)}):")
            for rtype, rname in status.available_religions:
                lines.append(f"  {rname} ({rtype})")

        for cls_name, beliefs in status.beliefs_by_class.items():
            short = cls_name.replace("BELIEF_CLASS_", "").title()
            lines.append(f"\n{short} beliefs ({len(beliefs)}):")
            for b in beliefs:
                lines.append(f"  {b.name} ({b.belief_type}): {b.description}")

        if status.available_religions and status.beliefs_by_class:
            lines.append(
                "\nUse found_religion(religion_type, follower_belief, founder_belief) "
                "after your Great Prophet has activated on a Holy Site."
            )
    return "\n".join(lines)


def narrate_dedications(status: lq.DedicationStatus) -> str:
    era_names = {
        0: "Ancient",
        1: "Classical",
        2: "Medieval",
        3: "Renaissance",
        4: "Industrial",
        5: "Modern",
        6: "Atomic",
        7: "Information",
    }
    era_name = era_names.get(status.era, f"Era {status.era}")
    lines = [
        f"{status.age_type} Age — {era_name} Era",
        f"Era Score: {status.era_score} (Dark: {status.dark_threshold}, Golden: {status.golden_threshold})",
    ]
    if status.active:
        lines.append(f"\nActive dedications: {', '.join(status.active)}")
    if status.selections_allowed > 0:
        lines.append(f"\n{status.selections_allowed} dedication(s) to choose:")
        for c in status.choices:
            desc = (
                c.golden_desc
                if status.age_type in ("Golden", "Heroic")
                else (c.dark_desc if status.age_type == "Dark" else c.normal_desc)
            )
            lines.append(f"  [{c.index}] {c.name}: {desc}")
        lines.append("\nUse choose_dedication(dedication_index=N) to select.")
    elif not status.active:
        lines.append("\nNo dedications available or required.")
    return "\n".join(lines)


def narrate_district_advisor(
    placements: list[lq.DistrictPlacement], district_type: str
) -> str:
    if not placements:
        return f"No valid placement tiles for {district_type}."
    lines = [f"{district_type} placement options ({len(placements)} tiles):"]
    for i, p in enumerate(placements, 1):
        adj_parts = [f"{v} {k}" for k, v in p.adjacency.items()]
        adj_str = ", ".join(adj_parts) if adj_parts else "no adjacency"
        lines.append(
            f"  #{i} ({p.x},{p.y}) Adj: +{p.total_adjacency} ({adj_str}) — {p.terrain_desc}"
        )
    return "\n".join(lines)


def narrate_wonder_advisor(
    placements: list[lq.WonderPlacement], wonder_name: str
) -> str:
    if not placements:
        return f"No valid placement tiles for {wonder_name} in this city."
    lines = [f"{wonder_name} placement options ({len(placements)} tiles):"]
    for i, p in enumerate(placements, 1):
        # Build terrain description
        terrain = p.terrain.replace("TERRAIN_", "").replace("_", " ").lower()
        feat = ""
        if p.feature != "none":
            feat = " " + p.feature.replace("FEATURE_", "").replace("_", " ").lower()
        tags = []
        if p.has_river:
            tags.append("river")
        if p.is_coastal:
            tags.append("coastal")
        tag_str = f" [{', '.join(tags)}]" if tags else ""
        warn_parts = []
        if p.improvement != "none":
            imp = p.improvement.replace("IMPROVEMENT_", "").replace("_", " ").lower()
            warn_parts.append(f"⚠ REMOVES {imp}")
        if p.resource != "none":
            res = p.resource.replace("RESOURCE_", "").replace("_", " ").lower()
            warn_parts.append(f"⚠ DISPLACES {res}")
        warn_str = f" — {', '.join(warn_parts)}" if warn_parts else ""
        prefix = "!!" if warn_parts else "  "
        lines.append(
            f"{prefix} #{i} ({p.x},{p.y}) {terrain}{feat}{tag_str}"
            f" — score:{p.displacement_score}{warn_str}"
        )
    best = placements[0]
    lines.append(f"\nRecommended: ({best.x},{best.y}) — lowest displacement")
    lines.append(
        f'Use: set_city_production(city_id=<id>, item_type="BUILDING",'
        f' item_name="{wonder_name}", target_x={best.x}, target_y={best.y})'
    )
    return "\n".join(lines)


def narrate_purchasable_tiles(tiles: list[lq.PurchasableTile]) -> str:
    if not tiles:
        return "No purchasable tiles."
    lines = [f"{len(tiles)} purchasable tiles:"]
    for t in tiles:
        res_str = ""
        if t.resource:
            cls_tag = {"strategic": "*", "luxury": "+", "bonus": ""}.get(
                t.resource_class or "", ""
            )
            res_str = f" [{t.resource}{cls_tag}]"
        lines.append(f"  ({t.x},{t.y}): {t.cost}g — {t.terrain}{res_str}")
    return "\n".join(lines)


def narrate_great_people(gp: list[lq.GreatPersonInfo]) -> str:
    if not gp:
        return "No Great People in timeline."
    lines = [f"{len(gp)} Great People:"]
    for g in gp:
        progress = f"{g.player_points}/{g.cost}"
        recruit_tag = " [CAN RECRUIT]" if g.can_recruit else ""
        entry = f"  {g.class_name}: {g.individual_name} ({g.era_name}) — {g.claimant} — your points: {progress}{recruit_tag}"
        if g.ability:
            entry += f"\n    Ability: {g.ability}"
        # Show patronize costs (skip INT_MAX values which mean unavailable)
        costs = []
        if 0 < g.gold_cost < 2_000_000_000:
            costs.append(f"{g.gold_cost}g")
        if 0 < g.faith_cost < 2_000_000_000:
            costs.append(f"{g.faith_cost}f")
        if costs:
            entry += f"\n    Patronize: {' / '.join(costs)}"
        entry += f"\n    (individual_id: {g.individual_id})"
        lines.append(entry)
    return "\n".join(lines)


def narrate_gp_advisor(result: lq.GPAdvisorResult) -> str:
    district_short = (
        result.target_district.replace("DISTRICT_", "").replace("_", " ").title()
    )
    class_short = (
        result.gp_class.replace("GREAT_PERSON_CLASS_", "").replace("_", " ").title()
    )
    unit = f" id={result.unit_id}" if result.unit_id is not None else ""
    lines = [
        f"{result.gp_name} ({class_short}){unit} at ({result.gp_x},{result.gp_y}) | {district_short}"
    ]
    if result.charges >= 0:
        lines[0] += f" | charges={result.charges}"
    if result.can_activate_here is True:
        lines.append("CAN ACTIVATE HERE | Current action is enabled by the game.")
    elif result.can_activate_here is False:
        lines.append("NOT AVAILABLE HERE | The game currently disables this action.")
    else:
        lines.append("Activation availability at this location is unconfirmed.")
    lines.extend(f"  {hint}" for hint in result.hints[:8])
    if result.highlights:
        lines.append(
            "Game-highlighted tiles: "
            + ", ".join(f"({x},{y})" for x, y in result.highlights[:30])
        )
    ranked = sorted(
        result.cities,
        key=lambda c: (
            not c.can_activate,
            (c.district_x, c.district_y) not in result.highlights,
            c.distance,
            -c.city_yield,
        ),
    )
    for i, c in enumerate(ranked, 1):
        if c.can_activate:
            status = "current position, command enabled"
        elif (c.district_x, c.district_y) in result.highlights:
            status = f"game-highlighted, distance {c.distance}"
        else:
            status = f"candidate, distance {c.distance}, verify conditions"
        yield_str = f", yield {c.city_yield}" if c.city_yield > 0 else ""
        slots_str = ""
        if c.slots_free >= 0:
            slots_str = f", {c.slots_free}/{c.slots_total} great work slots free across all types"
        lines.append(
            f"  {i}. {c.city_name} ({c.district_x},{c.district_y}) — {status}{yield_str}{slots_str}"
        )
    return "\n".join(lines)


def _final_result(status: lq.GameOverStatus, zh: bool) -> str:
    if zh:
        if (
            not status.is_defeat
            and status.winner_name != "Unknown"
            and status.victory_type in _VICTORY_NAMES
        ):
            kind = _VICTORY_NAMES[status.victory_type][1]
            return f"*** 游戏结束，我方获胜 ***\n{status.winner_name}取得{kind}胜利"
        return narrate_game_over_zh(status)
    kind = status.victory_type.removeprefix("VICTORY_").replace("_", " ").title()
    result = "DEFEAT" if status.is_defeat else "VICTORY"
    return f"*** GAME OVER — {result} ***\nWinner: {status.winner_name} ({kind})"


def _religion_meter(progress: float, zh: bool) -> str:
    return (
        f"我方宗教胜利进度（游戏引擎） {progress:.1%}"
        if zh
        else f"Team religious victory progress (engine): {progress:.1%}"
    )


def _religion_distribution(summary: lq.ReligionSummary, zh: bool) -> str:
    count = f"{summary.civs_with_majority}/{summary.total_majors}"
    if zh:
        return f"{summary.religion_name}在 {count} 个存活主要文明中占多数"
    return f"{summary.religion_name}: majority in {count} living major civilizations"


def narrate_religion_status(rs: lq.ReligionStatus, *, zh: bool = False) -> str:
    lines: list[str] = []
    if rs.game_over:
        lines.append(_final_result(rs.game_over, zh))
    elif rs.victory_enabled is False:
        lines.append("本局未开启宗教胜利。" if zh else "Religious victory disabled.")
    elif rs.team_progress is not None:
        lines.append(_religion_meter(rs.team_progress, zh))
    # A majority snapshot includes the founder and teammates. It is not
    # the team's victory meter, even when every civilization is converted.
    if rs.summary:
        lines.append(
            "宗教分布（含本方，独立于胜利判定）"
            if zh
            else "Religion distribution (includes our team, separate from victory progress):"
        )
        for s in rs.summary:
            lines.append("  " + _religion_distribution(s, zh))
    # Per-civ city breakdown
    if rs.cities:
        by_civ: dict[str, list[lq.CityReligionInfo]] = {}
        for c in rs.cities:
            by_civ.setdefault(c.civ_name, []).append(c)
        lines.append("")
        for civ_name, cities in by_civ.items():
            lines.append(f"{civ_name}:")
            for c in cities:
                follower_str = ""
                if c.followers:
                    parts = [f"{name}:{count}" for name, count in c.followers.items()]
                    follower_str = f" ({', '.join(parts)})"
                label = "人口" if zh else "pop"
                lines.append(
                    f"  {c.city_name} ({label} {c.population}) — {c.majority_religion}{follower_str}"
                )
    if not lines:
        return "暂无宗教数据。" if zh else "No religion data available."
    return "\n".join(lines)


def narrate_trade_routes(status: lq.TradeRouteStatus) -> str:
    lines = [f"Trade Routes: {status.active_count}/{status.capacity} active"]
    on_route = [t for t in status.traders if t.on_route]
    idle = [t for t in status.traders if not t.on_route]
    if on_route:
        lines.append(f"\nOn route ({len(on_route)}):")
        for t in on_route:
            origin = t.route_origin or "?"
            dest = t.route_dest or "?"
            # Owner label
            if t.is_domestic:
                label = "Domestic"
            elif t.is_city_state:
                label = "City-State"
            else:
                label = t.route_owner or "?"
            parts = [f"  Trader (id:{t.unit_id}) {origin} -> {dest} ({label})"]
            # Yields
            yields = []
            if t.origin_yields:
                yields.append(t.origin_yields)
            if t.dest_yields:
                yields.append(f"-> dest: {t.dest_yields}")
            if yields:
                parts.append(" | " + " ".join(yields))
            # Flags
            flags = []
            if t.has_quest:
                flags.append("[QUEST]")
            if t.pressure_out > 0 and t.religion_out:
                flags.append(f"{t.religion_out} -> {t.pressure_out}")
            if t.pressure_in > 0 and t.religion_in:
                flags.append(f"{t.religion_in} <- {t.pressure_in}")
            if flags:
                parts.append(" | " + " ".join(flags))
            lines.append("".join(parts))
    if idle:
        lines.append(f"\nIdle ({len(idle)}):")
        for t in idle:
            lines.append(
                f"  Trader (id:{t.unit_id}) at ({t.x},{t.y}) — needs trade_route or teleport"
            )
    if not status.traders:
        lines.append("\nNo trader units.")
    free_slots = status.capacity - status.active_count
    if free_slots > 0:
        lines.append(f"\n{free_slots} free route slot(s) — build/buy a Trader to fill.")
    if status.ghost_count > 0:
        engine_total = status.active_count + status.ghost_count
        lines.append(
            f"\nWARNING: {status.ghost_count} ghost route record(s) in engine "
            f"(engine reports {engine_total}, only {status.active_count} have living traders)."
        )
    return "\n".join(lines)


def narrate_trade_destinations(dests: list[lq.TradeDestination]) -> str:
    if not dests:
        return "No valid trade route destinations. Check that your trader is in a city and has moves."
    domestic = [d for d in dests if d.is_domestic]
    foreign = [d for d in dests if not d.is_domestic]
    lines = [f"{len(dests)} trade route destinations:"]

    def _fmt_dest(d: lq.TradeDestination, show_owner: bool = False) -> str:
        owner = f" ({d.owner_name})" if show_owner and d.owner_name else ""
        parts = [f"  {d.city_name}{owner} at ({d.x},{d.y})"]
        # Yields
        yields = []
        if d.origin_yields:
            yields.append(d.origin_yields)
        if d.dest_yields:
            yields.append(f"-> dest: {d.dest_yields}")
        if yields:
            parts.append(" | " + " ".join(yields))
        # Flags
        flags = []
        if d.has_quest:
            flags.append("[QUEST]")
        if d.has_trading_post:
            flags.append("Trading Post")
        if d.pressure_out > 0 and d.religion_out:
            flags.append(f"{d.religion_out} -> {d.pressure_out}")
        if d.pressure_in > 0 and d.religion_in:
            flags.append(f"{d.religion_in} <- {d.pressure_in}")
        if flags:
            parts.append(" | " + " ".join(flags))
        return "".join(parts)

    if domestic:
        lines.append("\nDomestic (food + production to destination):")
        for d in domestic:
            lines.append(_fmt_dest(d))
    if foreign:
        lines.append("\nInternational (gold to origin):")
        for d in foreign:
            lines.append(_fmt_dest(d, show_owner=True))
    # Summarize city-state quests
    quest_cs = [d.city_name for d in dests if d.has_quest]
    if quest_cs:
        lines.append(
            f"\nCity-state quests (send trade route for envoy): {', '.join(quest_cs)}"
        )
    lines.append("\nUse unit_action with action='trade_route', target_x=X, target_y=Y")
    return "\n".join(lines)


def narrate_world_congress(status: lq.WorldCongressStatus, *, zh: bool = False) -> str:
    """Keep agenda, visible ballot and the last published votes distinct."""
    lines = []
    decision = status.vote_status
    active = status.is_in_session
    if decision:
        lines.append("WC_" + decision)
    if status.page:
        detail = f"stage={status.stage} page={status.page}"
        if status.selected_votes is not None:
            detail += f" selected_votes={status.selected_votes}"
        if status.ballot_summary:
            detail += (
                " | "
                + ("决议编号:A票,B票" if zh else "hash:A,B")
                + " "
                + status.ballot_summary
            )
        lines.append(detail)
    if decision == "LEGACY_EMPTY":
        lines.append(
            "旧版曾报告提交，但当前投票页为零票。核对后仅可用 confirm_empty_legacy=True 明确指定每项一张免费票。"
            if zh
            else "Old attempt, empty native ballot. Verify zero choices before explicitly providing one free vote per resolution with confirm_empty_legacy=True."
        )
    elif decision in {
        "SUBMISSION_UNCONFIRMED",
        "SENDING",
        "REQUESTED",
        "SUBMITTED",
        "EDITING",
        "EXISTING_BALLOT",
        "PREVIEW",
    }:
        lines.append(
            "保留现场，勿重复投票。请查 get_turn_status。"
            if zh
            else "Leave existing choices intact. Check get_turn_status. Do not resend."
        )
    elif decision == "REGISTERED":
        lines.append(
            "已登记投票计划，尚未投票。准备好后继续 end_turn。"
            if zh
            else "Plan stored. No votes cast. Resume end_turn when ready."
        )
    elif (
        status.page == "INTRO"
        and not decision
        and not status.resolutions
        and not any(p.allow_for or p.allow_against for p in status.proposals)
    ):
        lines.append(
            '介绍页暂无可投票项目。用 queue_wc_votes(votes="[]", open_only=True) 只打开会议。'
            if zh
            else 'No eligible choices on the intro page. Open with queue_wc_votes(votes="[]", open_only=True).'
        )
    elif decision in {"NEEDS_REVIEW", "LEGACY_ARMED"} or (
        status.page == "INTRO" and not decision
    ):
        lines.append(
            "核对本期全部决议和提案后，用 queue_wc_votes 一次性提供完整选票。"
            if zh
            else "Review all live items and provide a complete ballot with queue_wc_votes."
        )
    elif status.page in {"RESULTS", "WAITING"}:
        lines.append(
            "用 recover_turn 核对并处理已就绪的提示，勿再次投票。"
            if zh
            else "Use recover_turn to check ready notices. Do not vote again."
        )
    elif decision in {"UNCONFIRMED", "CONTEXT_UNAVAILABLE"} or status.page in {
        "TRANSITION",
        "OVERLAY",
        "EMERGENCY",
        "REVIEW",
    }:
        lines.append(
            "当前无法安全投票。请核实画面和 get_turn_status。"
            if zh
            else "Voting unavailable. Check the screen and get_turn_status."
        )
    if active:
        lines.append("世界议会进行中" if zh else "World Congress in session")
    elif status.turns_until_next == 0:
        lines.append(
            "本回合将召开世界议会。下方生效中的决议来自上次会议。可等待投票页再作选择。"
            if zh
            else "World Congress fires this turn. Active effects are from the previous session. You can wait for the voting page."
        )
    elif status.turns_until_next > 0:
        lines.append(
            f"距离下次议会还有 {status.turns_until_next} 回合"
            if zh
            else f"Next session in {status.turns_until_next} turns"
        )
    else:
        lines.append("世界议会尚未召开" if zh else "World Congress has not convened")
    lines.append(("外交支持 " if zh else "Favor ") + str(status.favor))
    if active or status.turns_until_next == 0:
        costs = []
        for n, c in enumerate(status.favor_costs, 1):
            costs.append(f"{n}={c}")
            if c > status.favor or n >= 12:
                break
        if costs:
            lines.append(
                ("票数=累计消耗 " if zh else "Votes=total cost ") + ", ".join(costs)
            )
    if status.resolutions and active:
        lines.append(
            "选项 1=A，2=B。target 使用下列编号。玩家填玩家 ID，其他填列出的索引。"
            if zh
            else "Use option 1 for A or 2 for B. Copy the target ID for a player or the displayed index for other targets."
        )
    for r in status.resolutions:
        if active and not r.is_passed:
            lines.extend(
                [
                    f"{r.name} [hash={r.resolution_hash}, {r.target_kind}]",
                    f"  A  {r.effect_a}",
                    f"  B  {r.effect_b}",
                ]
            )
            labels = []
            for t in r.possible_targets:
                tid, _, name = t.partition(":")
                labels.append(f"[target={tid}] {name}")
            if labels:
                lines.append("  " + ", ".join(labels))
        else:
            effect = {0: "A " + r.effect_a, 1: "B " + r.effect_b}.get(r.winner, "?")
            lines.append(f"{r.name} — {effect} {r.chosen_thing}".rstrip())
    if status.unknown_proposals:
        lines.append(
            "有提案缺少可核实的标识或资格信息，已保留其他议程。请勿猜测或提交。"
            if zh
            else "A proposal lacks a verified ID or voting restriction. No complete ballot is available."
        )
    if status.proposals:
        lines.append(
            "proposal_votes 的 type 照填，字母开头的标识用 JSON 字符串。正数支持，负数反对，跳过不可投票的提案。"
            if zh
            else "For proposal_votes copy the displayed type, quoting named IDs. Positive supports, negative opposes. Omit ineligible proposals."
        )
        for p in status.proposals:
            allowed = ("+" if p.allow_for else "") + ("-" if p.allow_against else "")
            lines.append(
                f"  {p.sender_name} → {p.target_name} {p.description} [sender={p.sender_id}, target={p.target_id}, type={p.proposal_type}, votes={allowed or 'N/A'}]"
            )
    if status.last_votes:
        lines.append("上次已公布的本方投票记录" if zh else "Last published local votes")
        lines.extend(status.last_votes)
    return "\n".join(lines)


def narrate_victory_progress(vp: lq.VictoryProgress, *, zh: bool = False) -> str:
    if vp.game_over:
        lines = [_final_result(vp.game_over, zh)]
        if vp.our_religion_spread:
            label = "结算时的宗教分布" if zh else "Religion distribution at game end"
            lines.append(
                f"{label} — " + _religion_distribution(vp.our_religion_spread, zh)
            )
        if vp.players:
            lines.append(
                "最终得分（已知文明）" if zh else "Final scores (known civilizations):"
            )
            for player in sorted(vp.players, key=lambda p: p.score, reverse=True):
                lines.append(f"  {player.name} {player.score}")
        return "\n".join(lines)
    if not vp.players:
        return "No victory data available."

    lines = ["=== VICTORY PROGRESS ==="]

    # Which victory types are enabled? Empty set = all (backwards compat).
    ev = vp.enabled_victories
    all_enabled = not ev  # empty = legacy / all enabled

    if not all_enabled:
        enabled_names = []
        vname_map = {
            "VICTORY_TECHNOLOGY": "Science",
            "VICTORY_CONQUEST": "Domination",
            "VICTORY_CULTURE": "Culture",
            "VICTORY_RELIGIOUS": "Religious",
            "VICTORY_DIPLOMATIC": "Diplomatic",
        }
        for vt in [
            "VICTORY_TECHNOLOGY",
            "VICTORY_CONQUEST",
            "VICTORY_CULTURE",
            "VICTORY_RELIGIOUS",
            "VICTORY_DIPLOMATIC",
        ]:
            if vt in ev:
                enabled_names.append(vname_map[vt])
        disabled = [v for k, v in vname_map.items() if k not in ev]
        lines.append(f"\nEnabled: {', '.join(enabled_names)}")
        if disabled:
            lines.append(f"Disabled: {', '.join(disabled)}")
    lines.append("")

    us = next((p for p in vp.players if p.player_id == vp.local_player_id), None)
    if vp.local_player_id is None:  # legacy snapshots
        us = next((p for p in vp.players if p.name != "Unmet"), None)

    # --- Science Victory ---
    if all_enabled or "VICTORY_TECHNOLOGY" in ev:
        lines.append("SCIENCE VICTORY (launch 4 space projects = 50 VP)")
        sci_sorted = sorted(
            vp.players, key=lambda p: (p.science_vp, p.techs_researched), reverse=True
        )
        for p in sci_sorted:
            marker = " <--" if us and p.player_id == us.player_id else ""
            sp_info = ""
            if p.spaceports > 0 or p.space_progress:
                sp_info = f" | {p.spaceports} spaceport(s) [{p.space_progress}]"
            lines.append(
                f"  {p.name}: {p.science_vp}/{p.science_vp_needed} VP | {p.techs_researched} techs{sp_info}{marker}"
            )

        if vp.space_projects:
            lines.append("")
            lines.append("  YOUR SPACE PROJECT CHAIN:")
            for sp in vp.space_projects:
                icons = {
                    "completed": "[DONE]",
                    "building": "[>>>]",
                    "ready": "[READY]",
                    "unlocked": "[UNLOCKED]",
                    "available": "[READY]",  # legacy compat
                    "locked": "[LOCKED]",
                }
                icon = icons.get(sp.status, sp.status.upper())
                detail = f"    {icon} {sp.name}"
                if sp.status == "building":
                    detail += f" -- {sp.progress_pct}% ({sp.turns_remaining} turns) in {sp.city_name}"
                if sp.status == "unlocked":
                    detail += " -- tech done, but need to complete prior projects first or build a Spaceport"
                if sp.status == "locked":
                    tech_status = "HAVE" if sp.has_tech else "NEED"
                    tech_name = (
                        sp.tech_prereq.replace("TECH_", "").replace("_", " ").title()
                    )
                    detail += f" -- requires {tech_name} ({tech_status})"
                if sp.cost > 0 and sp.status != "completed":
                    detail += f" [cost: {sp.cost}]"
                lines.append(detail)

    # --- Domination Victory ---
    if all_enabled or "VICTORY_CONQUEST" in ev:
        lines.append("")
        lines.append("DOMINATION (own all original capitals)")
        for p in vp.players:
            holds = vp.capitals_held.get(p.name, True)
            status = "holds own capital" if holds else "CAPITAL LOST"
            marker = " <--" if us and p.player_id == us.player_id else ""
            lines.append(
                f"  {p.name}: {status} | military {p.military_strength}{marker}"
            )

    # --- Culture Victory ---
    if all_enabled or "VICTORY_CULTURE" in ev:
        lines.append("")
        lines.append("CULTURE (your tourists > every civ's domestic tourists)")
        if us:
            lines.append(f"  Our domestic tourists: {us.staycationers}")
            for name, our_tourists in vp.our_tourists_from.items():
                their_dom = vp.their_staycationers.get(name, 0)
                gap = their_dom - our_tourists
                status = "DOMINANT" if gap <= 0 else f"need {gap} more"
                lines.append(
                    f"  vs {name}: {our_tourists}/{their_dom} tourists ({status})"
                )

    # --- Religious Victory ---
    if all_enabled or "VICTORY_RELIGIOUS" in ev:
        lines.append("")
        slots_str = (
            f" — slots: {vp.religions_founded}/{vp.religions_max}"
            if vp.religions_max > 0
            else ""
        )
        lines.append(f"RELIGION (distribution{slots_str})")
        if vp.religion_team_progress is not None:
            lines.append("  " + _religion_meter(vp.religion_team_progress, zh))
        if vp.our_religion_spread:
            lines.append("  " + _religion_distribution(vp.our_religion_spread, zh))
        for p in vp.players:
            rel = vp.religion_majority.get(p.name, "none")
            rel_short = (
                rel.replace("RELIGION_", "").title() if rel != "none" else "none"
            )
            founded_name = vp.religion_founded_names.get(p.name)
            founded = f" (FOUNDED: {founded_name})" if founded_name else ""
            marker = " <--" if us and p.player_id == us.player_id else ""
            lines.append(
                f"  {p.name}: majority={rel_short}{founded} | {p.religion_cities} cities converted{marker}"
            )
        if vp.religions_max > 0 and vp.religions_founded >= vp.religions_max:
            lines.append(
                f"  !! All {vp.religions_max} religion slots filled — no more Great Prophets available"
            )

    # --- Diplomatic Victory ---
    if all_enabled or "VICTORY_DIPLOMATIC" in ev:
        lines.append("")
        lines.append("DIPLOMATIC (20 VP from World Congress)")
        diplo_sorted = sorted(vp.players, key=lambda p: p.diplomatic_vp, reverse=True)
        for p in diplo_sorted:
            marker = " <--" if us and p.player_id == us.player_id else ""
            lines.append(f"  {p.name}: {p.diplomatic_vp}/20 VP{marker}")

    # --- Score Victory (always shown as fallback context) ---
    lines.append("")
    lines.append("SCORE (highest at turn 500)")
    score_sorted = sorted(vp.players, key=lambda p: p.score, reverse=True)
    for p in score_sorted:
        marker = " <--" if us and p.player_id == us.player_id else ""
        lines.append(f"  {p.name}: {p.score}{marker}")

    # --- Rival Intelligence (met civs only) ---
    lines.append("")
    lines.append("RIVAL INTELLIGENCE (met civilizations)")
    for p in sorted(vp.players, key=lambda p: p.score, reverse=True):
        marker = " <--" if us and p.player_id == us.player_id else ""
        lines.append(
            f"  {p.name}: {p.num_cities} cities | "
            f"Sci {p.science_yield:.0f} Cul {p.culture_yield:.0f} Gold {p.gold_yield:+.0f} | "
            f"Mil {p.military_strength}{marker}"
        )

    # --- Demographics (all civilizations, anonymized) ---
    if vp.demographics:
        lines.append("")
        lines.append("DEMOGRAPHICS (all civilizations)")
        label_map = {
            "Population": "Population",
            "Soldiers": "Soldiers",
            "CropYield": "Crop Yield",
            "GNP": "GNP",
            "Land": "Land",
            "Goods": "Goods",
        }
        for key in ["Population", "Soldiers", "CropYield", "GNP", "Land", "Goods"]:
            d = vp.demographics.get(key)
            if d:
                label = label_map.get(key, key)
                lines.append(
                    f"  {label:12s} Rank {d.rank} | "
                    f"Ours: {d.value:.0f} | Best: {d.best:.0f} | "
                    f"Avg: {d.average:.1f} | Worst: {d.worst:.0f}"
                )

    # --- Victory Path Assessment ---
    if us:
        lines.append("")
        lines.append("VICTORY ASSESSMENT")
        assessments: list[tuple[str, int, str]] = []  # (type, viability 0-100, reason)

        # Science: assess by tech count relative to met leaders and science VP progress
        if all_enabled or "VICTORY_TECHNOLOGY" in ev:
            sci_leader = max(vp.players, key=lambda p: p.techs_researched)
            sci_gap = sci_leader.techs_researched - us.techs_researched
            best_label = (
                f"best known: {sci_leader.name} ({sci_leader.techs_researched})"
            )
            if us.science_vp > 0:
                assessments.append(
                    (
                        "Science",
                        80,
                        f"Space race started ({us.science_vp}/{us.science_vp_needed} VP)",
                    )
                )
            elif sci_gap <= 5:
                assessments.append(
                    ("Science", 60, f"Near tech lead ({sci_gap} behind {best_label})")
                )
            elif sci_gap <= 15:
                assessments.append(
                    ("Science", 30, f"Behind in tech ({sci_gap} behind {best_label})")
                )
            else:
                assessments.append(
                    (
                        "Science",
                        10,
                        f"Far behind in tech ({sci_gap} behind {best_label})",
                    )
                )

        # Domination: check our military vs all civs (use demographics Soldiers for full picture)
        if all_enabled or "VICTORY_CONQUEST" in ev:
            soldiers_demo = vp.demographics.get("Soldiers")
            our_holds = vp.capitals_held.get(us.name, True)
            best_mil = (
                soldiers_demo.best
                if soldiers_demo
                else max(p.military_strength for p in vp.players)
            )
            if not our_holds:
                assessments.append(
                    ("Domination", 5, "CAPITAL LOST — defensive priority!")
                )
            elif us.military_strength >= best_mil * 0.8:
                rivals_with_caps = sum(
                    1
                    for name, holds in vp.capitals_held.items()
                    if holds and name != us.name
                )
                assessments.append(
                    (
                        "Domination",
                        40,
                        f"Strong military ({us.military_strength} vs best {best_mil:.0f}), {rivals_with_caps} known capitals to capture",
                    )
                )
            else:
                assessments.append(
                    (
                        "Domination",
                        15,
                        f"Military too weak ({us.military_strength} vs best {best_mil:.0f})",
                    )
                )

        # Culture: compare our tourists vs their staycationers
        if all_enabled or "VICTORY_CULTURE" in ev:
            if vp.our_tourists_from:
                culture_gaps = []
                for name, our_tourists in vp.our_tourists_from.items():
                    their_dom = vp.their_staycationers.get(name, 0)
                    culture_gaps.append(their_dom - our_tourists)
                max_gap = max(culture_gaps) if culture_gaps else 999
                if max_gap <= 0:
                    assessments.append(
                        ("Culture", 95, "CULTURALLY DOMINANT over all civs!")
                    )
                elif max_gap <= 10:
                    assessments.append(
                        (
                            "Culture",
                            70,
                            f"Close to cultural victory (max gap: {max_gap})",
                        )
                    )
                elif max_gap <= 30:
                    assessments.append(
                        ("Culture", 40, f"Tourism growing (max gap: {max_gap})")
                    )
                else:
                    assessments.append(
                        ("Culture", 15, f"Large tourism gap (max gap: {max_gap})")
                    )
            else:
                assessments.append(("Culture", 20, "No tourism data"))

        # Religion: check if we founded one
        if all_enabled or "VICTORY_RELIGIOUS" in ev:
            if vp.religion_team_progress is not None:
                assessments.append(
                    (
                        "Religion",
                        int(100 * vp.religion_team_progress),
                        _religion_meter(vp.religion_team_progress, zh),
                    )
                )
            elif not us.has_religion:
                assessments.append(("Religion", 0, "No founded religion — path closed"))

        # Diplomatic: steady accumulation
        if all_enabled or "VICTORY_DIPLOMATIC" in ev:
            if us.diplomatic_vp >= 15:
                assessments.append(
                    ("Diplomatic", 80, f"{us.diplomatic_vp}/20 VP — close!")
                )
            elif us.diplomatic_vp >= 8:
                assessments.append(
                    ("Diplomatic", 50, f"{us.diplomatic_vp}/20 VP — mid-game")
                )
            else:
                assessments.append(
                    ("Diplomatic", 20, f"{us.diplomatic_vp}/20 VP — slow accumulation")
                )

        # Score: always a fallback — use demographics rank if available
        pop_demo = vp.demographics.get("Population")
        if pop_demo:
            assessments.append(
                (
                    "Score",
                    50 if pop_demo.rank <= 2 else 25,
                    f"Rank #{pop_demo.rank} by population (proxy for score)",
                )
            )
        else:
            our_rank = sorted(vp.players, key=lambda p: p.score, reverse=True)
            our_pos = (
                next(
                    (i for i, p in enumerate(our_rank) if p.player_id == us.player_id),
                    0,
                )
                + 1
            )
            assessments.append(
                (
                    "Score",
                    50 if our_pos <= 2 else 25,
                    f"Rank #{our_pos} by score (met civs only)",
                )
            )

        # Sort by viability and display
        assessments.sort(key=lambda a: a[1], reverse=True)
        best = assessments[0]
        for vtype, viability, reason in assessments:
            bar = "#" * (viability // 10) + "-" * (10 - viability // 10)
            rec = " ** RECOMMENDED **" if vtype == best[0] and viability >= 30 else ""
            lines.append(f"  {vtype:12s} [{bar}] {viability}% — {reason}{rec}")

    return "\n".join(lines)


def narrate_notifications(notifs: list[lq.GameNotification]) -> str:
    if not notifs:
        return "No active notifications."

    action_required = [n for n in notifs if n.is_action_required]
    info_notifs = [n for n in notifs if not n.is_action_required]

    lines = []
    if action_required:
        lines.append(f"== Action Required ({len(action_required)}) ==")
        for n in action_required:
            hint = f"  -> Use: {n.resolution_hint}" if n.resolution_hint else ""
            loc = f" at ({n.x},{n.y})" if n.x >= 0 else ""
            lines.append(f"  * {n.message}{loc}{hint}")

    if info_notifs:
        if lines:
            lines.append("")
        lines.append(f"== Notifications ({len(info_notifs)}) ==")
        for n in info_notifs:
            hint = f"  -> {n.resolution_hint}" if n.resolution_hint else ""
            loc = f" at ({n.x},{n.y})" if n.x >= 0 else ""
            lines.append(f"  - {n.message}{loc}{hint}")

    return "\n".join(lines)


def narrate_move_discoveries(
    newly_revealed: list[tuple[int, int, dict]],
    total_new: int,
    *,
    zh: bool = False,
) -> str:
    """Narrate newly revealed tiles after a unit move.

    *newly_revealed* is a list of ``(x, y, metadata)`` for each tile that
    the engine had never revealed to this player before this move.
    *total_new* is the full count (may exceed len(newly_revealed) if some
    tiles lacked metadata).

    Returns empty string when nothing new was revealed.
    """
    if total_new == 0:
        return ""

    # Classify tiles as notable even when a village is the only landmark.
    notable: list[str] = []
    for x, y, m in newly_revealed:
        parts: list[str] = []
        terrain = m.get("terrain", "").replace("TERRAIN_", "").replace("_", " ").title()
        if m.get("hills"):
            terrain += " Hills"
        parts.append(terrain)
        if m.get("feature"):
            feat = m["feature"].replace("FEATURE_", "").replace("_", " ").title()
            parts.append(feat)
        is_notable = False
        if m.get("resource"):
            res = m["resource"].replace("RESOURCE_", "").replace("_", " ").title()
            cls = m.get("resource_class", "")
            marker = "*" if cls == "strategic" else "+" if cls == "luxury" else ""
            parts.append(f"[{res}{marker}]")
            is_notable = True
        if m.get("units"):
            for u in m["units"]:
                parts.append(f"**[{u}]**")
            is_notable = True
        if m.get("goody_hut"):
            parts.append(
                "**[部落村庄 · 进入可获奖励]**"
                if zh
                else "**[Tribal Village · GOODY_HUT]**"
            )
            is_notable = True
        if m.get("camp"):
            parts.append("**[Barbarian Camp!]**")
            is_notable = True
        if m.get("city"):
            parts.append(f"**[City: {m['city']}]**")
            is_notable = True
        if is_notable:
            notable.append(f"  ({x},{y}): {' '.join(parts)}")

    n_notable = len(notable)
    n_mundane = total_new - n_notable
    lines: list[str] = []
    if n_notable:
        lines.append(f"Revealed {total_new} new tiles ({n_notable} notable):")
        lines.extend(notable)
        if n_mundane > 0:
            lines.append(f"  + {n_mundane} mundane tiles")
    else:
        lines.append(f"Revealed {total_new} new tiles (no notable features)")
    return "\n".join(lines)
