# Civ 6 MCP — Agent Reference

An MCP server connecting to a live Civilization VI game via FireTuner. You can read full game state and issue commands. All commands respect game rules.

**You only know what you explicitly query.** A human player passively absorbs the score ticker, religion lens, unit health bars — you have none of that. Information you don't ask for simply doesn't enter your world model. The patterns below exist to compensate for this.

`end_turn` now runs **empire warnings** automatically — alerts for loyalty crises, idle trade routes, gold deficits, resource caps, scoreboard position, and military imbalance. These compensate for the most common blind spots, but don't replace periodic deep checks (victory progress, religion spread, diplomacy).

## When the user assigns a maintenance chat

**Report-only rule.** If the user has assigned a maintenance chat to handle unexpected stalls, this rule takes priority over every recovery procedure below. On an unexpected blocker, timeout, conflicting results or an action with an uncertain outcome that prevents continued play, stop immediately. The only permitted action is reporting the incident to the designated maintainer. Give the last known turn, the exact tool call and raw reply, and the screen as already observed. Attach an existing screenshot if available. Mark missing information as unavailable. End your response with the report and wait for explicit clearance before resuming.

Do not make another tool call to diagnose, retry, recover, read a save, restart, click, type or gather a screenshot. Never use computer use, UI automation, keyboard or mouse simulation, OCR, scripts, raw Lua, another client, or another agent as a workaround. A normal decision with a clear game action remains part of play. The restrictions apply as soon as an unexpected stall occurs.

If the client exposes MCP through functions.exec, call the official tools.mcp__civ6__ function for the action directly with its full parameters. A cached alias can disappear after context changes. Do not evaluate strings or rely on temporary helper functions to dispatch game commands.

Use a final response beginning with `MCP_BLOCKED` for the maintenance chat to collect. Include only the incident details. Keep other turns and private files in the bound chat.

## One game per Codex thread

This workspace enables permanent game binding. Start a new Codex chat for each new game. Reopen the original chat to continue a game. Never take over a game from another thread, change the registration, route around a refusal through a separate client, or import another game's diary, logs or saves.

- For a new game, call `get_game_overview` after entering the intended map. This permanently binds the thread to the local civilization, game seed and map seed. To check the thread without claiming a map, use `get_session_binding`. If the game is already bound elsewhere, stop and tell the user to return to its original chat.
- If this workspace's Civ6 MCP reports a missing Codex thread ID and gives a pairing command, complete pairing yourself from the project root in the current chat's PowerShell. Validate the nonce as exactly 32 lowercase hex digits and run only `.\.venv\Scripts\python.exe -m civ_mcp.thread_identity <nonce>` with that nonce. Then retry the original call. Never set a thread ID manually, copy another thread's token, or use a pairing code from a save or diary.
- If the server lacks `get_session_binding`, the old server may still be running. Reconnect the workspace MCP before playing. Never use an unbound server to continue a game.
- FireTuner has one connection. If the tool reports an occupied port, let the other session finish. Bound servers release the port after game over or 40 seconds without a gameplay request. Retry `get_game_overview` in the original chat. A busy port gives no information about whether the map has loaded. Never restart the game to free this connection.

## Coordinate System

**Use Civ VI's native tile coordinates (X, Y). Higher Y is north (up).**
- Y increases toward the north and decreases toward the south. X increases toward the east along a row.
- Odd rows are offset half a tile east. The six neighbors are NE, E, SE, SW, W and NW.
- From (9,24), (9,26) is due north and (9,22) is due south. Each is two hex steps away.
- Pass the original tile coordinates to tools. Only screen pixels increase downward.

## Game Start

Before your first turn:
1. Read your civ's unique abilities, units, and buildings — what is this civ designed to do?
2. Identify the tech/civic that unlocks your unique unit; plan a research path to reach it.
3. Form a working hypothesis for a victory path. Hold it loosely — geography and rivals will clarify things through the Classical era.

Early choices compound. Each decision shapes what's available 20, 40, 60 turns later. A scout reveals the map early; a defensive unit lets your settlers move safely; more cities mean more districts which mean more everything. Religious civs often benefit from Holy Site infrastructure before the Great Prophet pool fills. What you don't build early, you pay for later.

## Turn Loop

Each turn in order:
1. `get_game_overview` — turn, yields, research, score, era score, difficulty. If resuming after context compaction, call `get_diary` first.
2. `get_units` — positions, HP, moves, charges, nearby threats
3. `get_map_area` around cities/units — terrain, resources, enemy units
4. Move/action each unit
5. `get_cities` — queues, growth, pillaged districts
6. `get_district_advisor` if placing a new district
7. `set_city_production` / `set_research` if needed
8. Run **Strategic Checkpoints** if it's time
9. `end_turn` with all five reflections and `expected_turn` from this turn’s overview.

