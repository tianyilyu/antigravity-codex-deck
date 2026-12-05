# Antigravity Codex Deck

[English](README.md) | [简体中文](README_ZH.md)

**Antigravity Codex Deck** 是面向 **Google Antigravity** 的开源多 Agent 协同插件：由 **Gemini** 担任主控架构师与人类交互窗口，由 **OpenAI Codex CLI** 作为后台沙箱执行子代理，并配套原生 **`Codex Monitor`** 侧边栏监控面板（`ui://codex-worker/monitor.html`）与**三模式模型/推理强度硬控制栏**。

---

## 核心痛点与解法

1. **彻底摆脱 GPT“不是……而是……”防御性废话与长篇套话**：人类只与 Gemini 用自然语言对齐方案；Codex 退居后台沙箱以确定性工程师指令运行，只负责改代码、跑测试、修报错，并返回精简事实摘要。
2. **非阻塞多代理 Fleet + 突破 3 分钟 MCP 超时**：`codex_start` 与异步续跑 `codex_reply_start` 均支持**不限时后台执行**（默认 `timeout_sec=0`），并配合 `codex_wait_any` 与 Antigravity 原生 `invoke_subagent` 异步托管，让主对话始终保持可打断、可随时增派的状态。
3. **双层透明监控（外层 Fleet + 内层 Codex 动态子代理 + 全工作区行级 Diff）**：打开右侧边栏或左侧全局视图中的 **Codex Monitor**，可实时查看：
   * 多路并发 **Fleet 协作总览卡片**（角色、状态、最新动作、`+新增/-删除` 行数、一键聚焦与中止）与 Codex 内部 `spawn_agent` 动态派生的**子代理树状轨迹**；
   * 完整派单 Prompt 与任务标题、可筛选时间线（思考、命令与输出、文件变更、报错）；
   * **Git 与非 Git 目录均支持的行级 Diff**（Git 仓库通过工作区/父仓采集，非 Git 目录直接由 Codex rollout 日志提取 `FileChange`）；
   * 一键 **`Open`** 跳转文件、一键 **`Stop`** 中止进程、**`通知 Gemini` / `中断并纠偏 Codex`** 双通道指令框，以及可折叠的 **历史与会话管理抽屉**（支持 `★` 置顶保护、改名、归档、安全删除、按项目 `cwd` 与关键词过滤，以及可配置自动归档/清理保留策略）。
