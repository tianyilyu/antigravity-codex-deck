# Changelog

All notable changes to **Antigravity Codex Deck** are documented in this file.

## [3.1.0] - 2026-12-14

### Fixed (P0 Correctness & Lifecycle)
- **Scoped bulk session cleanup**: `codex_app_manage_sessions` and `runner.manage_sessions` now share the active view predicate (`scope`, `conversation_id`, `root_conversation_id`, `cwd_filter`, `search`) and block legacy fallback retries on destructive bulk actions.
- **Atomic terminal finalization**: Jobs stay protected in-flight until Git diff collection and rollout enrichment complete, preventing premature `codex_wait` results and concurrent delete/persist races.
- **Review read-only preservation**: `codex_review` explicitly records `sandbox="read-only"` and continuations/steers preserve the read-only contract even for legacy review records.
- **Cancellation, steering, and UI action priority**: `codex_steer` validates `thread_id` before cancelling; `codex_app_cancel` and `codex_app_steer` surface failures accurately; Monitor separates `pollInFlight` from `actionInFlight` so `Stop`/`Steer` clicks are never dropped during polling.
- **Unified monotonic timeout & bounded stderr**: Single deadline covers `stdin.drain()`, `stdout`, bounded `stderr` tail, and process reaping without leaking reader tasks.
- **Persistence fault isolation**: Initial registration is transactional; JSON remains authoritative while Markdown export, Git, rollout, or retention warnings never corrupt a successful CLI exit (`exit_code=0`).
- **Mode-aware execution directives**: Split stdin directive builder so edit-only output contracts do not clash with read-only audits/reviews, and corrected the Monitor UI label to `附加执行指令 (stdin)`.

### Added & Improved (P1 Performance, Observability, Modularization & Safety)
- **Upstream 403/401 Fail-Fast circuit breaker**: Immediately terminates the subprocess on non-transient `403 Forbidden` / `401 Unauthorized` policy rejections to stop repeated CLI retries.
- **Modularized backend & frontend**: Extracted `mcp_server/rollouts.py` (with shared per-snapshot `thread_id -> Path` index and finalized turn-boundary guards), `mcp_server/ui/src/monitor-state.ts`, and `mcp_server/ui/src/monitor-format.ts`.
- **Summary cache & Git `-z` parsing**: Prevented sequential-scan LRU eviction cascades above `MAX_SUMMARY_CACHE_ENTRIES`; switched Git status/numstat parsing to NUL-delimited `-z` with `core.quotepath=false` for filenames containing spaces and Unicode.
- **Resilient non-blocking capabilities**: Offloaded `codex_capabilities` with `asyncio.to_thread()`, guarded `load_defaults()` types, and isolated malformed `cc-switch` provider rows.
- **Monitor state & slow-job observability**: Merged `codex_set_defaults` metadata without wiping active job views; added poll generation arbitration, teardown guards, hidden-tab polling pause, lazy timeline rendering + LRU Markdown cache, URI double-encoding fix, per-model reasoning effort filtering, activity freshness timestamps, accurate lifetime step counts, and deterministic milestone summaries.
- **Automated frontend test suite**: Added `npm --prefix mcp_server/ui test` (`node --test`) and declared `zod` directly in `mcp_server/ui/package.json`.

### Documentation, CI & Packaging (P2)
- Aligned `README.md`, `README_ZH.md`, and `skills/codex-worker/SKILL.md` (19 MCP tools, ordering rules, provider lifecycle, model escalation guidance).
- Updated `.github/workflows/ci.yml` to run shell syntax checks, `npm test`, and committed `dist/monitor.html` freshness verification (`git diff --exit-code`).
- Updated `scripts/install.sh` and `scripts/run_server.sh` to use `uv sync --frozen` and honor `CODEX_BIN` precedence.

## [3.0.0] - 2026-12-07
- Simplified Codex Monitor into a Codex-sidebar style layout with a collapsible single-line Control Strip, live conversation grouping (`conversations` + `__unscoped__`), unified disconnected (`已断开`) job state, and host conversation/workspace auto-follow (`follow_host`).

## [2.4.0] - 2026-12-07
- Added native `--image` vision support across `codex_run`, `codex_start`, `codex_reply`, and `codex_reply_start`, plus Git `--worktree` canonical workspace deduplication and shared parent project discovery.

## [2.3.0] - 2026-12-07
- Added per-conversation scoping (`conversation_id` / `root_conversation_id`), bounded in-memory job windows, LRU summary/rollout caches, and `CODEX_WORKER_MAX_CONCURRENT_JOBS` concurrency protection.