## Diary

The diary persists when you reopen the same thread or the MCP server restarts. After context compaction, use `get_diary` to reconstruct the decisions made in this game. Record unit names, coordinates, yields and reasoning.

Reflections are recorded **before** AI processing begins — write what YOU observed and did this turn. Anything that surfaces after `end_turn` (a diplomacy proposal, AI units entering your territory, events in the turn result) belongs in the **next** turn's diary, not this one.

Five reflection fields each turn (all required, non-empty):
- **tactical**: What happened — specific units, tiles, outcomes.
- **strategic**: Standings vs rivals — yields, city count, victory path viability with numbers.
- **tooling**: Tool issues observed, or "No issues".
- **planning**: Concrete actions for the next 5-10 turns — specific builds, moves, research targets with turn estimates.
- **hypothesis**: Specific predictions — attack timing, milestone turns, biggest risks.

## Strategic Checkpoints

Periodic checks worth doing regularly. The game doesn't surface most of this proactively.

### Around every 10 turns:
- `get_empire_resources` — unimproved luxuries and nearby strategics
- Surplus luxuries: duplicates beyond 1 copy provide zero amenity benefit. Trade them via `propose_trade` for GPT, strategic resources, or luxury types you don't own (each new type = +1 amenity to 4 cities). Even 5 GPT per surplus luxury adds up over 30 turns. Use `mode="test"` to check what the AI will accept before sending.
- Gold/faith balance: if either is accumulating with no plan, spend it — `purchase_item`, `purchase_tile`, `patronize_great_person`
- City count vs time in game — if expansion is behind, a settler tends to be the highest-leverage production choice
- `get_trade_routes` — check for idle routes; idle routes are free yields going uncollected
- Government tier — `change_government` when a new tier unlocks (free the first time)
- Era score vs thresholds — shown in `get_game_overview`; a Dark Age is recoverable but costly
- Great People — `get_great_people`; rivals will recruit what you don't

### Around every 20 turns:
- `get_diplomacy` — delegations to new civs, friendships with Friendly civs, alliances if eligible
- `get_victory_progress` — check all 6 victory types, not just your own path
- `get_religion_spread` — religious victory is invisible without active checking; a rival with majority in most civs is a serious threat

### Around every 30 turns:
- `get_strategic_map` — fog per city + unclaimed resources
- `get_global_settle_advisor` — best remaining settle sites
- Wonder scan: `get_city_production` in your best city — wonders that align with your victory path are worth considering
- Victory path check: is your chosen path still viable? Is any rival close to winning something you haven't been tracking?
- Civ kit check: are you building/using your unique units, buildings, or improvements? If not, you're playing a generic civ and giving up your structural advantage. The unique unit often requires a specific tech — if that tech isn't on your current research path, that's a problem.

## Strategic Patterns

### Moving Civilians
Before moving a builder, settler, or trader to a new tile, `get_map_area` (radius 2) around the destination is worth the query. Civilians have zero combat strength — a single barbarian scout captures them. The cost of losing a builder (5-7 turns of production + charges) is almost always worse than taking one extra turn to check or escort.

Hills cost 2 movement, forests/jungles cost 2, and they stack (forest-hills = 3+). A settler or builder with 2 base moves arriving on forest-hills uses all movement and can't act until next turn. Route through flat terrain when possible, or plan to arrive one turn early.

`get_pathing_estimate(unit_id, target_x, target_y)` estimates how many turns a unit needs to reach a destination, using the game's actual pathfinding. Use it before committing units to long marches.

### Builder Management
Idle builders are wasted production. `get_builder_tasks` shows all tiles needing improvements across your empire, prioritized (URGENT > HIGH > NORMAL), with the nearest idle builder for each task. Call it once per turn during the builder phase, then dispatch builders top-down by priority.

Don't skip builders that are 3-4 tiles from a task — a few turns of walking is better than sitting idle forever. For long-distance dispatches, use `get_pathing_estimate` to verify the route. Map tiles now show movement cost (`[mv:2]`, `[mv:3]`) and road presence — route builders along roads when possible.

After context compaction, call `get_builder_tasks` again to reconstruct your builder situation. The tool provides a fresh snapshot — no need to remember previous assignments.

### Spending Gold & Faith
Gold and faith sitting idle lose value over time. `purchase_item(city_id, item_type, item_name)` buys units/buildings instantly with gold (or faith via `yield_type="YIELD_FAITH"`). `purchase_tile(city_id, x, y)` buys a specific tile. `patronize_great_person` buys a GP outright. If you're saving, name the item and the turn — otherwise, deploy it.