4. **用控制栏一键按钮硬锁定模型与推理强度（告别玄学 Prompt）**：在 **Codex Monitor** 顶部既可使用**一键强度按钮**（`auto` | `low` | `medium` | `high` | `xhigh` | `max`，选中固定强度时自动切为 `strict` 锁定），也可精细调节 `Provider`、`Model` 与策略模式（`auto` / `fallback` / `strict`），持久化写入 `~/.codex/worker_defaults.json`（`0600`），由服务端通过 `-m` 与 `-c model_reasoning_effort=...` 硬性执行。
5. **开箱即用 + 可选 `cc-switch` 多中转站联动**：纯官方 `OPENAI_API_KEY` / `codex login` 用户零配置直接可用；如果你使用 [`cc-switch`](https://github.com/farion1231/cc-switch) 管理多条公益站/中转站线路，插件会自动发现全部线路并支持单次任务临时隔离切换。
6. **单文件前端（运行时零 Node 依赖）**：前端通过 `@modelcontextprotocol/ext-apps` 与 `esbuild` 预打包为单个自包含 HTML（[monitor.html](mcp_server/ui/dist/monitor.html)），严格遵守 Antigravity 默认 `default-src 'none'` CSP；运行时仅需 Python（`uv`）。

---

## 整体架构

```mermaid
flowchart LR
    U["开发者"] -->|"自然语言需求 / 插话"| G["Gemini 主控 + Flash 托管子代理"]
    U <-->|"一键强度 / Fleet 总览 / Stop / 纠偏"| UI["Codex Monitor (aux_pane & global MCP App)"]
    G -->|"codex_start / codex_reply_start / codex_wait_any / codex_steer"| S["server.py (18 个 MCP 工具 + 策略引擎)"]
    UI <-->|"1.5s 轮询 + 控制与纠偏接口 (app-only)"| S
    S -->|"读取配置与锁定策略"| CFG["~/.codex/ (config.toml, worker_defaults.json, 可选 cc-switch.db)"]
    S -->|"流式解析 + 子线程穿透"| R["runner.py -> worker_jobs/<id>.json + sessions/**/rollout-*.jsonl"]
    R -->|"codex exec / resume / review"| C["Codex CLI + 内部 spawn_agent 子代理"]
```

---

## 三模式模型与推理强度策略

不同用户对成本、速度和深度要求不同。**Codex Monitor** 控制栏提供三种服务端硬策略：

| 模式 | 行为说明 | 适用场景 |
| :--- | :--- | :--- |
| **`auto`** *(开源默认)* | 尊重 Gemini 根据任务难度传入的 `model` / `reasoning_effort`（未传时遵循 `~/.codex/config.toml`）。 | 日常混合难度开发，兼顾速度与智能度。 |
| **`fallback`** | Gemini 显式传参时优先听从；缺省字段自动由你的 `worker_defaults.json` 补齐。 | 设定个人基线偏好（如默认 `high` 或 `low`），同时保留单次覆盖灵活性。 |
| **`strict`** | **强制覆盖**：无论上层调用传什么参数，服务端一律强行使用控制栏锁定的供应商、模型与思考强度。 | 疑难攻坚强锁 `max`/`xhigh`，或省额度阶段强锁 `low`。 |

---

## 环境要求

1. **Google Antigravity**（桌面端或 IDE）。
2. 已安装并完成鉴权的 **Codex CLI**：
   * `PATH` 中有 `codex`（如 `npm i -g @openai/codex` 或 `brew install codex`），或 macOS ChatGPT 桌面版内置 CLI，或设置环境变量 `CODEX_BIN`；
   * 通过 `codex login`、`OPENAI_API_KEY`、`~/.codex/config.toml` 或 `cc-switch` 完成认证。
3. **[`uv`](https://docs.astral.sh/uv/)**（Python 环境管理）。*注：普通用户无需安装 Node.js；仅二次开发修改前端时需要 Node 20+。*

---

## 快速开始

```bash
git clone https://github.com/tianyilyu/antigravity-codex-deck.git
cd antigravity-codex-deck
./scripts/install.sh
```

完成后，在 Antigravity 界面刷新/重启 **Plugins / MCP Servers**：
* 从右侧边栏 **`+`** 菜单或左侧栏即可打开 **Codex Monitor**；
* 或在对话中直接让 Gemini 调用 `codex-worker`（例如：*“先查可用模型和强度，再用 `codex-worker` 实现并跑通测试”*）。

---

## MCP 工具一览（共 19 个）

### 模型可调用工具（13 个）

| 工具 | 作用 |
| :--- | :--- |
| `codex_capabilities` | 探测当前 `config.toml`、模型列表、`available_efforts`、`worker_defaults`、可选 `cc-switch` 线路与 `/v1/models`。 |
| `codex_start` | 后台异步启动 Codex（默认 `timeout_sec=0` 不限时，支持 `title`、`batch_id`、`role`、`worktree=True`），立即返回 `job_id`。 |
| `codex_reply_start` | 基于既有 `thread_id` 后台异步续跑多轮对话（默认 `timeout_sec=0`，支持 `batch_id`、`role`、`parent_job_id`）。 |
| `codex_wait` / `codex_wait_any` | 事件驱动等待单个任务完成（`codex_wait`）或并发 Fleet 批次中任一/全部任务完成（`codex_wait_any`）。 |
| `codex_steer` | 安全中止运行中的任务（或接续已完成任务）并沿原 `thread_id` 注入纠偏指令，自动关联 `parent_job_id`。 |
| `codex_status` | 按 `job_id` 查询精简实时进度、`changed_files` 与最终总结。 |
| `codex_monitor` | 打开或刷新侧边栏 / 左侧全局 **Codex Monitor** 交互界面。 |
| `codex_run` | 同步执行短任务（默认 `timeout_sec=150`，附带 MCP 进度流）。 |
| `codex_reply` | 同步续跑已有 `thread_id`（`timeout_sec=150`，适合 2 分钟内小追问）。 |
| `codex_review` | 只读代码审查（未提交改动、分支 diff 或指定 commit）。 |
| `codex_cancel` | 中止运行中的后台任务。 |
| `codex_list_jobs` | 按时间倒序列出最近与运行中任务（含 `batch_id`、`role`、`latest_step`、`+added/-removed` 汇总）。 |

### UI 专用工具（6 个，`visibility: ["app"]`）

对大模型隐藏以节省上下文 token，仅由 **Codex Monitor** 界面调用：
* `codex_monitor_snapshot` — 获取完整时间线（`full_events`）、行级 Diff、`subagents` 子线程树、`defaults`、`capabilities` 与会话统计。
* `codex_get_defaults` / `codex_set_defaults` — 读写 `~/.codex/worker_defaults.json`（`0600`）。
* `codex_app_cancel` — 从界面 **Stop** 按钮或 Fleet 卡片直接中止任务。
* `codex_app_steer` — 从界面输入框直接中止/续跑当前 Codex 线程并切换聚焦。
* `codex_app_manage_sessions` — 置顶（Pin）、改名、归档/恢复、删除、批量清理与保存保留策略（`~/.codex/worker_session_policy.json`）。

---

## 安全与隐私设计

* **零密钥外泄**：`cc-switch.db` 与 `config.toml` 中的 Bearer Token / API Key 永远不会返回给模型或前端 UI；临时切换其他 `cc-switch` 供应商时创建 `0700`/`0600` 临时 `CODEX_HOME` 并在 `finally` 中销毁。
* **私有任务日志**：JSON 与 Markdown 轨迹原子写入 `~/.codex/worker_jobs`（`0700` 目录、`0600` 文件），并校验 12–32 位十六进制 `job_id` 防止路径穿越。
* **最小权限沙箱**：代码实现使用 `workspace-write`，代码审查与审计强制 `read-only`，可选开启 `--worktree` 隔离并发改动。

---

## 开发与测试

```bash
# 运行离线单元测试
uv sync --directory mcp_server
uv run --directory mcp_server python -m unittest discover -s tests -v

# 重新构建并校验单文件 Codex Monitor 前端
npm --prefix mcp_server/ui ci
./mcp_server/ui/node_modules/.bin/tsc --noEmit --target es2022 --module esnext --moduleResolution bundler --strict mcp_server/ui/src/monitor.ts
npm --prefix mcp_server/ui run build
```

## 开源协议

[MIT](LICENSE)
