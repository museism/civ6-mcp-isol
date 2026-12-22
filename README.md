# civ6-mcp

An MCP server that lets LLM agents play full games of Civilization VI.

Connect any MCP-compatible client — Claude Code, Codex, Gemini CLI, or your own — to a running Civ 6 game. The agent reads game state, moves units, manages cities, conducts diplomacy, and ends turns, all through the game's own rule-enforcing APIs. No cheats, no vision model required.

<!-- TODO: Add screenshot or GIF of agent playing -->

## Capabilities

76 tools covering the full gameplay loop:

- **Units** — list, move, attack, fortify, found cities, build improvements, promote, upgrade
- **Cities** — inspect, set production, purchase units/buildings with gold, manage focus
- **Map** — explore terrain, resources, fog of war; get settle and district placement advice
- **Research** — browse tech and civic trees, set research targets
- **Diplomacy** — relationships, modifiers, delegations, embassies, alliances, peace deals
- **Trade** — propose and respond to deals, manage trade routes and destinations
- **Government** — swap policy cards, change governments, choose era dedications
- **Governors** — appoint, assign to cities, promote
- **Religion** — found pantheons and religions, select beliefs, track spread
- **Great People** — recruit, patronize, reject
- **World Congress** — vote on resolutions, manage diplomatic favor
- **Victory** — track progress across all victory conditions
- **Game lifecycle** — save, load, launch, restart, kill

Every turn, `end_turn` takes before/after snapshots and reports what happened: units damaged, cities grew, production completed, threats spotted near your cities.

## Quick start

### 1. Configure Civ 6

Enable the FireTuner debug interface and configure recommended settings:

| Setting | Value | Why |
|---------|-------|-----|
| **Tuner** | Enabled | Required — opens the TCP debug port the MCP server connects to. Disables achievements. |
| **Auto End Turn** | Disabled | The agent controls when turns end. Auto-end interferes with the blocker resolution flow. |
| **Windowed mode** | Recommended | Lets you watch the game while the agent plays. Required for OCR-based save loading. |

**Windows:** All three settings are available in the in-game Options menu. The Tuner setting appears as "Tuner (disables achievements)" under gameplay options.

**macOS:** The Tuner setting is not exposed in the menu. Edit `AppOptions.txt` directly and set `EnableTuner 1`:

```
~/Library/Application Support/Sid Meier's Civilization VI/Firaxis Games/Sid Meier's Civilization VI/AppOptions.txt
```

**Linux:** Same as macOS — edit `AppOptions.txt` directly and set `EnableTuner 1`:

```
~/.local/share/aspyr-media/Sid Meier's Civilization VI/AppOptions.txt
```

<details>
<summary><strong>Windows: additional setup</strong></summary>

