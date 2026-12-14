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
active Codex CLI credentials (or optional `cc-switch` providers) and the live `Codex Monitor`
side-pane UI.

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
  or domain-specific non-coding workflows unless isolating a standalone coding submodule.

## 2. Dynamic Model & Reasoning Effort Policy (`codex_capabilities`)

Never hardcode model names or reasoning levels. At the start of a Codex delegation (or
when the user asks what models/intensities are available), call `codex_capabilities()`:
- Respect `defaults.policy_mode` configured by the user in **Codex Monitor**:
  - `strict`: The server enforces the user's locked provider/model/effort automatically.
  - `fallback`: If you omit `model`/`reasoning_effort`, the user's saved baseline applies.
  - `auto`: Choose model & reasoning effort proportionally to task difficulty from `catalog_models` / `available_efforts` (avoid hardcoding model slugs):
    - Straightforward boilerplate, bounded fixes, or quick review -> standard model at `low` or `medium`.
    - Multi-file implementation or iterative test-fix debugging -> standard model at `high`.
    - Broad architecture audits, subtle concurrency/lifecycle reproductions, or high-stakes reviews -> top reasoning model at `high`/`xhigh`, escalating to `max` only for exhaustive or unresolved investigations.
- **Explicit user choice in chat**: Honor the user's requested model, `provider_name`, or reasoning level verbatim (note: in `strict` mode, inform the user if their UI lock is overriding chat parameters).
- **Multi-provider switching**: Pass `provider_name` only when targeting a non-active `cc-switch` provider; keep multi-turn `codex_reply` follow-ups on the active provider.

## 3. Clean Chat Presentation & Spec Dispatch (No Ugly Prompt Walls)

Antigravity renders MCP Tool Call arguments as raw JSON. To keep the main chat readable:
1. **Present the plan in clean Markdown first** in your normal assistant message (or write a concise spec file in the workspace/scratch directory when the spec is long).
2. **Keep the MCP `prompt` argument concise**: pass clear scope, target files (or spec file path), and exact verification command(s) instead of dumping a multi-thousand-character escaped essay into the tool call argument.
3. **Preserve Per-Conversation & Workspace Isolation in Codex Monitor**: When your system context exposes a `Conversation ID` (including inside spawned subagents), pass it as `conversation_id` (and `root_conversation_id` if operating under a parent chat) to `codex_start`, `codex_run`, `codex_reply_start`, `codex_review`, and `codex_monitor` so each Antigravity conversation opens its own isolated Codex timeline automatically. When calling `codex_monitor`, also pass `cwd_filter` pointing to the specific project/repo directory you are working in (important when a parent folder contains multiple repositories).
4. **Native Multimodal Images (`images`)**: Whenever UI screenshots, diagrams, rendered figures, or chart images need to be inspected by Codex, pass their local file paths via `images=[...]` on `codex_start`, `codex_run`, `codex_reply`, or `codex_reply_start` (routed natively to `codex exec --image=...`) instead of converting images to Base64 in the prompt.

## 4. Adaptive Orchestration: Non-Blocking Multi-Agent Fleet + Live `Codex Monitor`

Choose coordination shape dynamically by **task structure** (NOT tied to a fixed model or effort tier like `max`):

- **Fast Single Check (`codex_run` / `codex_review`, expected `< 60s`)**:
  Pass a concise `title` directly. Antigravity enforces a 180s MCP call deadline (`timeout_sec <= 150`).
- **Standard / Deep / Unpredictable Tasks (Default Async Supervision — Non-Blocking Chat)**:
  Keep the main Gemini conversation responsive at all times instead of freezing inside long `codex_wait` chains:
  1. **Parallelize when natural**: If the task decomposes into independent slices or roles (e.g., module A + module B + tests + read-only reviewer), spawn lightweight Antigravity subagents (`invoke_subagent(TypeName="self", Model="flash", ...)` or `define_subagent`) sharing a common `batch_id` and distinct `role`. Use `run_workflow` for scripted N-way fan-out (`parallel` / `pipeline`).
  2. **Even for a single indivisible task**: Prefer wrapping long execution inside a lightweight `flash` Supervisor subagent (`codex_start` + `codex_monitor` + internal `codex_wait` loop) so you keep main chat free to accept user interruptions and receive **Reactive Wakeup** (`send_message`) on milestones, deviations, or completion.
  3. **Self-Correction & Mid-Flight Steering**: Keep `timeout_sec=0` on `codex_start` and `codex_reply_start` (`<= 150s` limits do not apply to async starts). Supervisors inspect `recent_events`/`errors`, auto-correct minor test failures once via `codex_reply_start` or escalate major drift via `send_message`; users or Gemini can also redirect a live thread anytime with `codex_steer` or **Codex Monitor**.
  4. **Concurrent Multi-Job Waiting**: When orchestrating multiple `codex_start` jobs directly from one script or coordinator, use `codex_wait_any(job_ids=[...], wait_mode="any"|"all")` instead of sequentially blocking on one `job_id`.
- **Conflict Guardrail (Mandatory for Concurrent Writes)**:
  - Inside a Git repository, concurrent write workers **must** pass `worktree=True` (or own strictly disjoint directories); read-only auditors pass `sandbox="read-only"`.
  - Inside a non-Git workspace, **never** run two `workspace-write` workers on overlapping files; partition into strictly disjoint subdirectories or keep parallel helpers `read-only`.

## 5. Multi-Turn Follow-Ups, Review & Final Gate

- Capture `thread_id` from `codex_run`, completed `codex_status`, or `codex_wait`; use **`codex_reply_start`** for deep async follow-ups (`timeout_sec=0`), **`codex_reply`** for quick `< 120s` replies, or **`codex_steer`** to redirect a live job without losing thread context.
- Run `codex_review(cwd=..., uncommitted=True)` for an independent read-only second opinion after major edits.
- Never blindly trust a subagent summary: verify `changed_files` / `git_status` / tests (and review/merge `worktree` changes cleanly) before reporting outcomes in direct prose without GPT contrastive filler ("不是……而是……").