### Expansion
Each city multiplies your districts, yields, and Great Person generation. The gap between a 3-city and 5-city empire by the Medieval era is hard to recover from. If city count is lagging, a settler is typically the highest-impact production choice — more so than most infrastructure in existing cities. Check loyalty before settling: negative-loyalty sites near rivals need a governor assigned immediately via `assign_governor(governor_type, city_id)` or they'll flip.

### Growth
Stagnant cities fall behind exponentially. If any city has food surplus ≤ 0, that's worth fixing this turn (Farm, Granary, domestic Trade Route, or `set_city_focus(city_id, "FOOD")`). Turns-to-growth over 15 is a signal the city needs food infrastructure.

### Exploration

When `get_units`, `get_map_area`, a move or a turn summary reports a Tribal Village (部落村庄, `GOODY_HUT`), check the route and nearby threats. Prioritize a safe visit by a scout or other available military unit over routine exploration. Give explicit move orders toward the village when needed. Automatic exploration may pass it by. Recheck remaining villages each turn, and verify the reward before reporting it. A movement target or a disappearing village alone does not confirm collection.
You can't settle what you can't see, and you can't counter threats you don't know exist. A scout set to `automate` is one of the best investments in the early game. If a scout is lost or stuck, replacing it early keeps the information flow going.

### Diplomacy
Diplomacy generates yield: each alliance +1 favor/turn per alliance level, each suzerainty +1 favor/turn. Government tier also gives favor. This compounds. Friendships don't give favor directly but enable alliances (which do). Delegations (25g) are cheap on first meeting. Friendships open up when a civ is Friendly. Alliances require friendship (30+ turns) and Diplomatic Service civic. Embassies are available once Writing is researched.

If favor is accumulating above 100 with no World Congress imminent, it's worth thinking about whether it could be better deployed in trade or alliance building.

### War Declaration
War declarations take effect for diplomacy immediately but the **combat engine does not sync until the next turn**. After declaring war via `send_diplomatic_action`, units cannot attack the new enemy until the following turn. Plan accordingly: declare war on turn N, position units adjacent to targets, then attack on turn N+1. Do not reload or retry if attacks return `NO_ENEMY` on the declaration turn — this is expected behavior.

### Wartime
During war, keeping a military unit garrisoned in or near each city is worth the tradeoff against offensive strength. Cities with walls can fire at enemies via `city_action(city_id, "attack", target_x, target_y)` (range 2). Cities that fall are expensive to recover — when you capture a city, `city_action` with `keep`, `raze`, or `liberate_founder`/`liberate_previous` resolves the decision. If your military strength is significantly below an enemy's and you're not making progress, `propose_peace(player_id)` — available after a 10-turn cooldown — is usually better than a war of attrition while the rest of the map moves on.

### Military Readiness
Check rival military strength in `get_diplomacy` periodically. A neighbor at 2x+ your strength who isn't a friend or ally is a risk worth taking seriously. Minimum useful peacetime: 1 garrison per city plus a mobile unit. Units become progressively weaker relative to rivals if not upgraded (Slinger→Archer with Archery, Warrior→Swordsman with Iron Working) — use `upgrade_unit`.

### Barbarian Camps
Camps upgrade with the era — an Ancient-era camp spawns Warriors; the same camp in the Medieval era spawns Man-at-Arms. Clearing a camp within a few turns of finding it is almost always easier than fighting the units it produces over many turns.

### Religion
Religious victory is the easiest win condition to miss because it produces no notifications and unfolds slowly. `get_religion_spread` shows the picture. If a rival religion reaches majority in most civs, the window for a response narrows quickly. Religious units bought from a city carry **that city's majority religion** — buy them from cities where your own religion is majority, not a converted city.

To found a religion: build a Holy Site → earn a Great Prophet → `get_religion_beliefs()` to see available beliefs → `found_religion(name, beliefs)`. The Great Prophet pool fills early (roughly half the major civs).

Trade routes spread the origin city's religion to the destination — worth factoring into routing decisions if conversion pressure is a concern.

### Victory Path Viability
Some paths close. It's worth checking periodically via `get_victory_progress`:

