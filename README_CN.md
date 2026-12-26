# civ6-mcp-isol

[English](README.md) · **简体中文**

通过 [模型上下文协议（MCP）](https://modelcontextprotocol.io/)，让 AI 代理操作《文明 VI》。代理可以通过游戏的 Lua 接口读取地图、指挥单位、开展外交和结束回合。你既可以旁观整局，也可以先听取建议，再自行操作。

本项目基于 [lmwilki/civ6-mcp](https://github.com/lmwilki/civ6-mcp) 改进，主要新增了 **Codex 一局一会话**。重开原会话就能接着使用本局日记和存档，新对局则使用新会话。这个版本还支持简体中文，并改进了回合中断、后台交易会话和发现自然奇观时的弹窗处理。

## 代理能做什么

默认提供 78 个工具。开启会话绑定后，`get_session_binding` 会替代 `run_lua`。

绑定会话中的 `get_session_binding` 还会比对服务端启动时和当前的 Python 源码。`SOURCE_CHANGED` 表示启动后文件发生过变化，可在这条会话空闲时单独重连 MCP 加载更新。这项检查不会占用新地图。

| 类别 | 功能示例 |
| --- | --- |
| 探索与战斗 | 查看地形和资源，寻找部落村庄，移动和升级单位，预估战斗结果并发起攻击。 |
| 城市与扩张 | 比较定居点和区域选址，安排生产，管理市民，使用金币或信仰值购买单位和建筑。 |
| 科研与政体 | 选择科技和市政，调整政策，任命总督，选择时代献策。 |
| 外交与贸易 | 回复领袖、互派代表团、结盟、议和、交易询价和管理商路。 |
| 宗教与胜利 | 选择信条，追踪宗教传播，招募伟人，在世界议会投票，查看各项胜利进度。 |
| 对局管理 | 启动游戏，列出和加载存档，恢复会话，查看回合报告。 |

`end_turn` 会比较回合前后的快照，在报告中列出单位受损、城市增长、生产完成和城市附近的威胁等变化。

## 快速开始

准备好 Steam 版《文明 VI》、Python 3.12 或更高版本、[uv](https://docs.astral.sh/uv/) 和一个 MCP 客户端。本文以《风云变幻》规则集为例，部分工具依赖资料片功能。

### 1. 配置《文明 VI》

| 设置 | 建议值 | 原因 |
| --- | --- | --- |
| 调试器（Tuner） | 开启 | 通过 TCP 端口 `4318` 接受 FireTuner 连接。**开启后会禁用成就。** |
| 自动结束回合 | 关闭 | 留出时间让代理处理单位指令和待决事项。 |
| 显示模式 | 窗口化 | 方便旁观，也便于通过光学字符识别（OCR）操作游戏菜单。 |

**Windows** 下，在游戏选项中开启 Tuner，并直接在 Windows 上运行服务器。建议避开 WSL。[上游的 Windows 安装反馈](https://github.com/lmwilki/civ6-mcp/issues/20) 记录了无需 SDK 即可连接的 Steam 版本。如果还需要官方 FireTuner 图形界面，可在 Steam 游戏库中筛选“工具”，安装 *Sid Meier's Civilization VI SDK*。

**macOS 和 Linux** 下，在对应的 `AppOptions.txt` 文件中设置 `EnableTuner 1`。

| 平台 | 文件 |
| --- | --- |
| macOS | `~/Library/Application Support/Sid Meier's Civilization VI/Firaxis Games/Sid Meier's Civilization VI/AppOptions.txt` |
| Linux | `~/.local/share/aspyr-media/Sid Meier's Civilization VI/AppOptions.txt` |

Linux 请使用原生游戏版本，菜单自动化建议使用 X11 会话。上游配置不支持 Proton 或 Wine。

更改 Tuner 设置后重启游戏。**FireTuner 同时只能连接一个客户端。** 开始对局前，请关闭 `FireTuner.exe` 并退出独立的连接测试程序。

### 2. 安装本版本

```bash
git clone https://github.com/museism/civ6-mcp-isol.git
cd civ6-mcp-isol
uv sync --locked
```

仓库名为 `civ6-mcp-isol`，Python 包名仍为 `civ6-mcp`，启动命令为 `civ-mcp`。

如果需要自动操作菜单，在克隆后的项目目录中执行适合当前平台的命令。

| 平台 | 命令 |
| --- | --- |
| Windows | `uv sync --locked --extra launcher-windows` |
| macOS | `uv sync --locked --extra launcher-macos` |
| Linux | `uv sync --locked --extra launcher-linux` |

Ubuntu 或 Debian 还需执行 `sudo apt install xdotool tesseract-ocr`。Windows 会使用系统 OCR 语言。使用简体中文菜单时，请确认系统能识别简体中文。

### 3. 检查连接

首次配置时，先在游戏中进入地图。打开 MCP 客户端之前，可以运行以下测试。

```bash
uv run --no-sync python scripts/test_connection.py
```

请检查输出中是否有 `GameCore_Tuner`、`InGame` 和当前回合数。主菜单下握手成功只能说明端口可用。进入地图后才能验证游戏状态是否可读。

### 4. 连接 MCP 客户端

#### Codex 一局一会话

在项目的 `.codex/config.toml` 中添加或更新 `[mcp_servers.civ6]` 配置段。两个示例路径都要换成你自己的绝对路径。下面的 Windows 配置直接使用上一步安装的虚拟环境。

```toml
[mcp_servers.civ6]
command = 'C:\Projects\civ6-mcp-isol\.venv\Scripts\civ-mcp.exe'
cwd = 'C:\Projects\civ6-mcp-isol'
startup_timeout_sec = 30
env_vars = ["CODEX_THREAD_ID"]
env = { PYTHONUTF8 = "1", CIV_MCP_LANGUAGE = "zh-Hans", CIV_MCP_BIND_SESSION = "1", CIV_MCP_AUTO_RECOVER = "0" }
```

macOS 或 Linux 下，将 `command` 换成 `.venv/bin/civ-mcp` 的绝对路径。示例中的 `CIV_MCP_LANGUAGE = "zh-Hans"` 会启用简体中文概览。更改配置或更新代码后，请重新连接 MCP 服务。

#### 其他客户端

Claude Code 和 Gemini CLI 可从项目根目录使用自带的 [Claude 配置](.mcp.json) 和 [Gemini 配置](.gemini/settings.json)。这两份配置启动的是标准服务，默认不启用 Codex 会话绑定。

使用 Claude Desktop 时，macOS 的配置文件是 `~/Library/Application Support/Claude/claude_desktop_config.json`，Windows 的配置文件是 `%APPDATA%\Claude\claude_desktop_config.json`。合并以下配置并替换项目路径。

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

其他客户端可在项目根目录执行 `uv run --no-sync civ-mcp`，通过标准输入输出（stdio）使用 JSON-RPC 通信。

### 5. 开始游戏

进入目标对局的地图，新建一个会话。第一次使用时，可以这样告诉代理。

> 先读取游戏概览，列出我的单位和城市，给出未来五回合的计划。等我确认后再下达指令。

在绑定模式下，**首次调用 `get_game_overview` 就会永久绑定当前会话和已加载的对局**，即使你只想听取建议。如果只想查询绑定状态，请使用 `get_session_binding`。

## 一局一会话

设置 `CIV_MCP_BIND_SESSION=1` 后，每个会话只能绑定一局游戏，每局游戏也只能绑定一个会话。

- **开新局时新建会话，续玩时重开原会话。** MCP 重启后仍会沿用这局的日记和日志。调用 `get_diary` 可以回顾此前的计划。
- 服务器根据玩家文明、游戏种子和地图种子识别对局。手动复用这三项会被识别为原局。绑定关系保存在 `~/.civ6-mcp/bindings.sqlite3`。MCP 不提供换绑工具。
- Codex 会提供会话 ID。如果服务端没有收到，代理可在当前会话中按 [AGENTS.md](AGENTS.md) 的说明完成一次性配对。不要复制其他会话的 ID。
- 游戏结束或连续 40 秒没有游戏操作时，绑定模式会释放 FireTuner 连接。正在执行的工具调用可以正常完成，连接释放后绑定关系仍然有效。
- 绑定模式会禁用任意 Lua、自动启动并加载场景、自动强退恢复、Web 接口和外部遥测。你仍可通过游戏菜单和本地文件管理自己的存档。

### 存档与读档

在 Windows 和 macOS 上，`end_turn` 成功推进回合后会请求创建 MCP 自动存档。例如，`2026-12-21-23-31_0063.Civ6Save` 表示本地时间 23:31 开局的第 63 回合。服务器优先使用经存档头核实的开局自动存档时间。若开局档已轮换或不存在，则使用首次绑定时间。同一分钟出现另一局时才补秒，分配后的时间前缀保持不变。

1. 调用 `list_saves`，列出文件名前缀和存档头都匹配本局的文件。
2. 用 `load_game_save("0063")` 加载第 63 回合，也可以传入列表中的存档名。`load_save(save_index=1)` 会按最近一次列表中的编号选择存档，并重新核实文件。
3. 加载后调用 `get_game_overview` 确认回合。如果收到需要手动点击的提示，先按下表处理。

Linux 原生版本无法稳定写入自定义存档。游戏内置自动存档和旧版共享存档可通过游戏菜单手动加载，再回到原会话继续。

普通读档优先使用局内接口。确认已在主菜单后，可用 `load_save_from_menu` 通过 OCR 操作菜单。请保持窗口可见，并让存档名完整显示。加载结果不明确时，先核对游戏概览和存档列表。**只有用户明确要求重启时才使用 `restart_and_load`，强制退出会丢失未保存的进度。** 在绑定模式下，强制恢复还需核实当前对局，并唯一确定对应的 Windows 游戏进程。

### 让代理在中断后接着玩

如果玩家已指定维护会话，意外卡住时优先执行“只上报”规则。游戏代理立即停手，以 `MCP_BLOCKED` 开头，提供最后已知的回合号、原始工具调用和返回、当时已有的画面信息。没有画面就注明缺失，等待维护会话明确通知后再继续。禁止再次查询、重试、诊断、截图、模拟输入、电脑操作、脚本、换客户端、读档或重启。

提交新回合时，填写五项日记，并把最新概览里的回合号传给 `expected_turn`。逐条发送会改变游戏的操作。若返回 `ORDER_IN_PROGRESS` 或 `TURN_IN_PROGRESS`，说明原请求仍在处理，新请求没有排队。单位和城市指令要用完整 ID，处理被占领或因忠诚度易手的城市时也一样。

客户端超时后，先用 `get_turn_status` 查看状态。**如果结算停滞，调用一次 `recover_turn()`。** 它会短暂等待并核对界面和引擎，必要时处理已确认的自然奇观、灾害报告、普通提示、只剩“再见”的会话或空闲领袖概述页。它不会结束回合、花费资源、代答选择、跳过单位、读档或重启。普通待办由代理继续处理，遇到 `WAITING_FOR_USER` 才按提示暂停等玩家确认。

绑定模式会在发送结算前把本局唯一的待核实请求记入 `bindings.sqlite3`。即使 MCP 进程退出，原会话重新连接后仍能核对。看到 `TURN_ADVANCED` 时，直接调用**不带参数的 `end_turn()`** 补取报告。这次调用不会新写一回合的日记，也不会再提交结算。

### 如果回合或读档看起来卡住了

只读工具 `get_turn_status` 会对比引擎和界面的回合号，显示游戏的结算状态，并在可核实时列出首个待命单位。`LUA_REPLIED` 只说明 Lua 调用已返回，仍需核对回合是否推进。交互模式下每次结算调用最多等待约 30 秒。非绑定模式显式开启自动恢复时，仍使用较长的等待时间。

| 信号 | 处理方式 |
| --- | --- |
| `REQUEST_TIMEOUT`、`TURN_CHECK_REQUIRED` 或 `TURN_PENDING` | 先查 `get_turn_status`。不要用批量跳过或重复提交来测试连接。 |
| `UNITS_NEED_ORDERS` | 用 `get_units` 找到 `ready_unit_id` 对应的单位，逐个下令。驻防和自动探索中的单位也可能保留移动力。 |
| `TURN_RECHECK` | 调用一次 `recover_turn()` 核实原请求。检查待命单位后再决定是否重新提交。 |
| `TURN_IN_PROGRESS` | 已有一个 `end_turn` 请求正在执行。等待它返回，再检查回合数。 |
| `TURN_CHANGED` 或 `InGame` 与 `GameCore` 回合不同 | 暂停下令并查概览。若仍不同步，调用一次 `recover_turn()` 再核实。若仍不一致，请玩家确认画面。不要跳过单位或反复提交。 |
| `TURN_ADVANCED` | 概览已确认上次请求推进了回合。调用一次不带参数的 `end_turn()` 补齐上回合报告，再处理本回合的单位。 |
| `TURN_PROCESSING` | 用 `recover_turn()` 短暂等待并重新核实。只要游戏仍明确处于结算中，就等待原请求。 |
| `TURN_PROCESSING` 同时显示 `UNKNOWN` | 调用 `get_game_overview` 和 `recover_turn()` 各检查一次。如果仍无法判断，暂停并向玩家确认画面。 |
| `TURN_RETURNED` | 已连续两次确认行动权回到玩家手里。核实回合和剩余指令，准备好后只提交一次。 |
| `ORDER_PAUSED` 或 `TURN_REFUSED` | 查 `get_turn_status`，按提示处理待办。先核对上一条指令，再继续下令。 |
| `ACTION_UNCONFIRMED` 或以 `_UNCONFIRMED` 结尾的操作状态 | 按提示核对单位、地块、队列、余额或报价。不要重复购买或攻击来测试是否生效。 |
| `OFFER_CHANGED` 或 `CHOICES_CHANGED` | 报价或选项已变，旧回复未发送。先查看最新内容，再做决定。 |
| `NATURAL_WONDER_CLOSED` | MCP 已通过游戏原生回调关闭自然奇观弹窗。先核对回合，再继续操作。 |
| `WAITING_FOR_USER\|NATURAL_WONDER` | 提醒玩家检查画面。若发现自然奇观的弹窗仍在，请玩家关闭后回复。 |
| `NATURAL_DISASTER_CLOSED` | 已确认自然灾害报告关闭。核实当前回合后再继续。 |
| `DIPLOMACY_OVERVIEW` | 当前是领袖的「情报：概述」页。调用一次 `dismiss_popup` 返回地图。不要重发交易或回复领袖。 |
| `DIPLOMACY_OVERVIEW_CLOSED` | 已确认概述页关闭。先查 `get_turn_status`。关闭页面不代表交易已成交，也不会提交回合。 |
| `WAITING_FOR_USER\|DIPLOMACY_OVERVIEW` | 请玩家核实画面，仅在仍显示空闲概述页时点右上角的 ×。等待玩家回复。 |
| `WAITING_FOR_USER\|NATURAL_DISASTER` | 若灾害报告仍在前台，请玩家关闭后回复。仅凭灾害通知无法判断是否存在弹窗。 |
| `WAITING_FOR_USER\|CONTINUE_GAME` | 提醒玩家在 Windows 领袖画面点击一次 **继续游戏**，等待玩家回复后再核实回合。 |
| 端口 `4318` 已被占用 | 等前一个客户端释放连接，或关闭闲置的 FireTuner 图形客户端，再回到原会话重试。 |

Windows 绑定模式下，地图暂时不可读时，MCP 可以通过 `Lua.log` 判断读档是否完成，也能识别中英文菜单按钮。发出手动操作提示后，代理应暂停等待，不再读档或重启。

## 对局技巧

**伟人与文物。** 用完整单位 ID 调用 `get_gp_advisor(unit_index=...)`，核对这名伟人的激活条件。高亮地格只表示候选地点。考古学家在可发掘的地格上使用 `unit_action` 的 `excavate`。随后查看 `get_units` 中的 `ARTIFACT_CHOICE`，用 `choose_artifact` 提交一个原样复制的 `artifact_choice`，发掘时不会自动决定归属。

**坐标与探索。** Y 增大向北，X 增大向东，奇数行向东偏半格。从 `(9,24)` 到 `(9,26)` 是向北两格。移动和攻击时直接使用工具返回的地块坐标。

地图查询、移动结果和回合报告会标出部落村庄。`get_units` 汇总单位四格内当前可见的村庄。到访前先确认路线安全。自动探索可能经过村庄却不进入，移动目标也不能证明奖励已领取。

**外交与贸易。** 回复领袖前先调用 `get_pending_diplomacy`。若台词没变，确认有新的选项后再回复。只剩“再见”时，工具会核实会话并结束对话。

使用 `propose_trade(..., mode="test")` 询价。服务器会等交易会话打开再请求报价，并核实自己发起的询价是否已关闭。正式提交时才用 `mode="send"`。出现 `PROPOSED` 或 `PENDING` 后，先检查 `get_pending_trades` 和 `get_pending_diplomacy`。不要接受缓存中的试价或重复提交待处理的交易。快速交易的感叹号本身不需要回复。

回复交易前，先用 `get_pending_trades` 核对完整条件。`respond_to_trade` 会再次核对回合、会话和报价。报价变化或已经尝试过回复后，要重新查看。求和、结盟和派遣代表团返回 `PENDING` 时，结果仍待确认。

**指令回执。** 寻路结果会列出单位 ID 和目标坐标，步数从离开起点算起。`NO_STEP_THIS_TURN` 表示这条路线的第一步要等后续回合。`ROUTE_QUEUED` 表示游戏已有该目的地的移动指令，请保留队列。移动后查看 `now_at` 和 `moves_left`。遇到 `NO_DISPLACEMENT` 或结果未确认时，不要为测试连接而重发命令。

**保留战术意图。** 远程武器只能发出远程攻击，射击不可用时不会改成移动。MCP 会分别检查射手的位置和目标的血量。`UNEXPECTED_DISPLACEMENT` 表示需要停手，上报原计划与实际位置。有移动力的单位也可能仍在排队。`QUEUE_EMPTY` 表示该帧已核实队列为空，`QUEUE_UNKNOWN` 表示尚未核实，应保留原计划。新移动指令不能覆盖另一个已确认的目的地。

跳过只消耗本回合的移动力。驻防和疗伤需要单独下令。市中心有单位时，游戏仍会按实际规则检查购买位置和支付能力。MCP 会同时核实新增的单位或建筑，以及扣除的金币或信仰值。遇到 `PURCHASE_UNCONFIRMED` 时保留已有路线，不要为验证结果再买一次。

**战斗核验。** 动画播放时，`get_units` 会向模拟层核对位置、血量和移动力，并隐藏过期的攻击提示。预览只估算伤害。实际血量变化按同一防守单位的前后读数计算，所属玩家和完整 ID 可区分同格单位。`get_cities` 会区分城市射击和区域射击，分别使用 `city_action` 的 `attack` 和 `district_attack`。指定来源无法开火时，不会替换成另一来源。

**领袖画面。** `DIPLOMACY_REVIEW` 表示原命令尚未提交，请先查看当前领袖或交易内容。`get_pending_diplomacy` 明确显示 `DIPLOMACY_SPEECH` 时，可用一次 `recover_turn` 让已核实的领袖台词过渡到选择页，读到新选项后再回答。不能仅凭会话没有文字或面板隐藏就关掉会话。

实际挡住回合的待办以 `get_turn_status` 为准。晋升选项来自游戏当前允许的命令。购买成功需要同时核对物品或地块和对应的扣款。

**世界危机**

议会结果页关闭后，可能紧接着出现一个独立的世界危机窗口。用 `get_world_congress` 查看当前信息及按钮，再用 `queue_wc_votes(votes="[]", crisis_ticket=..., crisis_action=...)` 和本次票据答复一次。只有“确定”时用 `acknowledge` 确认已读。有邀请时根据局面选择 `join` 或 `reject`。不要重复处理上一页。

**世界议会**

用 `get_world_congress` 核对实际页面、已选票数、议程和花费。倒计时为零时，生效中的决议可能来自上次会议。可以等投票页出现，也可以预先登记计划。`WC_REGISTERED` 只表示计划已登记。正常结算时会检查投票页，`recover_turn` 不会投票。

在空白投票页用一次 `queue_wc_votes` 提交完整选择。每项填写决议哈希、选项（1 代表 A，2 代表 B）、目标和票数上限。玩家目标用玩家 ID，其他目标用工具列出的从零开始的索引，即使中文下拉菜单的排序不同也照填。`allow_free_defaults=True` 明确授权为未列出的决议选择首个目标，向 A 投一张免费票。可投票的提案用 `proposal_votes` 指定 sender、target、type 和带正负号的票数，正数支持，负数反对。

工具会在确认页重新核对选项、目标和票数。`WC_VOTING_EXITED` 表示已离开当前投票阶段，最终计票以已公布的结果为准。外交支持不变无法证明免费票已记入。提交结果不明时不要重发，也不要覆盖已有选择。`WC_LEGACY_EMPTY` 表示旧版曾发出请求，但当前投票页为零票。只有得到明确授权、核实空票并逐项指定免费票时，才可用 `confirm_empty_legacy=True` 处理。

**宗教胜利。** `get_religion_spread` 和 `get_victory_progress` 会分别显示团队胜利进度，以及宗教在存活主要文明中的占多数情况。分布统计包含本方文明，最终胜负以游戏结算为准。

**简体中文。** 设置 `CIV_MCP_LANGUAGE=zh-Hans` 可启用中文概览、地图标签和部分提示。部分工具标签和状态码仍为英文。支持本地化的操作可使用当前规则集中的准确中文名称，也可以继续使用 `TECH_POTTERY`、`UNIT_WARRIOR` 等内部 ID。找不到名称或遇到重名时，工具会停止操作。

| 操作 | 中文参数示例 |
| --- | --- |
| 选择科技 | `set_research(tech_or_civic="制陶术", category="科技")` |
| 选择市政 | `set_research(tech_or_civic="法典", category="市政")` |
| 训练单位 | `set_city_production(city_id=1, item_type="单位", item_name="勇士")` |
| 购买建筑 | `purchase_item(city_id=1, item_type="建筑", item_name="纪念碑", yield_type="金币")` |

请使用 `get_cities` 返回的实际城市编号。用 `get_city_production` 查看金币和信仰值报价。使徒等只能购买的单位标有 `PURCHASE_ONLY`。只有标为“可购买”的报价在查询时通过了位置和支付能力检查。调用 `purchase_item` 时游戏会再次检查，购买会立即消耗金币或信仰值。

## 环境变量

在 MCP 客户端的服务器配置中设置以下变量。各开关默认关闭。布尔开关的值为空，或设为 `0`、`false`、`no`、`off` 时表示关闭。`CIV_MCP_DISABLE_LUA` 是例外，任何非空值都会移除对应工具。

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `CIV_MCP_LANGUAGE` | 未设置 | 使用 `zh-Hans` 启用简体中文输出。默认使用英文，方便基准测试解析。 |
| `CIV_MCP_BIND_SESSION` | 未设置 | 设为 `1` 后按 Codex 会话隔离对局。 |
| `CIV_MCP_ENABLE_WEB` | 未设置 | 在标准模式下开启只读仪表盘 API。 |
| `CIV_MCP_WEB_HOST` | `127.0.0.1` | 仪表盘监听地址。接口没有身份验证，本机使用时建议保留默认值。 |
| `CIV_MCP_WEB_PORT` | `8000` | 仪表盘的 HTTP 端口。 |
| `CIV_MCP_DISABLE_WEB` | 未设置 | 覆盖 `CIV_MCP_ENABLE_WEB`，保持仪表盘关闭。 |
| `CIV_MCP_DISABLE_LUA` | 未设置 | 从工具列表移除 `run_lua`。 |
| `CIV_MCP_AUTO_RECOVER` | 未设置 | 标准模式下，连续五次连接失败或检测到回合卡住时允许强制重启。未保存的进度可能丢失。 |
| `CIV_MCP_PRUNE_OLD_SAVES` | 未设置 | 将自动存档清理范围扩展至此前的运行记录。具体删除行为见下文。 |
| `CIV_MCP_LINUX_SKIP_LUA_LOAD` | 未设置 | 仅 Linux 有效。跳过局内 Lua 读档，在确认处于主菜单后使用菜单导航。 |

默认只清理当前服务进程写入的自动存档，保留最新八个。开启跨进程清理后，标准模式也会轮换旧的 `0_MCP_*` 存档。通过 `CIV_MCP_SAVE_FILE` 自动启动测试场景时，还会**删除所有这类存档**。绑定模式只清理通过本局归属检查的存档。

## 工作原理

客户端通过标准输入输出向 Python 服务器发送 JSON-RPC 请求。服务器连接游戏的 FireTuner 端口，在合适的 Lua 环境中执行请求，并返回文字摘要。`GameCore_Tuner` 负责读取状态，`InGame` 负责下达指令和查询界面。菜单 OCR 与局内操作相互独立。

[代理操作指南](AGENTS.md) 介绍了每回合的操作顺序、战斗、外交和故障恢复。`CLAUDE.md` 和 `GEMINI.md` 指向同一份指南。[架构图](docs/architecture-diagrams.md) 展示了工具调用如何传递到游戏引擎。

[兼容性测试](tests/test_upstream_surface.py) 核对[上游 b7b07ea](https://github.com/lmwilki/civ6-mcp/tree/b7b07eab5447fea59364835fa2325003c955cf0c) 的 76 个工具签名。[server.py](src/civ_mcp/server.py) 负责工具注册、会话绑定和请求串行化，各类操作位于[工具目录](src/civ_mcp/tools/)。[回合提交](src/civ_mcp/end_turn.py)只有一个入口，[状态读取](src/civ_mcp/turn_observation.py)、[待办核对](src/civ_mcp/turn_blockers.py)和[中断恢复](src/civ_mcp/turn_recovery.py)各自独立。

## 基准测试与开发

[基准测试程序](evals/civbench.py) 用于评估代理在战争迷雾下的长期规划、资源管理、策略调整和外交能力。无人值守测试会自动开启故障恢复和旧存档清理。建议将测试存档与需要保留的个人存档分开。[网页应用](web/) 支持按回合回放已记录的对局。

安装项目后，在仓库根目录运行离线测试。

```bash
uv run --no-sync pytest tests -q
```

`tests/` 中的测试无需启动游戏。`scripts/test_*.py` 是需要真实游戏的手动检查脚本，pytest 不会自动运行它们。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。原项目作者为 Liam Wilkinson。