**The Civ 6 SDK is optional.** Earlier versions of this guide said the tuner server ships with the SDK rather than the base game. A user has since reported a working connection on Windows/Steam build 1.0.12.68 with only the Tuner setting enabled and no SDK installed ([#20](https://github.com/lmwilki/civ6-mcp/issues/20)), so enabling the setting and restarting the game should be enough. This has not been checked on older builds — if the connection is refused with the setting enabled, installing the SDK is worth trying.

The SDK is only needed if you want Firaxis's own `FireTuner.exe` GUI. To install it:
1. In Steam, go to Library → filter by Tools
2. Find and install "Sid Meier's Civilization VI SDK"

**Important notes:**
- If you do install the SDK, keep `FireTuner.exe` (its GUI tool) closed while running civ6-mcp — the game only allows **one** tuner connection at a time
- Do **not** run from WSL — the network bridging between WSL2 and Windows is unreliable and the tuner server locks up after failed connections
- If the connection fails, **restart the game** — the tuner often hangs after a bad handshake and won't recover until the process is recycled
</details>

<details>
<summary><strong>Linux: additional notes</strong></summary>

- The **native Linux port** is required — the FireTuner debug interface is built into the native binary. Proton/Wine builds do not expose it.
- The game runs as a single `Civ6` process launched via Steam Linux Runtime (scout-on-soldier).
- GUI automation (OCR-based menu navigation) requires **X11**. On Wayland, the game typically runs under XWayland which should work, but a native X11 session is most reliable.
</details>

Restart Civ 6. The game will listen on TCP port 4318 for connections.

### 2. Install

```bash
git clone https://github.com/lmwilki/civ6-mcp.git
cd civ6-mcp
uv sync
```

For GUI automation features (screenshot, OCR-based menu navigation):

```bash
# macOS
uv pip install 'civ6-mcp[launcher-macos]'

# Windows (uses built-in Windows OCR — no external binaries needed)
uv pip install 'civ6-mcp[launcher-windows]'

# Linux (Ubuntu/Debian)
sudo apt install xdotool tesseract-ocr
uv pip install 'civ6-mcp[launcher-linux]'
```

### 3. Test the connection

With Civ 6 running and a game loaded:

```bash
uv run python scripts/test_connection.py
```

You should see a successful handshake, a list of Lua states (GameCore_Tuner, InGame, etc.), and the current turn number. If the script says no game is loaded, the connection works but the game is at the main menu — load a game and run it again.

### 4. Configure your MCP client

The server runs over stdio. Point your client at it:

<details>
<summary><strong>Claude Code</strong></summary>

The repo includes `.mcp.json` — detected automatically:

```bash
cd civ6-mcp
claude
```
</details>

<details>
<summary><strong>Claude Desktop</strong></summary>

Add to your config file:
- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "civ6": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/civ6-mcp", "civ-mcp"]
    }
  }
}
```
</details>

<details>
<summary><strong>Codex</strong></summary>

Add to `.codex/config.toml` in the project root:

```toml
[mcp_servers.civ6]
command = "uv"
args = ["run", "--directory", "/path/to/civ6-mcp", "civ-mcp"]
```
</details>

<details>
<summary><strong>Gemini CLI</strong></summary>

Add to `.gemini/settings.json` in the project root:

```json
{
  "mcpServers": {
    "civ6": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/civ6-mcp", "civ-mcp"]
    }
  }
}
```
</details>

<details>
<summary><strong>Other MCP clients</strong></summary>

The server speaks stdio JSON-RPC:

```bash
uv run civ-mcp
```
</details>

### 5. Play

Load a game in Civ 6, connect your client, and try:

```
Play my Civ 6 game. Start by getting an overview, then check units and
cities, and play through the turn.
```

The agent will orient with `get_game_overview`, scan the map for threats, move units, set production and research, handle diplomacy, and end the turn.

### 简体中文支持

游戏可以保持简体中文。将 `CIV_MCP_LANGUAGE` 设为 `zh-Hans`，即可让 `get_game_overview` 用中文显示回合、收支、科研、时代和胜利条件。在 Codex 的 `[mcp_servers.civ6]` 配置中加入或合并下面这行，然后新开一个会话。

```toml
env = { PYTHONUTF8 = "1", CIV_MCP_LANGUAGE = "zh-Hans" }
```

初次连接时，先进入一局游戏，再对 Codex 说「用中文概括当前局势，暂时不要执行任何操作」。其他工具的部分标签和状态码仍为英文。

地图沿用游戏地块坐标。**Y 增大向北，减小向南**。例如从 (9,24) 到 (9,26) 是向北两格。奇数行向东偏半格，所以相邻地块的六个方向为东北、东、东南、西南、西、西北。移动和攻击直接使用工具返回的坐标。

| 操作 | 可用的中文参数 |
|---|---|
| 选择科技 | `set_research(tech_or_civic="制陶术", category="科技")` |
| 选择市政 | `set_research(tech_or_civic="法典", category="市政")` |
| 安排生产 | `set_city_production(city_id=1, item_type="单位", item_name="勇士")` |
| 购买建筑 | `purchase_item(city_id=1, item_type="建筑", item_name="纪念碑", yield_type="金币")` |

城市编号以 `get_cities` 的结果为准。购买会立即消耗金币或信仰值。名称按当前规则集中的中文全名匹配，遇到重名或找不到时会停止操作。原有的 `TECH_POTTERY`、`UNIT_WARRIOR` 等内部 ID 仍可使用。

**Windows 自动读档**使用系统默认的 OCR 语言。请确保 Windows 能识别简体中文，并使用窗口模式。程序会识别“单人模式”“加载游戏”“自动保存”和“继续游戏”等按钮。中文存档名需在列表中完整可见且能唯一匹配。如果名称被截断、与按钮同名或无法识别，可手动读档后继续使用 MCP。局内操作通过 FireTuner 完成，无需 OCR。

**读档与重启**。普通 `load_game_save` 在局内使用游戏原生接口。读档请求超时或无法确认时，它会保留游戏进程。先用 `get_game_overview` 确认当前回合。如果已在主菜单，可以调用 `load_save_from_menu`。Windows 会在游戏窗口内放大重试小字识别，识别失败时请检查窗口是否最小化或被其他应用遮挡。只有明确请求强制重启时才使用 `restart_and_load`，未保存的进度会丢失。

**外交对话**按当前可见的选项处理。只剩“再见”时，工具会核对会话编号后退出。若回复后仍显示相同台词，请先用 `get_pending_diplomacy` 查看是否有新选项。交易返回 `PROPOSED` 或 `PENDING` 时，先核对 `get_pending_trades`，不要重复发送或直接接受此前的试价。

**交易询价**使用 `propose_trade(mode="test")`。MCP 等待游戏确认交易会话已打开才填入条款，收到对应的询价回复后才关闭自己发起的询价并核实关闭结果。询价不会正式提交交易。若后台仍有会话但界面没有待答选项，完成单位等操作后可以正常调用 `end_turn`。它会检查游戏是否允许结束回合，并在提交前再次核对。快速交易的感叹号本身不会阻止过回合。

**回合结算**期间，游戏有时会把行动权交还给本地玩家。MCP 连续两次确认原请求已失效后会返回 `TURN_RETURNED`，不自动重发。核对当前回合和待办事项后，才可以再次提交。若游戏仍在处理，绑定会话会提前返回 `TURN_PROCESSING` 并保留原请求，避免长时间等待导致工具超时。

**自然奇观**可能在自动探索或回合结算时出现。MCP 会在自然奇观弹窗自己的 Lua 环境中调用游戏的原生关闭函数，并在后续画面核实关闭结果。若同时发现多个奇观，会逐个核对名称。无法确认时返回 `WAITING_FOR_USER|NATURAL_WONDER`，由玩家检查。若出现 `TURN_PROCESSING | UNKNOWN`，请让代理核对当前回合并检查一次弹窗，避免反复提交。外交、交易、议会和通用确认窗口都需单独处理。

**部落村庄**会在地图、手动移动发现和单位列表中标出。每次查询单位会汇总其四格内当前可见的村庄。自动探索期间，回合摘要也会提示新出现的村庄。距离按六角格计算，实际到达时间取决于地形和剩余移动力。工具不会自动改变路线。

**宗教胜利**以游戏结算为准。`get_religion_spread` 和 `get_victory_progress` 在对局中显示游戏提供的团队胜利进度，另列宗教在存活主要文明中的分布。分布统计包含本方，不能单凭比例判断胜负。

### Codex 一局一会话

在工作区的 `.codex/config.toml` 中，把下面的设置合并到现有的 `[mcp_servers.civ6]`。重新连接 MCP 后生效。

```toml
env_vars = ["CODEX_THREAD_ID"]
env = { PYTHONUTF8 = "1", CIV_MCP_LANGUAGE = "zh-Hans", CIV_MCP_BIND_SESSION = "1", CIV_MCP_AUTO_RECOVER = "0" }
```

每开一局就新建一个 Codex 会话。进入地图后，首次调用 `get_game_overview` 会将当前会话和对局双向绑定。`get_session_binding` 只查询本会话的绑定状态。继续游戏时重新打开原会话，MCP 服务重启后也会沿用本局日记和日志。如果客户端没有传入会话 ID，代理可按 `AGENTS.md` 使用当前会话的 PowerShell 完成一次性配对。

对局由本地文明、游戏种子和地图种子共同识别。用相同文明手动复用两项种子会被视为原局。绑定保存在 `~/.civ6-mcp/bindings.sqlite3`，MCP 不提供换绑或强制接管工具。绑定约束这个工作区的 MCP 访问，用户仍能通过游戏菜单和文件系统管理自己的存档。

存档沿用本地开局时间。例如 `2026-12-21-23-41_0063.Civ6Save` 表示该局第 63 回合。优先取经存档头核实的开局自动存档时间。若开局档已轮换或不存在，使用首次绑定时间。同一分钟出现另一局才给新局补秒。时间前缀只分配一次。`list_saves` 只列出前缀和存档头都匹配的文件，`load_game_save("0063")` 只会加载本局第 63 回合。旧版共享存档和游戏内置自动存档仍可在游戏中手动加载。

开启绑定会禁用任意 Lua、自动启动读档、自动强退恢复、Web 接口和外部遥测。若无法确认当前对局，MCP 会停止操作。Windows 强制重启仍需用户明确要求，并且必须能核实当前对局和游戏进程。

FireTuner 只接受一个客户端连接。绑定模式在对局结束或连续 40 秒没有操作游戏后释放连接，正在执行的长回合不会被中断。会话和对局的绑定仍保留，下次调用时会重新核实身份。Windows 上如提示 4318 端口已被占用，请等旧会话释放连接，或关闭闲置的 FireTuner 客户端，再回到对应会话调用 `get_game_overview`。无需重启游戏。

Windows 绑定模式读档完成后，如果领袖画面正在等你点击“继续游戏”，MCP 会返回 `WAITING_FOR_USER|CONTINUE_GAME`。代理应立即提醒你手动点击一次，等你确认后再用 `get_game_overview` 核实回合。局内读档可通过游戏的 `Lua.log` 识别本局的加载完成事件，菜单读档可通过中英文按钮识别。此时不会自动点击、重复读档或重启。

### 6. Configuration

The server is configured through environment variables set in your MCP client's server entry. Anything that opens a network listener, kills the game process, or deletes files is off unless you ask for it.

| Variable | Default | Effect |
|----------|---------|--------|
| `CIV_MCP_LANGUAGE` | unset | Set to `zh-Hans` for a Simplified Chinese game overview. The default keeps English labels for benchmark parsers. Menu recognition and localized action names work independently of this setting. |
| `CIV_MCP_BIND_SESSION` | unset | Set to `1` in a Codex workspace to bind each chat permanently to one game and scope saves, local logs and diary access. |
| `CIV_MCP_ENABLE_WEB` | unset | Set to `1` to start the embedded read-only dashboard API (HTTP, `127.0.0.1:8000`). Unset, the server opens no listener. Nothing in this repository needs it. |
| `CIV_MCP_WEB_HOST` | `127.0.0.1` | Bind address for the dashboard API when it is enabled. The routes are unauthenticated — only set `0.0.0.0` on a network you trust. |
| `CIV_MCP_WEB_PORT` | `8000` | Port for the dashboard API when it is enabled. |
| `CIV_MCP_DISABLE_WEB` | unset | Set to `1` to keep the dashboard API off even when `CIV_MCP_ENABLE_WEB` is set. |
| `CIV_MCP_DISABLE_LUA` | unset | Set to remove the `run_lua` tool. |
| `CIV_MCP_AUTO_RECOVER` | unset | Set to `1` to let the server force-kill, relaunch and reload the game by itself: after 5 consecutive tool calls that cannot reach the game, and when `end_turn` detects a stuck AI turn. Unset, those cases return an explanation and leave the game alone; `restart_and_load` remains available as an explicit tool. The benchmark harness sets it. |
| `CIV_MCP_PRUNE_OLD_SAVES` | unset | `end_turn` writes a `0_MCP_NNNN` save each turn and keeps the newest eight. Unset, only saves written by the running server process are rotated; `0_MCP_*` saves from earlier sessions are left alone (delete them yourself when you no longer want them). Set to `1` to rotate across every `0_MCP_*` save in the save folder, and to delete them all when the server auto-boots a scenario (`CIV_MCP_SAVE_FILE`). The benchmark harness sets it. |
| `CIV_MCP_LINUX_SKIP_LUA_LOAD` | unset | Linux only. Set to `1` to make `load_game_save` skip the in-game Lua load and always use OCR menu navigation, as it did before. The benchmark harness sets it. |

Boolean switches treat `0`, `false`, `no`, `off` and empty as unset (except `CIV_MCP_DISABLE_LUA`, where any non-empty value counts).

The benchmark harness (`evals/civbench.py`) sets the opt-ins that unattended runs rely on. If you run unattended games through your own MCP client config instead, set `CIV_MCP_AUTO_RECOVER=1` and `CIV_MCP_PRUNE_OLD_SAVES=1` there.

## As a benchmark

Civilization VI is a compelling environment for evaluating LLM strategic reasoning. Games run 300+ turns with compounding decisions, incomplete information, and multiple competing objectives — a significant step up from single-turn or short-horizon tasks.

- **Multi-turn planning** — decisions compound over hundreds of turns with delayed payoffs
- **Incomplete information** — fog of war, hidden AI intentions, unexplored map
- **Resource management** — balancing gold, production, science, culture, faith, and military
- **Opponent modeling** — reading diplomatic signals, anticipating AI behavior
- **Strategic adaptation** — responding to threats, shifting priorities mid-game

The MCP interface provides a clean abstraction: the model receives narrated game state as text and responds with tool calls. All game rules are enforced by the engine. A companion web app lets you replay sessions turn by turn.

## How it works

```
Claude / Any MCP Client
    |  stdio (JSON-RPC)
    v
