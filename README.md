# civ6-mcp-isol

**English** · [Simplified Chinese](README_CN.md)

Let an AI agent play Civilization VI through the [Model Context Protocol](https://modelcontextprotocol.io/). The agent reads the map, issues orders, negotiates with other leaders, and ends turns through the game's Lua interfaces. You can watch it play or ask for advice before making a move.

This edition builds on [lmwilki/civ6-mcp](https://github.com/lmwilki/civ6-mcp). Its main addition is **one game per Codex chat**. Reopen a chat to resume its diary and saves, or start a new chat for a fresh game. It also adds Simplified Chinese support and checks for interrupted turns, hidden trade sessions, and discovery popups.

## What the agent can do

The default server exposes 78 tools. Bound mode replaces `run_lua` with `get_session_binding`.

In a bound chat, `get_session_binding` compares the Python sources at startup with the current files. `SOURCE_CHANGED` means the files changed after startup. Reconnect just that chat's MCP when idle to load the changes. The check does not claim a map.

| Area | Examples |
| --- | --- |
| Exploration and combat | Inspect terrain and resources, locate tribal villages, move and upgrade units, estimate combat, and fight. |
| Cities and expansion | Compare settlement sites and district locations, set production, manage citizens, and spend gold or faith. |
| Research and government | Choose technologies and civics, change policies, appoint governors, and select dedications. |
| Diplomacy and trade | Answer leaders, exchange delegations, form alliances, seek peace, preview deals, and manage trade routes. |
| Religion and victory | Choose beliefs, track religious spread, recruit Great People, vote in the World Congress, and monitor victory progress. |
| Game management | Launch the game, list and load saves, resume a session, and review turn reports. |

`end_turn` compares snapshots before and after the turn. Its report highlights changes such as damaged units, city growth, completed production, and threats near your cities.

## Quick start

You need Civilization VI on Steam, Python 3.12 or later, [uv](https://docs.astral.sh/uv/), and an MCP client. The guide assumes Gathering Storm. Some tools depend on expansion features.

### 1. Prepare Civilization VI

| Setting | Recommended value | Why |
| --- | --- | --- |
| Tuner | Enabled | Opens the FireTuner connection on TCP port `4318`. **Enabling it disables achievements.** |
| Auto End Turn | Disabled | Gives the agent time to resolve orders and check for outstanding decisions. |
| Display mode | Windowed | Lets you watch the game and supports menu automation using optical character recognition (OCR). |

**Windows.** Enable the tuner in the gameplay options and run the server on Windows. Avoid WSL for the connection. The [upstream Windows setup report](https://github.com/lmwilki/civ6-mcp/issues/20) describes a working Steam installation without the SDK. For the optional FireTuner GUI, install *Sid Meier's Civilization VI SDK* under Steam's Library → Tools.

**macOS and Linux.** Set `EnableTuner 1` in the appropriate `AppOptions.txt` file.

| Platform | File |
| --- | --- |
| macOS | `~/Library/Application Support/Sid Meier's Civilization VI/Firaxis Games/Sid Meier's Civilization VI/AppOptions.txt` |
| Linux | `~/.local/share/aspyr-media/Sid Meier's Civilization VI/AppOptions.txt` |

On Linux, use the native game build and an X11 session for menu automation. The upstream setup does not support Proton or Wine.

Restart the game after changing the tuner setting. **FireTuner accepts one client at a time.** Close `FireTuner.exe` and any standalone connection test before starting a session.

### 2. Install this edition

```bash
git clone https://github.com/museism/civ6-mcp-isol.git
cd civ6-mcp-isol
uv sync --locked
```

The repository is named `civ6-mcp-isol`. The Python package remains `civ6-mcp` and the server command is `civ-mcp`.

For menu automation, use the command for your platform in the cloned directory.

| Platform | Command |
| --- | --- |
| Windows | `uv sync --locked --extra launcher-windows` |
| macOS | `uv sync --locked --extra launcher-macos` |
| Linux | `uv sync --locked --extra launcher-linux` |

On Ubuntu or Debian, also run `sudo apt install xdotool tesseract-ocr`. Windows uses the system OCR language. Check that Simplified Chinese OCR is available if the game uses Chinese menus.

### 3. Check the connection

For a first-time setup, load a map and run this test before opening the MCP client.

```bash
uv run --no-sync python scripts/test_connection.py
```

Look for `GameCore_Tuner`, `InGame` and the current turn number. A successful handshake at the main menu only confirms that the port is reachable. Wait until the map is visible before testing gameplay.

### 4. Connect your MCP client

#### Codex with game binding

Create or update the `[mcp_servers.civ6]` section in the project's `.codex/config.toml`. Replace both example paths with your absolute paths. This Windows example uses the environment installed above.

```toml
[mcp_servers.civ6]
command = 'C:\Projects\civ6-mcp-isol\.venv\Scripts\civ-mcp.exe'
cwd = 'C:\Projects\civ6-mcp-isol'
startup_timeout_sec = 30
env_vars = ["CODEX_THREAD_ID"]
env = { PYTHONUTF8 = "1", CIV_MCP_BIND_SESSION = "1", CIV_MCP_AUTO_RECOVER = "0" }
```

On macOS or Linux, set `command` to the absolute path of `.venv/bin/civ-mcp`. For a Simplified Chinese overview, add `CIV_MCP_LANGUAGE = "zh-Hans"` inside the same `env` table. Reconnect the MCP server after changing the configuration or updating the code.

#### Other clients

Claude Code and Gemini CLI can use the included [Claude configuration](.mcp.json) and [Gemini configuration](.gemini/settings.json) from the repository root. These configurations start a standard server without Codex chat binding.

For Claude Desktop, edit `~/Library/Application Support/Claude/claude_desktop_config.json` on macOS or `%APPDATA%\Claude\claude_desktop_config.json` on Windows. Merge the following entry and replace the project path.

```json
{
  "mcpServers": {
    "civ6": {
      "command": "uv",
      "args": ["run", "--no-sync", "--directory", "/path/to/civ6-mcp-isol", "civ-mcp"]
    }
  }
}
```

Other clients can launch `uv run --no-sync civ-mcp` in the repository root and communicate over stdio using JSON-RPC.

### 5. Start a game

Open the intended map and start a new chat. For a first check, try this prompt.

> Read the game overview, list my units and cities, and suggest a plan for the next five turns. Wait for my approval before issuing orders.

In bound mode, **the first `get_game_overview` permanently links the chat to the loaded game**, even when you only ask for advice. Use `get_session_binding` to inspect the chat without claiming a map.

## One game per Codex chat

With `CIV_MCP_BIND_SESSION=1`, each chat can own one game and each game can have one owner.

- **Start another game** in a new chat. **Resume a game** in its original chat. The server reuses the diary and logs across restarts. Call `get_diary` to recover the plan.
- The local civilization, game seed, and map seed identify a game. Reusing all three makes a new map look like the original. The registry lives in `~/.civ6-mcp/bindings.sqlite3`. MCP offers no tool to transfer ownership.
- Codex supplies a thread ID. If the server does not receive it, the agent can follow the one-time pairing instructions in [AGENTS.md](AGENTS.md) from the current chat. Never copy the ID from another chat.
- A bound server releases the FireTuner connection after game over or 40 seconds without a gameplay request. An active tool call can finish normally. The binding persists when the connection closes.
- Bound mode disables arbitrary Lua, scenario auto-boot, automatic forced recovery, the web API, and external telemetry. The game's own menus and your local files remain accessible to you.

### Saves and loading

On Windows and macOS, `end_turn` requests an MCP autosave after a successful turn advance. A bound filename such as `2026-12-21-23-31_0063.Civ6Save` identifies turn 63 of the game started at 23:31 local time. The server uses a verified opening autosave's timestamp when available, otherwise the first binding time. It adds seconds only when another game already owns that minute. The prefix stays fixed.

1. Call `list_saves` to list files whose prefix and save header match the bound game.
2. Use `load_game_save("0063")` for turn 63, or pass a name from the list. `load_save(save_index=1)` uses the most recent listing and rechecks the file.
3. After loading, call `get_game_overview` to confirm the turn. If the server requests a manual click, follow the table below first.

The native Linux port does not reliably write custom saves. For built-in autosaves or legacy shared saves, load the file through the in-game menu and resume in the original chat.

An ordinary load uses the in-game API when available. At a confirmed main menu, `load_save_from_menu` can navigate by OCR. Keep the window visible and the entire save name readable. If loading is uncertain, check the overview and save list before doing anything else. **Use `restart_and_load` only after an explicit request to restart. It can discard unsaved progress.** Bound mode requires a verified game and a uniquely identified Windows process for forced recovery.

### Keeping a game moving

If you assigned a maintenance chat, its report-only procedure takes priority whenever play stalls unexpectedly. The playing agent stops immediately and leaves an `MCP_BLOCKED` report with the last known turn, exact tool call and reply, and any existing screen description or image. It takes no further action until cleared. This includes no retries, diagnostics, screenshots, keyboard or mouse input, scripts, alternate clients, loads or restarts.

For a new turn, supply the five diary fields and pass `expected_turn` from the latest overview. Send orders one at a time. A concurrent mutation returns `ORDER_IN_PROGRESS` or `TURN_IN_PROGRESS` and stays out of the queue. Use the full unit or city ID, including for a capture decision.

After a timeout, read `get_turn_status` first. **If processing stalls, call `recover_turn()` once.** It waits briefly, compares the UI and simulation, and can close a verified discovery, disaster report, informational popup, final farewell or idle leader overview. It never submits a turn, spends resources, responds to a choice, skips units, loads a save or restarts the game. Follow the returned status. Resolve ordinary orders and decisions in the same chat. Pause for the player on `WAITING_FOR_USER`.

Bound mode records one pending request per game in `bindings.sqlite3` before dispatch. A restarted server in the same chat can reconcile that request. On `TURN_ADVANCED`, call **`end_turn()` with no arguments** to collect the previous report. No new diary entry or turn submission is possible in that call.

### If a turn or load appears stuck

The read-only `get_turn_status` compares the simulation and UI turns, reports native turn flags, and shows the first unit awaiting orders when available. `LUA_REPLIED` means the Lua call returned. Only a confirmed advance proves the turn ended. Interactive requests have a 30-second budget. Unbound clients that explicitly enable automatic recovery retain the longer wait.

| Signal | What to do |
| --- | --- |
| `REQUEST_TIMEOUT`, `TURN_CHECK_REQUIRED` or `TURN_PENDING` | Inspect `get_turn_status` before issuing more orders. Do not bulk skip or resubmit to test the connection. |
| `UNITS_NEED_ORDERS` | Find `ready_unit_id` in `get_units` and give that unit orders. Fortified and automated units may retain movement points. |
| `TURN_RECHECK` | Use `recover_turn()` once to verify the outstanding request. Review units before making a fresh submission. |
| `TURN_IN_PROGRESS` | Another `end_turn` call is running. Wait for it to return, then check the turn number. |
| `TURN_CHANGED` or different `InGame` and `GameCore` turns | Stop issuing orders. Check the overview. If still out of sync, use `recover_turn()` once and recheck. If the mismatch persists, ask the player what they see. Never skip units to force progress. |
| `TURN_ADVANCED` | The overview confirms that a previous request advanced the game. Call `end_turn()` without notes to collect its report before issuing new orders. |
| `TURN_PROCESSING` | Use `recover_turn()` for a short wait and another check. While the game reports active processing, wait for the original request. |
| `TURN_PROCESSING` with `UNKNOWN` | Check `get_game_overview` and `recover_turn()` once. If still unclear, ask the player what they see. |
| `TURN_RETURNED` | Two checks confirmed that the player has control again. Verify the turn and any remaining orders, then submit once if ready. |
| `ORDER_PAUSED` or `TURN_REFUSED` | Check `get_turn_status` and follow the indicated blocker. Check the last command before giving another. |
| `ACTION_UNCONFIRMED` or an action ending in `_UNCONFIRMED` | Inspect the named unit, tile, queue, balance or offer. Never repeat a purchase or combat order to test it. |
| `OFFER_CHANGED` or `CHOICES_CHANGED` | Read the new offer or buttons. The old response was withheld. |
| `NATURAL_WONDER_CLOSED` | The server closed a discovery popup using the game's callback. Check the current turn before continuing. |
| `WAITING_FOR_USER\|NATURAL_WONDER` | Ask the player to close the discovery if it is still visible. Wait for confirmation. |
| `NATURAL_DISASTER_CLOSED` | The server verified that the disaster report closed. Check the overview before continuing. |
| `DIPLOMACY_OVERVIEW` | The leader's information screen remains open. Use `dismiss_popup` once. Do not resend the trade or send a reply. |
| `DIPLOMACY_OVERVIEW_CLOSED` | Check `get_turn_status`. Closing the screen does not confirm acceptance or submit a turn. |
| `WAITING_FOR_USER\|DIPLOMACY_OVERVIEW` | Ask the player to click the top-right × only if the idle overview is still visible. Wait for confirmation. |
| `WAITING_FOR_USER\|NATURAL_DISASTER` | Ask the player to close the disaster report if it is still visible. Wait for confirmation. A disaster notification alone does not identify an open report. |
| `WAITING_FOR_USER\|CONTINUE_GAME` | On the Windows leader screen, ask the player to click **Continue Game** once. Wait for their reply, then verify the turn. |
| Port `4318` occupied | Wait for the previous client to release the connection, or close an idle FireTuner GUI. Retry in the game's original chat. |

In bound mode on Windows, the server can use `Lua.log` to identify a completed load while the map is unavailable. It can also recognize the English and Simplified Chinese menu buttons. A manual prompt pauses automation without another load or restart.

## Playing tips

**Great People and artifacts.** Pass the full unit ID to `get_gp_advisor(unit_index=...)` to check the individual's activation rule. The game can highlight destinations before activation is possible. Archaeologists use `unit_action` with `excavate` when available. Review `ARTIFACT_CHOICE` in `get_units` and supply exactly one `artifact_choice` with `choose_artifact`. Excavating never picks the owner.

**Coordinates and exploration.** Higher Y is north and higher X is east. Odd rows are offset half a tile east. From `(9,24)` to `(9,26)` is two hexes north. Pass the original tile coordinates to movement and attack tools.

Map queries, movement results, and turn reports highlight tribal villages. `get_units` lists currently visible villages within four hexes of a unit. Check the route before visiting. Automatic exploration can pass a village by, and a movement target alone does not confirm a reward.

**Diplomacy and trade.** Check `get_pending_diplomacy` before replying to a leader. If the same text persists, look for a new choice before replying again. A verified final goodbye can close the encounter.

Use `propose_trade(..., mode="test")` to request a quote. The server waits for the negotiation to open, requests the price, and verifies that its own preview closed. Only use `mode="send"` to submit a proposal. After `PROPOSED` or `PENDING`, check `get_pending_trades` and `get_pending_diplomacy`. Never accept a cached quote or resend a pending proposal. A Quick Deals alert alone requires no reply.

Before `respond_to_trade`, review the exact terms in `get_pending_trades`. The reply is scoped to that turn, session and offer. A new quote or response requires a fresh review. For peace, alliances and delegations, `PENDING` means the result remains unconfirmed.

**Orders and receipts.** A route preview identifies its unit and destination. Count the steps after the starting tile. `NO_STEP_THIS_TURN` means the first step belongs to a later turn. `ROUTE_QUEUED` means the game already holds that destination. Leave it alone. After a move, read `now_at` and `moves_left`. For `NO_DISPLACEMENT` or an unconfirmed action, never repeat the order to test the connection.

**Preserving orders.** Ranged weapons can only issue a ranged attack. A blocked shot cannot turn into a movement command. The server checks the shooter's position separately from the target's health. `UNEXPECTED_DISPLACEMENT` means stop and report what changed. The native route can still be queued when movement points remain. `QUEUE_EMPTY` confirms an empty queue for one frame. `QUEUE_UNKNOWN` asks the agent to preserve existing orders. A new movement command cannot replace a different verified destination.

A skip spends movement for this turn only. Order fortification or healing separately. A unit in the city center does not by itself rule out a purchase. The game checks placement and affordability. MCP verifies the new unit or building and the corresponding gold or faith debit. On `PURCHASE_UNCONFIRMED`, keep existing routes intact and never buy a second copy to test the result.

**Combat.** During an animation, `get_units` checks positions, HP and moves against GameCore. Stale attack hints are suppressed. A preview estimates damage. Only the observed health of the same defender establishes the HP change. The owner and full ID distinguish units on a shared tile. In `get_cities`, use `city_action` with `attack` for city fire and `district_attack` for a listed district shot. An unavailable source never triggers the other one.

**Leader screens.** `DIPLOMACY_REVIEW` means the interrupted command was never submitted. Review the current leader or offer before choosing an action. When `get_pending_diplomacy` identifies `DIPLOMACY_SPEECH`, one `recover_turn` can advance a verified voiceover to the choices. Read the new choices before replying. A silent or hidden session alone gives no permission to close it.

`get_turn_status` identifies the active blocker. Promotion choices come from the game's available commands. Confirm purchases against the new item or tile and the debit.

**World Crisis**

A crisis can appear immediately after the Congress results close. Read `get_world_congress` to distinguish an OK-only notice from an invitation to join or reject. Use `queue_wc_votes(votes="[]", crisis_ticket=..., crisis_action=...)` once with the ticket and the chosen action. The game may record OK as acknowledgment of an existing emergency. Do not repeat the previous recovery command.

**World Congress**

Use `get_world_congress` to read the native page, selected counts, agenda and costs. A countdown of zero can still show the previous meeting’s effects. Wait for the live agenda or pre-register a plan. `WC_REGISTERED` means the plan is stored. The normal end-turn path checks for the voting page. `recover_turn` never casts a vote.

On an empty voting page, use `queue_wc_votes` once with all choices. Pass the resolution hash, option 1 for A or 2 for B, the displayed target and maximum votes. Player targets use player IDs. All other targets use the zero-based game index, even when the localized dropdown is sorted differently. `allow_free_defaults=True` authorizes one free A vote on the first target of each unlisted resolution. Use `proposal_votes` with sender, target, type and signed votes for eligible proposals. Positive values support the proposal and negative values oppose it.

The tool checks the selected rows and targets again on the confirmation page. `WC_VOTING_EXITED` reports a page transition. Read the published results separately. An unchanged favor balance cannot verify free votes. Never repeat an uncertain submission or overwrite existing choices. `WC_LEGACY_EMPTY` identifies an old request with a blank voting page. Only with explicit authorization and a verified empty ballot can `confirm_empty_legacy=True` apply the exact free choices.

**Religion.** `get_religion_spread` and `get_victory_progress` report team victory progress separately from religious majorities across living major civilizations. The distribution includes your own civilization. Use the game's victory result to confirm a win.

**Simplified Chinese.** Set `CIV_MCP_LANGUAGE=zh-Hans` for a localized overview, map labels, and selected notices. Some tool labels and status codes remain in English. Supported actions accept exact localized names from the current ruleset as well as internal IDs. Ambiguous or missing names stop the action. See the [Chinese guide](README_CN.md) for localized examples.

| Action | Example using internal IDs |
| --- | --- |
| Research a technology | `set_research(tech_or_civic="TECH_POTTERY", category="tech")` |
| Study a civic | `set_research(tech_or_civic="CIVIC_CODE_OF_LAWS", category="civic")` |
| Train a unit | `set_city_production(city_id=1, item_type="UNIT", item_name="UNIT_WARRIOR")` |
| Buy a building | `purchase_item(city_id=1, item_type="BUILDING", item_name="BUILDING_MONUMENT", yield_type="YIELD_GOLD")` |

Use the actual city ID from `get_cities`. Check `get_city_production` for gold and faith prices, including `PURCHASE_ONLY` units such as Apostles. Only `AVAILABLE` quotes passed the purchase and affordability checks at the time of the query. The game checks again when `purchase_item` spends gold or faith.

## Configuration

Set these variables in your MCP client's server entry. All switches are off by default. For boolean switches, an empty value or `0`, `false`, `no`, or `off` means disabled. The exception is `CIV_MCP_DISABLE_LUA`, where any nonempty value removes the tool.

| Variable | Default | Effect |
| --- | --- | --- |
| `CIV_MCP_LANGUAGE` | Unset | Use `zh-Hans` for Simplified Chinese output. English is the default for benchmark parsers. |
| `CIV_MCP_BIND_SESSION` | Unset | Set to `1` to isolate games by Codex chat. |
| `CIV_MCP_ENABLE_WEB` | Unset | Enable the read-only dashboard API in standard mode. |
| `CIV_MCP_WEB_HOST` | `127.0.0.1` | Dashboard bind address. The routes have no authentication. Keep the default for local use. |
| `CIV_MCP_WEB_PORT` | `8000` | Dashboard HTTP port. |
| `CIV_MCP_DISABLE_WEB` | Unset | Override `CIV_MCP_ENABLE_WEB` and keep the dashboard off. |
| `CIV_MCP_DISABLE_LUA` | Unset | Remove `run_lua` from the tool list. |
| `CIV_MCP_AUTO_RECOVER` | Unset | In standard mode, allow a forced restart after five consecutive connection failures or a detected turn hang. Unsaved progress can be lost. |
| `CIV_MCP_PRUNE_OLD_SAVES` | Unset | Extend save rotation to earlier server runs. See the deletion behavior below. |
| `CIV_MCP_LINUX_SKIP_LUA_LOAD` | Unset | On Linux, skip in-game Lua loading and use menu navigation at a confirmed main menu. |

The server normally rotates only autosaves it wrote in the current process, keeping the newest eight. With pruning enabled, standard mode can rotate older `0_MCP_*` saves and **delete all such saves** when auto-booting a scenario with `CIV_MCP_SAVE_FILE`. Bound mode limits rotation to verified saves for the current game.

## How it works

The client sends JSON-RPC requests over stdio to the Python server. The server connects to the game's FireTuner port, runs Lua in the appropriate context, and returns a text summary. `GameCore_Tuner` handles state queries. `InGame` handles orders and UI queries. Menu OCR is separate from gameplay.

The [agent playbook](AGENTS.md) covers turn order, combat, diplomacy, and recovery. `CLAUDE.md` and `GEMINI.md` point to the same playbook. The [architecture diagrams](docs/architecture-diagrams.md) show how tool calls reach the game engine.

The [upstream compatibility test](tests/test_upstream_surface.py) checks the 76 tool signatures from [lmwilki/civ6-mcp at b7b07ea](https://github.com/lmwilki/civ6-mcp/tree/b7b07eab5447fea59364835fa2325003c955cf0c). [server.py](src/civ_mcp/server.py) owns registration, session binding and request serialization. The [tool modules](src/civ_mcp/tools/) handle individual domains. [end_turn.py](src/civ_mcp/end_turn.py) submits the turn once, using separate modules for [observations](src/civ_mcp/turn_observation.py), [decisions](src/civ_mcp/turn_blockers.py) and [recovery](src/civ_mcp/turn_recovery.py).

## Benchmarks and development

[The benchmark harness](evals/civbench.py) evaluates long-term planning, resource management, adaptation, and diplomacy under fog of war. It enables automatic recovery and save pruning for unattended runs. Keep benchmark saves separate from games you want to preserve. The [web app](web/) can replay recorded sessions turn by turn.

Run the offline test suite from the repository root after installing the project.

```bash
uv run --no-sync pytest tests -q
```

Tests under `tests/` do not need a running game. The `scripts/test_*.py` files are manual checks for a live game and are excluded from pytest collection.

## License

[MIT](LICENSE). Original project by Liam Wilkinson.