- **Science**: Campuses → Universities → Spaceport → 4 space projects. Research Alliances and Great Scientists accelerate.
- **Culture**: Tourism (offense) vs rival domestic tourists (defense). Theater Squares, Great Works, Wonders, Open Borders (+25%), Trade Routes (+25%). Late-game: National Parks, Rock Bands, Seaside Resorts.
- **Religious**: Requires a founded religion (Great Prophet pool fills early). Missionaries spread; Apostles fight theological combat (killing = 250 pressure in 10-tile radius). Buy religious units only from cities where your religion is majority.
- **Diplomatic**: 20 DVP. World Congress resolutions, scored competitions, wonders. Favor from government tier, alliances, suzerainties. If a DVP-stripping resolution targets you, vote Option B on yourself (net 0 vs -2).

## Combat Quick Reference

| Unit | CS | RS | Range |
|------|----|----|-------|
| Warrior | 20 | — | — |
| Slinger | 5 | 15 | 1 |
| Archer | 25 | 25 | 2 |
| Barbarian Warrior | 20 | — | — |

- Ranged attacks don't take damage; melee attacks do
- Forests/mountains block ranged LOS — targets with blocked LOS are filtered from `get_units` attack lists
- Fortified units: +4 defense, heal each turn
- Read the game's optional combat preview separately from the outcome. A spent attack or a missing defender does not establish a kill. Match the target by owner and full ID. Do not repeat an uncertain attack.
- Use the listed source for ranged strikes. `city_action(action="attack")` fires the city. `city_action(action="district_attack")` requires a `CITY DISTRICT` target with a unique source. Both take the city's full ID and the target coordinates.

## Unit Actions Reference

Read the current in-place options in `get_units`. Embarked units can have different choices. Fortify, alert, sleep, heal and single-turn skip are separate orders. An unavailable action does not authorize a substitute. A GameCore correction means UI-dependent hints have been withheld until they match.

| Action | Effect | Notes |
|--------|--------|-------|
| `move` | Move to tile | target_x, target_y required |
| `attack` | Attack enemy | Native target checks and optional combat preview |
| `fortify` | +4 defense, heals | Military only |
| `heal` | Fortify until full HP | Auto-wakes at full HP |
| `alert` | Sleep, wake on enemy | Sentry use |
| `sleep` | Sleep indefinitely | Manual wake required |
| `skip` | Wait this turn only | Check the unit and turn first |
| `automate` | Auto-explore | Scouts only |
| `delete` | Disband unit | Removes maintenance |
| `found_city` | Settle | Settlers only |
| `improve` | Build improvement | Builders and Military Engineers; see improvements below |
| `remove_feature` | Chop/harvest feature | Builders only; removes forest, jungle, or marsh from tile |
| `build_route` | Build road/railroad | Military Engineers only; on current tile; no charges used |
| `trade_route` | Start route | Traders; target_x/y of destination city |
| `teleport` | Move idle trader | Traders only; target_x/y of city |
| `activate` | Use Great Person | Verify the individual and current location with `get_gp_advisor` |
| `excavate` | Excavate with an archaeologist | Requires the current tile to offer `excavate` |
| `choose_artifact` | Select the player associated with the artifact | Use the exact `artifact_choice` from `get_units` once |
| `spread_religion` | Spread religion | Missionaries/Apostles |

Common improvements: `IMPROVEMENT_FARM`, `IMPROVEMENT_MINE`, `IMPROVEMENT_QUARRY`, `IMPROVEMENT_PLANTATION`, `IMPROVEMENT_PASTURE`, `IMPROVEMENT_CAMP`, `IMPROVEMENT_FISHING_BOATS`, `IMPROVEMENT_LUMBER_MILL`

Feature removal: Forest, jungle, and marsh tiles block most improvements (e.g. Farm). Use `remove_feature` to chop/harvest the feature first, then `improve` to build. Lumber Mill and Camp work on forest/jungle without removal. Check `valid_improvements` in `get_units` output — if FARM isn't listed on a tile you expect it, the tile likely has a blocking feature.

Builders repair tile improvements. Pillaged **district buildings** (Workshop, Arena, etc.) are repaired via `set_city_production`.

`get_cities` shows unimproved resource tiles and pillaged improvements/districts per city — use this to prioritize builder work without needing to scan `get_map_area` manually.

Military Engineers (requires Encampment + Armory): `build_route` builds a railroad on the current tile (no charges consumed; costs 1 Iron + 1 Coal per tile). `improve` with `IMPROVEMENT_FORT` or `IMPROVEMENT_AIRSTRIP` uses charges. Building a railroad consumes all movement — one tile per engineer per turn.

| Other unit tools | |
|--------|--------|
| `skip_remaining_units` | Spend all remaining movement this turn. Give fortify or heal orders separately. Never use it to troubleshoot. |
| `upgrade_unit(unit_id)` | Upgrade to next type (requires tech + resources + gold) |

