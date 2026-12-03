---
name: codex-worker
description: >-
  Orchestrate the local `codex-worker` MCP server from Antigravity (Gemini) so Gemini
  acts as planner/reviewer and Codex/GPT executes heavy coding, test-fix loops, or
  independent code reviews using the active cc-switch GPT relay quota. Supports dynamic
  discovery and selection of models, cc-switch providers, and reasoning effort levels,
  background async jobs (`codex_start`/`codex_status`), and the live `Codex Monitor`
  side-pane UI (`codex_monitor`). Trigger when the user asks to delegate coding/debugging/review
  to Codex/GPT, specify a Codex model or reasoning intensity, or when a task involves
  multi-file implementation or iterative test/lint fixing where offloading saves quota.
---

# Codex Execution Subagent Orchestration (`codex-worker`)

Use Gemini (Antigravity) as the **human-facing planner and final reviewer**, and delegate
heavy, multi-turn implementation or verification loops to `codex-worker` backed by your
`cc-switch` GPT providers and the live `Codex Monitor` side-pane UI.

## 1. When to Delegate vs. Handle Directly

Delegate to `codex-worker` when **any** of these hold:
- The user explicitly asks to use Codex / GPT (`用 codex`, `让 gpt 执行`, `codex review`,
  or specifies a Codex model / reasoning intensity like `max` / `xhigh` / `high`).
- The task requires **multi-file implementation**, **boilerplate/test generation**, or an
  **iterative edit -> run tests/build -> fix errors loop** (high Antigravity turn count).
- You want an **independent cross-model review** (`codex_review` or `sandbox="read-only"`).

Handle directly in Antigravity (do **NOT** call `codex-worker`) when:
- It is a small 1–2 file edit, quick lookup, or pure Q&A (delegation latency/overhead outweighs savings).
- The task relies on Antigravity-native tools (browser subagent, image generation, artifacts)
  or domain-specific personal skills (`weekly-report`, `paper-deep-read`, `resume-tianyi`, etc.)
  unless isolating a standalone coding submodule.

## 2. Dynamic Model & Reasoning Effort Policy (`codex_capabilities`)

Never hardcode model names or reasoning levels. At the start of a Codex delegation (or
when the user asks what models/intensities are available), call `codex_capabilities()`:
- Respect `defaults.policy_mode` configured by the user in **Codex Monitor**:
  - `strict`: The server enforces the user's locked provider/model/effort automatically.
  - `fallback`: If you omit `model`/`reasoning_effort`, the user's saved baseline applies.
  - `auto`: Choose proportionally to task difficulty from `available_efforts`:
    - Straightforward boilerplate / small script / quick review -> `low` or `medium`.
    - Multi-file implementation / iterative test-fix debugging -> `high`.
    - Hard algorithmic problem, subtle concurrency/architecture issue, or high-stakes review -> `xhigh` or `max` (if supported).
- **Explicit user choice in chat**: Honor the user's requested model, `provider_name`, or reasoning level verbatim (note: in `strict` mode, inform the user if their UI lock is overriding chat parameters).
- **Multi-provider switching**: Pass `provider_name` only when targeting a non-active `cc-switch` provider; keep multi-turn `codex_reply` follow-ups on the active provider.

## 3. Clean Chat Presentation & Spec Dispatch (No Ugly Prompt Walls)

Antigravity renders MCP Tool Call arguments as raw JSON. To keep the main chat readable:
1. **Present the plan in clean Markdown first** in your normal assistant message (or write a concise spec file in the workspace/scratch directory when the spec is long).
2. **Keep the MCP `prompt` argument concise**: pass clear scope, target files (or spec file path), and exact verification command(s) instead of dumping a multi-thousand-character escaped essay into the tool call argument.

## 4. Sync (`codex_run`) vs. Background Async (`codex_start`) + Live `Codex Monitor`

Antigravity enforces a **3-minute (180s) deadline** on single synchronous MCP tool calls:
- **Use `codex_run` (`timeout_sec <= 150`)** only for short tasks expected to finish well under 2 minutes (`low`/`medium` effort, focused checks). Always pass a concise human-readable `title`.
- **Use `codex_start` + `codex_monitor` + `codex_status`** for multi-file coding, test-fix loops, or `high`/`xhigh`/`max` tasks:
  1. Call `codex_start(title=..., ...)` (leave `timeout_sec=0` so deep `max`-effort runs are never cut off prematurely; pass `worktree=True` inside git repos when parallel isolation is needed). Note: keep the concrete task instructions inside `prompt` (concise Markdown) so the user can inspect the exact prompt directly inside **Codex Monitor**.
  2. Immediately call `codex_monitor(job_id=...)` so the **Codex Monitor** side-pane UI opens/updates live (showing the task title, prompt, every command output, per-file line diff stats, Stop button, and Gemini steering input).
  3. Wait cleanly for completion using `codex_wait(job_id, timeout_sec=120)` (which wakes up immediately when Codex finishes; if `status == "running"` after 120s, call `codex_wait` again or inspect `codex_status(job_id)`). Use `codex_cancel(job_id)` to abort early if needed.

## 5. Multi-Turn Follow-Ups, Review & Final Gate

- Capture `thread_id` from `codex_run` or completed `codex_status` and reuse it via `codex_reply`.
- Run `codex_review(cwd=..., uncommitted=True)` for an independent read-only second opinion after major edits.
- Never blindly trust a subagent summary: verify `changed_files` / `git_status` and report outcomes in clean, direct Chinese without GPT's contrastive filler ("不是……而是……").