MCP Server (Python)    <- 70+ tools
    |
    |  Generates Lua code at runtime
    |  TCP :4318
    v
Civilization VI        <- Game is the TCP server
```

The server maintains a persistent TCP connection to Civ 6 via the FireTuner debug protocol. It generates Lua code, executes it inside the game's two Lua VMs (GameCore for reading state, InGame for issuing commands), parses the output, and returns narrated text to the LLM.

The repo includes an [AGENTS.md](AGENTS.md) playbook (symlinked as `CLAUDE.md` for Claude Code) with detailed instructions for agents: turn loop, combat, diplomacy, common pitfalls. See the [devlog](docs/devlog/) for the full development story, including reverse-engineering the FireTuner protocol and the many API quirks discovered along the way.

## Development

`uv sync` installs the dependency versions pinned in `uv.lock`, including the test tools. The unit tests do not need a running game:

```bash
uv run pytest
```

The scripts under `scripts/` named `test_*.py` are manual smoke tests that talk to a live game; pytest does not collect them.

## Requirements

- **macOS, Windows, or Linux** with Civilization VI (Steam version, Gathering Storm DLC)
- **Python 3.12+** with [uv](https://docs.astral.sh/uv/)
- An **MCP client** (Claude Code, Codex, Gemini CLI, or any MCP-compatible client)

## License

MIT