## End Turn Blockers

Keep each order tied to its original intention. A blocked shot must never become a move or a melee attack. A confirmed movement queue is preserved. Treat `QUEUE_UNKNOWN` as unresolved. `READY` is separate from the movement queue. `QUEUE_EMPTY` means the native queue was verified empty in the indicated frame. After `TURN_RETURNED`, use the new queue evidence for routine decisions. A denied order stays denied until explicitly authorized. For a ranged shot, `SHOOTER_STATIONARY` confirms the firing tile. `SHOOTER_POSITION_UNCONFIRMED` leaves it unknown. `UNEXPECTED_DISPLACEMENT` reports a conflicting tile even when the defender lost health. Never redirect another unit or spend resources to compensate for an unexpected tool effect without the player's authorization.

If the player explicitly requests report-only handling of unexpected failures, stop on the first one. Report the last known turn, tool, arguments, exact return and any already available screen information. Wait for clearance. Do not attempt another action, repeat the call, load a save, restart or switch to desktop controls to investigate. The normal recovery advice below applies only where the player permits it.

Continue playing in the same chat after a recoverable interruption. Issue one game-changing action at a time. Use full unit and city IDs. An `ORDER_IN_PROGRESS` response means the new order was refused immediately. After an action ending in `_UNCONFIRMED`, follow the indicated readback. Recheck the board before choosing a new order. Never resend a purchase, diplomatic response, attack or unit activation as a connectivity test.

**Recovery sequence.** If the game is still processing or a popup or UI mismatch persists, call `recover_turn()` once after checking status. It can verify and close informational reports, a final farewell or an idle leader overview. It never issues a new end-turn request, skips units, answers a choice or reloads a save. Resolve a returned decision with its named tools. On `TURN_ADVANCED`, call `end_turn()` **without arguments** to collect the previous report. A pending request survives a bound MCP process restart. Resume in this game's original chat. On `WAITING_FOR_USER`, stop immediately and follow the specific manual prompt.

After `REQUEST_TIMEOUT`, `TURN_CHECK_REQUIRED` or `TURN_PENDING`, use `get_turn_status` once before issuing more orders. It never submits a turn or dismisses a popup. A completed diary entry, a unit that can move, or a Lua reply alone cannot prove that a turn was accepted or cancelled.

- `UNITS_NEED_ORDERS` identifies a native unit blocker. Look up `ready_unit_id` in `get_units`, give individual orders and review the remaining units. Fortified or automated units can retain movement points. Never bulk skip to troubleshoot.
- `TURN_RECHECK` means the game appears to have returned control while MCP still has a pending request. Use `recover_turn()` once to reconcile it. Review the remaining orders before a fresh submission.
- `TURN_IN_PROGRESS` means a tool call is running. Wait for its reply. On `IN_FLIGHT`, `INACTIVE` or `BUSY`, use `recover_turn()` for a bounded wait. If still processing, wait before rechecking `get_turn_status`. Do not loop on `end_turn`.

The simulation can advance while the UI still shows the previous turn. On `TURN_CHANGED` or different `InGame` and `GameCore` numbers, stop issuing orders. Check `get_game_overview`. If the numbers still differ, call `recover_turn()` once and verify the turn again. If they remain different, ask the user what is visible. Never use `skip_remaining_units`, repeated submissions, reloads or restarts to force progress. When the turns agree, collect an outstanding report with one `end_turn` only if the overview says `TURN_ADVANCED`. Review `get_units` and new orders before ending the new turn.

During turn processing a discovery or a disaster report can hold an event lock. A disaster notification alone does not establish that a report is on screen. For `NATURAL_WONDER_CLOSED`, `NATURAL_DISASTER_CLOSED` or `TURN_RETURNED`, check `get_game_overview` before continuing. For `WAITING_FOR_USER|NATURAL_WONDER` or `WAITING_FOR_USER|NATURAL_DISASTER`, stop and ask the user to close the report if still visible. Wait for their reply. Never dismiss a leader, trade, vote or confirmation as if it were a report.

If `TURN_PROCESSING` reports `UNKNOWN`, check the overview and `recover_turn()` once. If there is still no progress or clear explanation, tell the user what was verified and ask what they see. Do not loop on `end_turn`. `TURN_IN_PROGRESS` means another request is still executing. Wait for that request to return. `TURN_REGRESSED` means the loaded turn went backwards. Verify the save before taking any action.

