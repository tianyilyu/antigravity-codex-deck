# Antigravity Codex Deck

[English](README.md) | [简体中文](README_ZH.md)

**Antigravity Codex Deck** 是面向 **Google Antigravity** 的开源多 Agent 协同插件：由 **Gemini** 担任主控架构师与人类交互窗口，由 **OpenAI Codex CLI** 作为后台沙箱执行子代理，并配套原生 **`Codex Monitor`** 侧边栏监控面板（`ui://codex-worker/monitor.html`）与**三模式模型/推理强度硬控制栏**。

---

## 核心痛点与解法

1. **彻底摆脱 GPT“不是……而是……”防御性废话与长篇套话**：人类只与 Gemini 用自然语言对齐方案；Codex 退居后台沙箱以确定性工程师指令运行，只负责改代码、跑测试、修报错，并返回精简事实摘要。
2. **非阻塞多代理 Fleet + 突破 3 分钟 MCP 超时**：`codex_start` 与异步续跑 `codex_reply_start` 均支持**不限时后台执行**（默认 `timeout_sec=0`），并配合 `codex_wait_any` 与 Antigravity 原生 `invoke_subagent` 异步托管，让主对话始终保持可打断、可随时增派的状态。
3. **对话级隔离与全链路透明监控（外层 Fleet + 内层动态子代理 + 原生排版 + 行级 Diff）**：打开右侧边栏或左侧全局视图中的 **Codex Monitor**，可直接使用：
   * **对齐 Codex 侧边栏的对话分组与极简顶栏**：控制栏默认收拢为单行紧凑条（保留一键强度切换，高级模型/线路设置按需展开）；视图提供 **本对话 / 按项目 / 全部**，后端快照自动汇总可读的 `conversations` 列表，即便从右侧插件栏进入且宿主未传递 `conversation_id`，依然可通过对话下拉框或 `线程/历史` 分组列表一键切换对应的 Antigravity 对话链路（含早期未绑定记录与 `↩ 续跑` 标记）；
   * 多路并发 **Fleet 协作总览卡片**（严格区分实时运行中与服务重启后 **`已断开`** 历史任务，不再把已断开任务误报为 running，且支持在 `线程/历史` 中直接删除/归档与自动保留清理）、Codex 内部 `spawn_agent` **子代理树状轨迹**，以及 `codex_start` / `codex_run` / `codex_reply*` 原生多模态图片直传（`images=[...]` -> `--image=...`，无需手转 Base64）；
   * **原生级 Markdown 与命令行分层渲染**：完整支持 GFM 表格滚动、有序列表与代码块，本地文件链接自动渲染为可点击 **`📄 文件胶囊`**（自动剥离 `#L` 行号防二次编码），Shell 命令自动解包 `-lc` 壳并拆分命令行与退出码徽章；
   * **Git 与非 Git 目录均支持的行级 Diff**、一键 **`Open` / `Stop` / `纠偏`** 与可折叠 **历史与会话管理抽屉**（支持 `★` 置顶保护、改名、归档、安全删除与自动保留策略）。
