# Antigravity Codex Deck

[English](README.md) | [简体中文](README_ZH.md)

**Antigravity Codex Deck** packages OpenAI Codex CLI as an async, sandboxed execution subagent for **Google Antigravity**, paired with a native **`Codex Monitor`** side-pane MCP App UI (`ui://codex-worker/monitor.html`) and a **3-mode deterministic Model / Reasoning Effort Control Deck**.

Let **Gemini (Antigravity)** handle architecture, human-facing communication, and final review, while **Codex** handles heavy multi-file implementation, iterative test-fix loops, and independent read-only code reviews—with full live visibility and zero Node runtime dependency.

---

## Why Use This?

1. **Non-Blocking Multi-Agent Fleet + Native Reactive Wakeup**: Dispatch parallel or long-running Codex tasks through lightweight Antigravity subagent supervisors (`invoke_subagent`) or `codex_wait_any`, keeping your main Gemini conversation responsive at all times while Antigravity wakes the coordinator reactively on milestones or completion.
2. **Escape Antigravity's 3-Minute MCP Deadline**: Synchronous MCP calls in Antigravity time out at 180 seconds. Both `codex_start` and async follow-up `codex_reply_start` launch background tasks with **no hard wall-clock cutoff** (`timeout_sec=0`), streamed line-by-line to `~/.codex/worker_jobs/`.
3. **Codex-Sidebar Clarity & Conversation Grouping**: Open **Codex Monitor** in Antigravity's side pane (`aux_pane`) or plugin sidebar (`global`) with streamlined **Conversation / Workspace / All** scoping (`This Chat` pins to the active conversation via host `_meta` & `follow_host`, and includes a human-readable Antigravity conversation switcher + `__unscoped__` legacy bucket even when launched from the global sidebar without a host `conversation_id`; `Workspace` collapses Git `--worktree` checkouts and surfaces shared parent project roots; `All` lists global threads), collapsible **Control Strip** (1-line summary + 1-click effort pills by default, expandable to full model/relay settings), **Conversation-Grouped Thread History** (pin/rename/archive/delete including disconnected/orphaned jobs, plus collapsible retention settings), live **Fleet** overview cards, expandable Codex `spawn_agent` child threads, native-grade GFM **Markdown** rendering with clickable local file & image pills (`#L` line-safe) and unwrapped Shell command cards, per-file `+added/-removed` line stats & inline diffs (Git and non-Git via rollout logs), plus **`Open`**, **`Stop`**, **`Notify Gemini`**, and **`Steer Codex`**.
4. **Deterministic Model & Effort Controls + Bounded Memory Lifecycle**: Switch effort in 1 click via quick pills (`auto`, `low`, `medium`, `high`, `xhigh`, `max`) or fine-tune `policy_mode` (`auto` | `fallback` | `strict`), enforced server-side. Backed by bounded in-memory active windows, LRU-capped summary/rollout caches, `app.onteardown` polling cleanup, stale-process orphan detection, and configurable concurrency limits (`CODEX_WORKER_MAX_CONCURRENT_JOBS`).
5. **Universal + Optional `cc-switch` Multi-Relay Support**: Works out of the box with standard OpenAI API keys or ChatGPT CLI login (`~/.codex/config.toml`), and automatically discovers multiple relays/models/reasoning tiers if you use [`cc-switch`](https://github.com/farion1231/cc-switch).
6. **Single-File MCP App (Zero Runtime Node Dependency)**: The UI is pre-bundled with `@modelcontextprotocol/ext-apps` into a self-contained HTML artifact (`mcp_server/ui/dist/monitor.html`) compliant with Antigravity's `default-src 'none'` CSP. Runtime requires only Python (`uv`).

---

## Architecture

```mermaid
flowchart LR
    U["Developer"] -->|"Task / Chat"| G["Gemini Coordinator + Flash Supervisors"]
    U <-->|"1-Click Effort / Fleet / Steer / Stop"| UI["Codex Monitor (aux_pane & global MCP App)"]
    G -->|"codex_start / codex_reply_start / codex_wait_any / codex_steer"| S["server.py (19 MCP Tools: 13 model + 6 app-only)"]
    UI <-->|"1.5s Polling + Defaults & Steer (app-only)"| S
    S -->|"Reads config & defaults"| CFG["~/.codex/ (config.toml, worker_defaults.json, optional cc-switch.db)"]
    S -->|"Streams & Rollout Tree"| R["runner.py + rollouts.py -> worker_jobs/<id>.json + sessions/**/rollout-*.jsonl"]
    R -->|"codex exec / resume / review"| C["Codex CLI + Internal spawn_agent Children"]
```

---

## 3-Mode Model & Reasoning Effort Policy

Different users and tasks have different quota budgets. Instead of hardcoding a single effort level, **Codex Monitor** provides **1-click Effort Quick Pills** (`auto`, `low`, `medium`, `high`, `xhigh`, `max` — clicking any fixed effort automatically switches to `strict` so your choice always takes effect) alongside three explicit server-enforced policy modes:

| Mode | Behavior | Best For |
| :--- | :--- | :--- |
| **`auto`** *(Default)* | Respects whatever `model` / `reasoning_effort` Gemini selects per task complexity (or falls back to `~/.codex/config.toml`). | Balanced everyday use across mixed trivial and hard tasks. |
| **`fallback`** | Uses Gemini's explicit parameters when provided; fills any omitted field with your personal preference from `worker_defaults.json`. | Setting a personal baseline (e.g., default `high` or `low`) while allowing per-task overrides. |
| **`strict`** | Forces your locked `provider_name`, `model`, and `reasoning_effort` from `worker_defaults.json` on every Codex call, overriding caller arguments. | High-stakes debugging (`max`/`xhigh`) or strict quota conservation (`low`). |

---

## Prerequisites

1. **Google Antigravity** (Desktop App or IDE).
2. **Codex CLI** installed and authenticated:
   * Either `codex` on `PATH` (`npm i -g @openai/codex` or `brew install codex`), **or** macOS ChatGPT desktop's bundled CLI, **or** set `CODEX_BIN=/path/to/codex`.
   * Configured via `codex login`, `OPENAI_API_KEY`, `~/.codex/config.toml`, or `cc-switch`.
3. **[`uv`](https://docs.astral.sh/uv/)** (`>= 0.5`) for isolated Python environment management.
   *(Node.js is **only** needed if you edit and rebuild `mcp_server/ui/src/monitor.ts`.)*

---

## Quick Start

```bash
git clone https://github.com/tianyilyu/antigravity-codex-deck.git
cd antigravity-codex-deck
./scripts/install.sh
```

Then restart or refresh **Plugins / MCP Servers** in Antigravity:
* Open **Codex Monitor** from the side-pane **`+`** menu or left sidebar;
* Or ask Gemini in chat: *"Check Codex capabilities and use `codex-worker` to implement & test ..."*.

<details>
<summary>Alternative: Manual registration via <code>mcp_config.json</code> (without plugin symlink)</summary>

If you prefer registering only the MCP server in `~/.gemini/config/mcp_config.json` (so tool names remain unprefixed) and pointing `~/.gemini/config/skills.json` at `skills/`:

```json
{
  "mcpServers": {
    "codex-worker": {
      "command": "/ABSOLUTE/PATH/TO/antigravity-codex-deck/mcp_server/.venv/bin/python",
      "args": [
        "/ABSOLUTE/PATH/TO/antigravity-codex-deck/mcp_server/server.py"
      ]
    }
  }
}
```

</details>

---

## MCP Tools Reference

### Model-Visible Tools

| Tool | Purpose |
| :--- | :--- |
| `codex_capabilities` | Inspect active `config.toml`, model catalog, `available_efforts`, `defaults` policy, optional `cc-switch` providers, and optional `/v1/models` probe. |
| `codex_start` | Launch an async Codex task (`timeout_sec=0`, optional `title`, `batch_id`, `role`, `worktree=True`, native `images=[...]`, `conversation_id`). Returns `job_id` immediately. |
| `codex_reply_start` | Launch an async follow-up turn (`timeout_sec=0`) on an existing `thread_id` (supports native `images=[...]`, automatically inherits `conversation_id`/`root_conversation_id` and preserves `read-only` sandbox on review threads; accepts explicit `batch_id`/`role`/`parent_job_id`). |
| `codex_wait` / `codex_wait_any` | Block cleanly until a single job completes (`codex_wait`) or until `"any"` / `"all"` jobs in a Fleet batch finish (`codex_wait_any`). |
| `codex_steer` | Interrupt a running Codex job (or resume a finished one) on its `thread_id` with updated guidance linked via `parent_job_id`. |
| `codex_status` | Poll compact live events, status, `changed_files`, and final `summary` by `job_id`. |
| `codex_monitor` | Open or refresh the interactive **Codex Monitor** side-pane UI (`aux_pane` & `global`, scoped by conversation/workspace/all). |
| `codex_run` | Synchronous execution (`timeout_sec=150` default) with MCP `notifications/progress` streaming for short tasks under 2 minutes. |
| `codex_reply` | Synchronous follow-up turn (`timeout_sec=150`) using `thread_id`. |
| `codex_review` | Run a read-only code review on uncommitted changes, a branch diff, or a commit. |
| `codex_cancel` | Terminate a running background job. |
| `codex_list_jobs` | List recent and active jobs ordered live-running first, then pinned, then newest-first, with `batch_id`, `role`, `latest_step`, and line-change totals. |

### App-Only Tools (`visibility: ["app"]`)

Hidden from the LLM to save context tokens; invoked solely by **Codex Monitor**:
* `codex_monitor_snapshot` — Fetch full timeline (`full_events`), per-file diffs, `subagents` rollout tree, `defaults`, `capabilities`, `session_policy`, and `session_stats`.
* `codex_get_defaults` / `codex_set_defaults` — Read and atomically persist `~/.codex/worker_defaults.json` (`0600`).
* `codex_app_cancel` — Stop a running job (from the UI **Stop** button or Fleet card).
* `codex_app_steer` — Interrupt/resume a Codex thread directly from the UI and focus the newly spawned job.
* `codex_app_manage_sessions` — Pin, rename, archive/restore, delete, bulk-clean sessions, and configure retention policies (`~/.codex/worker_session_policy.json`).

---

## Security & Privacy

* **Secret Isolation**: `cc-switch.db` and `config.toml` credentials are never returned by `codex_capabilities` or `codex_monitor_snapshot`. Temporary alternate-provider `CODEX_HOME` directories are created with `0700`/`0600` permissions and cleaned up in `finally:`.
* **Private Job Logs**: Execution snapshots (`*.json` and `*.md`) are written atomically to `~/.codex/worker_jobs` (`0700` dir, `0600` files) with strict hexadecimal `job_id` validation to block path traversal.
* **Least-Privilege Sandboxing & Upstream Fail-Fast**: Defaults to `workspace-write` for edits and enforces `read-only` for audits/reviews (preserved across `codex_steer`/follow-ups). On non-transient upstream `403 Forbidden` / `401 Unauthorized` policy rejections, `runner.py` immediately terminates the child process instead of burning retries. Keep multi-turn `codex_reply` follow-ups on the active provider (alternate providers use temporary `CODEX_HOME` directories scoped to a single job).

---

## Development & Testing

```bash
# 1. Run Python unit tests
uv sync --directory mcp_server --frozen
uv run --directory mcp_server --frozen python -m unittest discover -s tests -v

# 2. Test, type-check, and rebuild the single-file Codex Monitor UI (requires Node 20+)
npm --prefix mcp_server/ui ci
npm --prefix mcp_server/ui test
./mcp_server/ui/node_modules/.bin/tsc --noEmit --target es2022 --module esnext --moduleResolution bundler --strict mcp_server/ui/src/monitor.ts
npm --prefix mcp_server/ui run build
git diff --exit-code -- mcp_server/ui/dist/monitor.html
```

## License

[MIT](LICENSE)