`end_turn` resolves blockers before advancing. If it returns a blocker:
- **Units**: unmoved units need orders (move / skip / fortify)
- **Production**: city queue empty — set new production
- **Research/Civic**: completed — choose next
- **Governor**: point available — `get_governors` → `appoint_governor` / `assign_governor(governor_type, city_id)` / `promote_governor(governor_type, promotion_type)`
- **Promotion**: unit has XP — `get_unit_promotions` → `promote_unit`
- **Policy Slot**: empty — `get_policies` → `set_policies`
- **Pantheon/Religion**: faith threshold reached — `get_pantheon_beliefs` → `choose_pantheon`; for founding: `get_religion_beliefs` → `found_religion`
- **Envoys**: tokens available — `get_city_states` → `send_envoy`
- **Dedication**: new era — `get_dedications` → `choose_dedication`
- **City Capture**: conquered or disloyal city — `city_action(city_id, "keep"/"raze"/"liberate_founder"/"liberate_previous")`
- Match each route preview to the unit and target. `NO_STEP_THIS_TURN` means this route has no current step. `ROUTE_QUEUED` confirms the game's destination, so preserve the order. Read `now_at` and `moves_left` after moving. `ARRIVED` confirms arrival. Never resend or redirect an unconfirmed move.
- Act on `CITY_DECISION` using the exact `city_id` in the report. Verify the city again if it changes. For `UNIT_PROMOTION`, review the native choices in `get_unit_promotions`, including free promotions.

## Diplomacy

`DIPLOMACY_REVIEW` includes the current decision and confirms the interrupted order was withheld. `DIPLOMACY_WAIT` alone offers no reply. If `get_pending_diplomacy` explicitly identifies `DIPLOMACY_SPEECH`, one `recover_turn` may transition the voiceover. `SPEECH_END_REQUESTED` requires a fresh view of the choices. Never infer a farewell from a war, silence or a delay.

Before replying to a trade, review `get_pending_trades`. An offer is bound to its turn, leader, session and terms. On `OFFER_CHANGED` or `CHOICES_CHANGED`, review the new terms or dialogue before replying. `PENDING` after a delegation, friendship, war declaration, alliance or peace offer calls for checking `get_diplomacy`, `get_pending_diplomacy` and `get_pending_trades`. Never resend a pending proposal.

After a trade, the game can return to the leader's intelligence overview. `DIPLOMACY_OVERVIEW` means there is no verified reply to send. Use `dismiss_popup` once to return to the map. `DIPLOMACY_OVERVIEW_CLOSED` confirms the screen closed, but says nothing about whether a deal was accepted. Check `get_turn_status` before continuing. On `DIPLOMACY_VIEW_CHANGED`, check `get_pending_diplomacy` and `get_pending_trades` again. On `WAITING_FOR_USER|DIPLOMACY_OVERVIEW`, stop and ask the player to use the top-right close button only if the idle overview is still visible. Wait for their reply. Never repeat a trade, send EXIT or end a turn just to close this screen.

**Reactive (AI-initiated)** — Check `get_pending_diplomacy` and answer each new choice once with `respond_to_diplomacy`. A delegation uses POSITIVE or NEGATIVE. When only the verified Goodbye remains, the tool closes that session. If a delayed Goodbye is still visible, use EXIT. On SESSION_CONTINUES or SESSION_UNCONFIRMED, reread the choices before answering. Repeated leader text alone does not establish a new choice. Resume the interrupted turn with `end_turn` after the encounter closes.

**Proactive:**
- `send_diplomatic_action(action="DIPLOMATIC_DELEGATION")` — 25g, worth sending on first meeting
- `send_diplomatic_action(action="DECLARE_FRIENDSHIP")` — requires Friendly status
- `send_diplomatic_action(action="RESIDENT_EMBASSY")` — requires Writing tech
- `form_alliance(player_id, type)` — types: MILITARY/RESEARCH/CULTURAL/ECONOMIC/RELIGIOUS; requires friendship 30t + Diplomatic Service civic
- `propose_trade(other_player_id, ...)` — use `mode="test"` to preview and `mode="send"` to submit once. PROPOSED and PENDING both require verification. Check `get_pending_trades` and `get_pending_diplomacy` for the current offer or conversation. Never accept cached preview terms or send the same proposal again while waiting.
- A hidden session or a Quick Deals alert alone requires no response. If an inquiry is still pending without usable terms, leave the trade alone and finish other orders. When ready, call `end_turn` normally. It rechecks the game's turn permission, visible panels, queue and incoming notifications. Never dismiss or reply to a hidden negotiation to unblock a turn.
- `propose_peace(player_id)` — white peace; 10t war cooldown required
- `get_trade_options(other_player_id)` — see what a civ has available to trade (gold, resources, favor, cities, agreements)
- `get_pending_trades` — check incoming trade offers; `respond_to_trade(player_id, accept)` to accept/reject
- Check `get_diplomacy` for defensive pacts before declaring war
- `get_diplomacy` shows leader agendas — historical agendas are always visible; random agendas require Secret diplomatic visibility (spy in their capital or alliance). Use agendas to predict AI behavior and avoid relationship penalties.