4. **控制栏硬锁定 + 长时运行内存与生命周期加固**：顶部一键强度按钮（`auto` | `low` | `medium` | `high` | `xhigh` | `max`）与三模式服务端策略持久化于 `~/.codex/worker_defaults.json`（`0600`）；后台支持已完成任务内存淘汰、摘要与 rollout LRU 缓存、配置热变更感知缓存、前端 `app.onteardown` 轮询销毁、旧进程孤儿态识别与并发任务数保护（`CODEX_WORKER_MAX_CONCURRENT_JOBS`）。
5. **开箱即用 + 可选 `cc-switch` 多中转站联动**：纯官方 `OPENAI_API_KEY` / `codex login` 用户零配置直接可用；如果你使用 [`cc-switch`](https://github.com/farion1231/cc-switch) 管理多条公益站/中转站线路，插件会自动发现全部线路并支持单次任务临时隔离切换。
6. **单文件前端（运行时零 Node 依赖）**：前端通过 `@modelcontextprotocol/ext-apps` 与 `esbuild` 预打包为单个自包含 HTML（[monitor.html](mcp_server/ui/dist/monitor.html)），严格遵守 Antigravity 默认 `default-src 'none'` CSP；运行时仅需 Python（`uv`）。

---

## 整体架构

```mermaid
flowchart LR
    U["开发者"] -->|"自然语言需求 / 插话"| G["Gemini 主控 + Flash 托管子代理"]
    U <-->|"一键强度 / Fleet 总览 / Stop / 纠偏"| UI["Codex Monitor (aux_pane & global MCP App)"]
    G -->|"codex_start / codex_reply_start / codex_wait_any / codex_steer"| S["server.py (19 个 MCP 工具: 13 模型 + 6 UI 专用)"]
    UI <-->|"1.5s 轮询 + 控制与纠偏接口 (app-only)"| S
    S -->|"读取配置与锁定策略"| CFG["~/.codex/ (config.toml, worker_defaults.json, 可选 cc-switch.db)"]
    S -->|"流式解析 + 子线程穿透"| R["runner.py + rollouts.py -> worker_jobs/<id>.json + sessions/**/rollout-*.jsonl"]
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
| `codex_start` | 后台异步启动 Codex（默认 `timeout_sec=0` 不限时，支持 `title`、`batch_id`、`role`、`worktree=True`、原生传图 `images=[...]`、`conversation_id`），立即返回 `job_id`。 |
| `codex_reply_start` | 基于既有 `thread_id` 后台异步续跑多轮对话（默认 `timeout_sec=0`，支持原生传图 `images=[...]`，自动继承 `conversation_id`/`root_conversation_id` 并在审查线程上保留 `read-only` 沙箱；支持显式传入 `batch_id`/`role`/`parent_job_id`）。 |
| `codex_wait` / `codex_wait_any` | 事件驱动等待单个任务完成（`codex_wait`）或并发 Fleet 批次中任一/全部任务完成（`codex_wait_any`）。 |
| `codex_steer` | 安全中止运行中的任务（或接续已完成任务）并沿原 `thread_id` 注入纠偏指令，自动关联 `parent_job_id`。 |
| `codex_status` | 按 `job_id` 查询精简实时进度、`changed_files` 与最终总结。 |
| `codex_monitor` | 打开或刷新侧边栏 / 左侧全局 **Codex Monitor** 交互界面（支持按对话 / 工作区 / 全部隔离视图）。 |
| `codex_run` | 同步执行短任务（默认 `timeout_sec=150`，附带 MCP 进度流）。 |
| `codex_reply` | 同步续跑已有 `thread_id`（`timeout_sec=150`，适合 2 分钟内小追问）。 |
| `codex_review` | 只读代码审查（未提交改动、分支 diff 或指定 commit）。 |
| `codex_cancel` | 中止运行中的后台任务。 |
| `codex_list_jobs` | 按「实时运行中 → 置顶 → 最新启动」顺序列出任务（含 `batch_id`、`role`、`latest_step`、`+added/-removed` 汇总）。 |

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
* **最小权限沙箱与上游 403/401 熔断保护**：代码实现使用 `workspace-write`，代码审查与审计强制 `read-only`（续跑/纠偏自动保留只读约束）；流式读取遇到上游 `403 Forbidden` / `401 Unauthorized` 策略拒绝时立即中止子进程、阻止 CLI 反复重试撞风控。多轮 `codex_reply` 续跑请保持在当前激活线路（临时切换其他 `cc-switch` 线路仅作用于单次任务的临时 `CODEX_HOME`）。

---

## 开发与测试

```bash
# 运行离线单元测试
uv sync --directory mcp_server --frozen
uv run --directory mcp_server --frozen python -m unittest discover -s tests -v

# 运行前端测试、类型检查并重新构建单文件 Codex Monitor
npm --prefix mcp_server/ui ci
npm --prefix mcp_server/ui test
./mcp_server/ui/node_modules/.bin/tsc --noEmit --target es2022 --module esnext --moduleResolution bundler --strict mcp_server/ui/src/monitor.ts
npm --prefix mcp_server/ui run build
git diff --exit-code -- mcp_server/ui/dist/monitor.html
```

## 开源协议

[MIT](LICENSE)
