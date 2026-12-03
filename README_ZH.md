# Antigravity Codex Deck

[English](README.md) | [简体中文](README_ZH.md)

**Antigravity Codex Deck** 是面向 **Google Antigravity** 的开源多 Agent 协同插件：由 **Gemini** 担任主控架构师与人类交互窗口，由 **OpenAI Codex CLI** 作为后台沙箱执行子代理，并配套原生 **`Codex Monitor`** 侧边栏监控面板（`ui://codex-worker/monitor.html`）与**三模式模型/推理强度硬控制栏**。

---

## 核心痛点与解法

1. **彻底摆脱 GPT“不是……而是……”防御性废话与长篇套话**：人类只与 Gemini 用自然语言对齐方案；Codex 退居后台沙箱以确定性工程师指令运行，只负责改代码、跑测试、修报错，并返回精简事实摘要。
2. **突破 Antigravity 3 分钟同步 MCP 超时限制**：Antigravity 单次同步 MCP 调用有 180 秒硬上限。`codex_start` 支持**不限时后台执行**（默认 `timeout_sec=0`），逐行流式解析事件并持久化到 `~/.codex/worker_jobs/`，彻底避免 `high`/`max` 深度任务跑一半被切断。
3. **像原生 Subagent 一样实时可见、可纠偏**：打开右侧边栏或左侧全局视图中的 **Codex Monitor**，可每 1.5s 自动刷新查看：
   * 完整派单 Prompt 与任务标题（不再只有一串晦涩的 `job_id`）；
   * 实时当前动作横幅 + 可筛选时间线（思考、命令与输出、文件变更、报错）+ Git Diff 预览；
   * 一键 **`Open`** 在 Antigravity 打开改动文件、一键 **`Stop`** 中止失控进程、一键 **`通知 Gemini`** 向主对话发纠偏指令。
4. **用控制栏按钮硬锁定模型与推理强度（告别玄学 Prompt）**：在 **Codex Monitor** 顶部选择 `Provider`、`Model`、`Reasoning Effort`（`low` / `medium` / `high` / `xhigh` / `max`）与策略模式（`auto` / `fallback` / `strict`），持久化写入 `~/.codex/worker_defaults.json`（`0600`），由服务端通过 `-m` 与 `-c model_reasoning_effort=...` 硬性执行。
5. **开箱即用 + 可选 `cc-switch` 多中转站联动**：纯官方 `OPENAI_API_KEY` / `codex login` 用户零配置直接可用；如果你使用 [`cc-switch`](https://github.com/farion1231/cc-switch) 管理多条公益站/中转站线路，插件会自动发现全部线路并支持单次任务临时隔离切换。
6. **单文件前端（运行时零 Node 依赖）**：前端通过 `@modelcontextprotocol/ext-apps` 与 `esbuild` 预打包为单个自包含 HTML（[monitor.html](mcp_server/ui/dist/monitor.html)），严格遵守 Antigravity 默认 `default-src 'none'` CSP；运行时仅需 Python（`uv`）。

---

## 整体架构

```mermaid
flowchart LR
    U["开发者"] -->|"自然语言需求 / Plan"| G["Gemini (Antigravity 主控)"]
    U <-->|"模型与强度锁定 / Stop / 纠偏"| UI["Codex Monitor (aux_pane MCP App)"]
    G -->|"清晰 Spec + codex_start / codex_run"| S["server.py (MCP 网关 + 策略引擎)"]
    UI <-->|"1.5s 轮询 + Defaults 接口 (app-only)"| S
    S -->|"读取配置与锁定策略"| CFG["~/.codex/ (config.toml, worker_defaults.json, 可选 cc-switch.db)"]
    S -->|"流式 JSONL 解析"| R["runner.py -> ~/.codex/worker_jobs/<id>.json & .md"]
    R -->|"codex exec / resume / review"| C["Codex CLI (read-only / workspace-write / --worktree)"]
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