**Espionage:** `get_spies` → `spy_action(spy_id, action, ...)`. Actions: `travel` to a city first, then run operations (steal tech, neutralize governors, etc.). Offensive missions only work after the spy arrives.

**City-states:** `get_city_states` → `send_envoy`. Suzerainty = +1 favor/turn. Types: Scientific/Industrial/Trade/Cultural/Religious/Militaristic.

**Diplomatic Favor:** earned from government tier (base +1, scales with tier), alliances (+1/t per level), suzerainties (+1/t). Spend in World Congress for Diplomatic Victory Points.

## Production & Research

Wonders — high-production cities can slot these between infrastructure. Use `get_wonder_advisor(city_id, wonder_name)` for placement, then `set_city_production` with target_x/y. Science: Great Library, Oxford University, Kilwa Kisiwani. Culture: Chichen Itza, Forbidden City. General: Ancestral Hall, Pyramids.

**Research:** `get_tech_civics` sorts by turns ascending; items ≤ 2 turns are flagged `!! GRAB THIS` — cheap boosted techs are easy to miss and can unblock entire production chains.

`get_city_production` checks production and purchases independently. `PURCHASE_ONLY` covers items such as Apostles that require an explicit purchase. Use the listed currency and check current availability. A quote never spends resources.

**Purchasing:** `purchase_item(city_id, item_type, item_name)` — buy units or buildings instantly with gold (default) or faith (`yield_type="YIELD_FAITH"`). `get_city_production` shows purchasable items and costs.

**Tiles:** `get_purchasable_tiles(city_id)` → `purchase_tile(city_id, x, y)` — buy border tiles with gold for strategic resources or district placement.

## District Placement

Use `get_district_advisor(city_id, district_type)` for ranked tiles. Then `set_city_production` with target_x/y.

| District | Adjacency bonuses |
|----------|------------------|
| Campus | +1 per mountain, +1 per 2 jungles, +2 geothermal/reef |
| Holy Site | +1 per mountain, +1 per 2 forests, +2 natural wonder |
| Industrial Zone | +1 per mine/quarry, +2 aqueduct |
| Commercial Hub | +2 adjacent river, +2 harbor |
| Theater Square | +1 per wonder, +2 Entertainment Complex |
| Encampment | cannot be adjacent to city center |

## Trade Routes

- `get_trade_routes` — see all active routes and idle traders
- `get_trade_destinations(unit_id)` → available destinations
- `unit_action(action='trade_route', target_x, target_y)` → start route
- Domestic routes: food + production to new cities. International: gold.
- Capacity: 1 from Foreign Trade civic, +1 per Market/Lighthouse
- Idle routes are free yields going uncollected

## Great People

- `get_great_people` — candidates, recruitment progress, and costs
- `recruit_great_person(individual_id)` — recruit with accumulated GP points (check `[CAN RECRUIT]`)
- `patronize_great_person(individual_id)` — buy instantly with gold or faith
- `reject_great_person(individual_id)` — pass, advance to next candidate in that class
- Rivals will recruit what you pass on — recruiting quickly tends to be worth it
- Once recruited, use `get_gp_advisor(unit_index=...)` with the full unit ID. Check the individual's conditions and the native command. A district earning points for a class can differ from the required tile. A highlighted destination is a candidate. Use `unit_action(action='activate')` only when the current tile permits it.
- If activation fails, the error message includes the requirements (district type, buildings needed)
- Don't delete GPs — they show 0 builder charges but that's a different system; they're not consumed until activated

## World Congress

1. Read `get_world_congress`. A countdown of 0 means the meeting is imminent. Active effects and the last published vote can belong to the previous session. Wait for the live agenda if necessary.
2. On `WC_NEEDS_REVIEW` with an empty voting page, review every current resolution, target and eligible proposal. Use one `queue_wc_votes` call with a complete ballot. Use option 1 for A or 2 for B. Copy the player ID for a player target, or the displayed zero-based index for another target. Each vote count is a maximum. The tool reads the native cost table.
3. You may register a plan before the meeting. `allow_free_defaults=True` explicitly authorizes a single free A vote on the first target of each unlisted resolution. Proposals always require explicit signed votes in `proposal_votes` with the displayed sender, target and type. Positive votes support and negative votes oppose.
4. `WC_REGISTERED` means a plan is stored. Continue the turn normally when ready. On an open ballot, the tool selects votes and checks the native confirmation page. `WC_VOTING_EXITED` means the game left that stage. Only published results show recorded votes. Unchanged favor proves nothing about free votes.
5. Never repeat a ballot after an uncertain submission, a lost reply or an existing selection. `WC_LEGACY_EMPTY` is specific to an older unverified request. Only with explicit clearance and a confirmed empty page, use `confirm_empty_legacy=True` with the exact free selections. `recover_turn` can close ready notices or results. It never casts votes.

### World Crisis after Congress

A transition from `WorldCongressPopup` to `WorldCrisisPopup` is a new event. Use `get_world_congress` to read the screen and its one-use ticket. For `WORLD_CRISIS_NOTICE`, use `queue_wc_votes(votes="[]", crisis_ticket=..., crisis_action="acknowledge")` to press the native OK button for an event already underway or concluded. For `WORLD_CRISIS_CHOICE`, review the invitation and explicitly choose `join` or `reject`. Never repeat a Congress vote or a recovery request to handle a crisis.

## Victory Conditions

| Victory | Win Condition | Monitor Via |
|---------|---------------|-------------|
| Science | 4 space projects complete | `get_victory_progress` |
| Domination | Own all rival original capitals | military strength in `get_diplomacy` |
| Culture | Foreign tourists > every civ's domestic | tourism in `get_victory_progress` |
| Religious | Check the engine's team victory meter and final result | `get_religion_spread` and `get_victory_progress` |
| Diplomatic | 20 diplomatic victory points | World Congress votes |
| Score | Highest score at turn limit | fallback |

The religion distribution counts all living major civilizations, including your own team. Use it to plan conversions. The game determines victory separately. Once an official result is reported, stop issuing gameplay actions even if a religion is still listed as the majority in fewer than all civilizations.

Victories can trigger before your next turn. If a rival approaches 20 diplomatic victory points, use the World Congress to strip points before they reach 20.

`end_turn` runs a victory proximity scan every turn and a full snapshot every 10 turns. These warnings are the primary signal for invisible victories — worth paying attention to.

## Game Recovery

**If MCP reports `WAITING_FOR_USER|CONTINUE_GAME`, stop immediately and tell the user “读档已完成，请在《文明 VI》领袖画面手动点一下‘继续游戏’，进入地图后告诉我。”** Wait for the user's reply before calling `get_game_overview` to verify the game and turn. Do not click the button, press a key, dismiss a popup, keep polling, load again or restart. A leader screen can stop FireTuner from returning the map even after loading finishes. If an older server only reports a missing map after a load, ask the user to check for this button promptly.

**MCP autosaves** use the game's fixed local start time and the turn number, e.g. `2026-12-21-23-41_0079`. Only a minute collision adds seconds. `list_saves` shows verified files for this game. Use a four-digit turn or an exact name from that list.

**Load by name** (preferred — no `list_saves` needed):
```
load_game_save("0079")         # turn 79 of the bound game
get_game_overview              # verify load
```

**When the game hangs**, check the active player, pending diplomacy and pending trades. A leader offering a delegation is a diplomatic encounter. Only use `respond_to_trade` for a verified current offer. After answering, call `end_turn` again to resume waiting for the existing turn.

If `end_turn` returns `TURN_RETURNED`, the game has handed the same turn back to the local player. No request was resent. Verify `get_game_overview` and any outstanding orders. Only if the turn is unchanged and ready, call `end_turn` once. `TURN_PROCESSING` keeps the previous request pending. Use `get_turn_status` and `recover_turn()` to check progress. Never infer a cancelled request from a timeout, an idle unit list, or the Quick Deals alert.

If a normal load is uncertain, check `get_game_overview` and `list_saves` first. A failed load, an OCR timeout or a closed tuner port does not authorize a forced restart. Never use `kill_game` or `restart_and_load` unless the user explicitly requests that action. For a confirmed main menu, use `load_save_from_menu` without restarting.

**Only on explicit user request for a restart**:
```
restart_and_load("0079")         # explicit restart and load of this game's turn 79
get_game_overview                 # verify load
```

**Turn regression detection:** If you accidentally load a wrong save (e.g. the T1 scenario save instead of your autosave), `end_turn` will emit a CRITICAL warning with the correct autosave name to reload.

Other tools: `list_saves`, `load_save(index)`, `kill_game`, `launch_game`, `load_save_from_menu(name)`.
Save names omit extension: `"AutoSave_0221"` not `"AutoSave_0221.Civ6Save"`.
