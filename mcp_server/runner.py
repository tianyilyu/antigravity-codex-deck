"""Subprocess execution, live JSONL streaming, rich traces, and job manager for codex-worker."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

DEFAULT_CODEX_BIN = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
    "CodexCLI.app/Contents/MacOS/codex"
)


def resolve_codex_bin() -> str:
    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin:
        found = shutil.which(env_bin)
        return found or env_bin
    found = shutil.which("codex")
    if found:
        return found
    return DEFAULT_CODEX_BIN


CODEX_BIN = resolve_codex_bin()
CODEX_SESSIONS_DIR = Path(
    os.environ.get("CODEX_SESSIONS_DIR")
    or str((Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()) / "sessions")
).expanduser()
JOBS_DIR = Path(
    os.environ.get("CODEX_WORKER_JOBS_DIR")
    or str(Path.home() / ".codex" / "worker_jobs")
).expanduser()
DEFAULTS_FILE = Path(
    os.environ.get("CODEX_WORKER_DEFAULTS_FILE")
    or str(Path.home() / ".codex" / "worker_defaults.json")
).expanduser()
SESSION_POLICY_FILE = Path(
    os.environ.get("CODEX_WORKER_SESSION_POLICY_FILE")
    or str(Path.home() / ".codex" / "worker_session_policy.json")
).expanduser()
_JOB_ID_RE = re.compile(r"^[0-9a-f]{12,32}$")
_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
STREAM_LINE_LIMIT = 4 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
MAX_RECENT_EVENTS = 30
MAX_FULL_EVENTS = 120
MAX_DETAIL_CHARS = 4096
MAX_DIFF_CHARS = 12000
MAX_FILE_PATCH_CHARS = 6000
MAX_PROMPT_CHARS = 16000
MAX_ERRORS = 50
MAX_RAW_TAIL_LINES = 120
MAX_SUMMARY_CACHE_ENTRIES = 1000
MAX_ROLLOUT_CACHE_ENTRIES = 256
MAX_FINISHED_JOBS_IN_MEMORY = 16
PERSIST_THROTTLE_SEC = 0.75
_HUNK_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,(\d+))?\s+@@(.*)$")

_JOBS: dict[str, dict[str, Any]] = {}
_PROCS: dict[str, asyncio.subprocess.Process] = {}
_TASKS: dict[str, asyncio.Task[Any]] = {}
_SUMMARY_CACHE: OrderedDict[str, tuple[int, int, dict[str, Any]]] = OrderedDict()
_ROLLOUT_THREAD_CACHE: OrderedDict[
    tuple[str, str],
    tuple[tuple[tuple[str, int, int], ...], list[dict[str, Any]], list[dict[str, Any]], list[str]],
] = OrderedDict()
_ROLLOUT_STEPS_CACHE: OrderedDict[
    tuple[str, str],
    tuple[tuple[tuple[str, int, int], ...], list[dict[str, Any]], str, str | None],
] = OrderedDict()
_RETENTION_MODES = {"keep_all", "auto_archive", "auto_prune"}


_WORKTREE_RE = re.compile(r"^.+[/\\]\.codex[/\\]worktrees[/\\][^/\\]+[/\\]([^/\\]+)$")
_CANONICAL_WS_CACHE: OrderedDict[str, str] = OrderedDict()


def _resolve_canonical_workspace(cwd_str: str) -> str:
    """Collapse a Git worktree checkout back to its main repository root when detectable."""
    norm = str(Path(cwd_str).expanduser().resolve())
    cached = _CANONICAL_WS_CACHE.get(norm)
    if cached is not None:
        _CANONICAL_WS_CACHE.move_to_end(norm)
        return cached
    resolved = norm
    dot_git = Path(norm) / ".git"
    if dot_git.is_file():
        with contextlib.suppress(OSError, IndexError):
            lines = dot_git.read_text(encoding="utf-8", errors="ignore").splitlines()
            first = lines[0].strip() if lines else ""
            if first.startswith("gitdir:"):
                gitdir_raw = first[7:].strip()
                gitdir_path = Path(gitdir_raw) if Path(gitdir_raw).is_absolute() else (Path(norm) / gitdir_raw)
                gitdir_resolved = gitdir_path.resolve()
                if gitdir_resolved.parent.name == "worktrees" and gitdir_resolved.parent.parent.name == ".git":
                    resolved = str(gitdir_resolved.parent.parent.parent)
    _lru_set(_CANONICAL_WS_CACHE, norm, resolved, 512)
    return resolved


def _repo_aliases_by_name(summaries: list[dict[str, Any]]) -> dict[str, str]:
    """Map unambiguous repository basenames from non-worktree jobs for pruned worktree recovery."""
    counts: dict[str, set[str]] = {}
    for item in summaries:
        raw_cwd = item.get("cwd")
        if not isinstance(raw_cwd, str) or not raw_cwd.strip():
            continue
        if _WORKTREE_RE.match(raw_cwd):
            continue
        canon = _resolve_canonical_workspace(raw_cwd)
        if _WORKTREE_RE.match(canon):
            continue
        name = Path(canon).name
        if name:
            counts.setdefault(name, set()).add(canon)
    return {name: next(iter(paths)) for name, paths in counts.items() if len(paths) == 1}


def _effective_workspace(item: dict[str, Any], repo_aliases: dict[str, str] | None = None) -> str | None:
    ws_root = item.get("workspace_root")
    raw_cwd = item.get("cwd")
    target = ws_root if isinstance(ws_root, str) and ws_root.strip() else raw_cwd
    if not isinstance(target, str) or not target.strip():
        return None
    canon = _resolve_canonical_workspace(target)
    m = _WORKTREE_RE.match(canon)
    if m and repo_aliases and m.group(1) in repo_aliases:
        return repo_aliases[m.group(1)]
    return canon


def _max_concurrent_jobs() -> int:
    raw = os.environ.get("CODEX_WORKER_MAX_CONCURRENT_JOBS", "12").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 12


def _append_job_error(job: dict[str, Any], message: str) -> None:
    clean = message.strip()
    if not clean:
        return
    errors = job.setdefault("errors", [])
    errors.append(clean)
    if len(errors) > MAX_ERRORS:
        del errors[: len(errors) - MAX_ERRORS]


def _lru_set(cache: OrderedDict[Any, Any], key: Any, value: Any, max_entries: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_entries:
        cache.popitem(last=False)


def _evict_finished_jobs_from_memory() -> None:
    """Keep running jobs and a bounded recent window of finished jobs in `_JOBS`."""
    finished = [
        (float(rec.get("finished_at") or rec.get("updated_at") or rec.get("started_at") or 0.0), jid)
        for jid, rec in _JOBS.items()
        if rec.get("status") != "running" and jid not in _PROCS and jid not in _TASKS
    ]
    if len(finished) <= MAX_FINISHED_JOBS_IN_MEMORY:
        return
    finished.sort(key=lambda item: item[0], reverse=True)
    for _, old_id in finished[MAX_FINISHED_JOBS_IN_MEMORY:]:
        _JOBS.pop(old_id, None)


def is_deprecation_noise(msg: str) -> bool:
    noisy_markers = (
        "is deprecated",
        "ignoring 1 unrecognized configuration setting",
        "windows.base_url",
    )
    return any(marker in msg for marker in noisy_markers)


def _truncate(text: str, limit: int = 240, single_line: bool = True) -> str:
    clean = " ".join(text.split()) if single_line else text.strip()
    return clean if len(clean) <= limit else f"{clean[: limit - 3]}..."


def _truncate_markdown(text: str, limit: int = MAX_DETAIL_CHARS) -> str:
    """Truncate multi-line Markdown on line boundaries while keeping fenced code balanced."""
    clean = text.strip()
    if len(clean) <= limit:
        return clean
    cutoff = max(1, limit - 8)
    head = clean[:cutoff]
    last_nl = head.rfind("\n")
    if last_nl >= int(cutoff * 0.6):
        head = head[:last_nl]
    head = head.rstrip()
    fence_count = sum(1 for ln in head.splitlines() if ln.lstrip().startswith("```"))
    if fence_count % 2 == 1:
        return f"{head}\n```\n..."
    return f"{head}\n..."


def _extract_command_meta(event: dict[str, Any]) -> dict[str, Any] | None:
    """Extract structured shell command fields when available."""
    etype = event.get("type")
    if etype not in ("item.started", "item.completed"):
        return None
    item = event.get("item") or {}
    if item.get("type") not in ("command_execution", "local_shell_call"):
        return None
    cmd = str(item.get("command") or item.get("command_line") or "").strip()
    output = str(item.get("aggregated_output") or item.get("output") or "").strip()
    exit_code = item.get("exit_code")
    out_budget = max(512, MAX_DETAIL_CHARS - min(len(cmd), 1024) - 64)
    if len(output) > out_budget:
        output = f"...(truncated)\n{output[-(out_budget - 16) :]}"
    return {
        "command": cmd,
        "output": output,
        "exit_code": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
    }


def _extract_event_details(event: dict[str, Any]) -> tuple[str, str, str] | None:
    """Return `(kind, short_summary, full_detail)` for a Codex JSONL event, or `None`."""
    etype = event.get("type")
    if etype == "thread.started":
        tid = event.get("thread_id") or ""
        msg = f"Session started: {tid}"
        return ("thread.started", msg, msg)
    if etype == "turn.started":
        return ("turn.started", "Turn started", "Turn started")
    if etype == "turn.completed":
        usage = event.get("usage") or {}
        out_tok = usage.get("output_tokens", 0)
        in_tok = usage.get("input_tokens", 0)
        msg = f"Turn completed (in={in_tok}, out={out_tok})"
        return ("turn.completed", msg, json.dumps(usage, ensure_ascii=False))
    if etype == "error":
        msg = (event.get("message") or "").strip()
        if msg and not is_deprecation_noise(msg):
            return ("error", _truncate(msg), _truncate_markdown(msg, MAX_DETAIL_CHARS))
        return None
    if etype in ("item.started", "item.completed"):
        item = event.get("item") or {}
        itype = item.get("type") or "item"
        phase = "started" if etype == "item.started" else "completed"
        if itype == "agent_message":
            text = (item.get("text") or "").strip()
            if not text:
                return None
            return ("agent_message", _truncate(text), _truncate_markdown(text, MAX_DETAIL_CHARS))
        if itype == "error":
            msg = (item.get("message") or "").strip()
            if msg and not is_deprecation_noise(msg):
                return ("error", _truncate(msg), _truncate_markdown(msg, MAX_DETAIL_CHARS))
            return None
        if itype in ("command_execution", "local_shell_call"):
            cmd = str(item.get("command") or item.get("command_line") or "").strip()
            output = str(item.get("aggregated_output") or item.get("output") or "").strip()
            exit_code = item.get("exit_code")
            suffix = f" (exit={exit_code})" if exit_code is not None else ""
            short = _truncate(f"{cmd}{suffix}" if cmd else f"command {phase}")
            parts = []
            if cmd:
                parts.append(f"$ {cmd}{suffix}")
            if output:
                parts.append(output)
            full = _truncate("\n".join(parts) if parts else short, MAX_DETAIL_CHARS, single_line=False)
            return (f"command.{phase}", short, full)
        if itype == "file_change":
            changes = item.get("changes") or item.get("files") or []
            lines = []
            paths = []
            for ch in changes:
                if isinstance(ch, dict):
                    p = ch.get("path") or ""
                    kind = ch.get("kind") or "edit"
                    if p:
                        paths.append(p)
                        lines.append(f"[{kind}] {p}")
                else:
                    paths.append(str(ch))
                    lines.append(str(ch))
            short = _truncate(", ".join(paths[:5]) if paths else f"file_change {phase}")
            full = _truncate("\n".join(lines) if lines else short, MAX_DETAIL_CHARS, single_line=False)
            return (f"file.{phase}", short, full)
        if itype == "reasoning":
            text = (item.get("text") or item.get("summary") or "").strip()
            short = _truncate(text or "reasoning step")
            full = _truncate_markdown(text or "reasoning step", MAX_DETAIL_CHARS)
            return ("reasoning", short, full)
        fallback = str(item.get("name") or item.get("id") or itype)
        return (f"{itype}.{phase}", _truncate(fallback), _truncate(json.dumps(item, ensure_ascii=False), MAX_DETAIL_CHARS, single_line=False))
    return None


def summarize_codex_event(event: dict[str, Any]) -> tuple[str, str] | None:
    """Return `(kind, short_detail)` for a Codex JSONL event, or `None` if ignorable."""
    extracted = _extract_event_details(event)
    if extracted is None:
        return None
    return (extracted[0], extracted[1])


def _derive_job_title(title: str | None, task_preview: str, tool: str) -> str:
    if title and title.strip():
        return _truncate(title.strip(), 60)
    raw = " ".join((task_preview or "").split())
    if not raw:
        return tool
    return _truncate(raw, 56)


def _render_markdown_log(payload: dict[str, Any]) -> str:
    started = datetime.fromtimestamp(payload["started_at"]).strftime("%Y-%m-%d %H:%M:%S")
    heading = payload.get("title") or payload["job_id"]
    lines = [
        f"# Codex Job: {heading} (`{payload['job_id']}` · {payload['status']})",
        "",
        f"- **Tool**: `{payload.get('tool')}` | **Model**: `{payload.get('model') or 'default'}` | **Effort**: `{payload.get('reasoning_effort') or 'default'}` | **Provider**: `{payload.get('provider_name') or 'active'}`",
        f"- **Workspace**: `{payload.get('cwd')}`",
        f"- **Started**: {started} | **Elapsed**: {payload.get('elapsed_sec', 0)}s | **Thread**: `{payload.get('thread_id') or '-'}`",
    ]
    if payload.get("images"):
        imgs = ", ".join(f"`{p}`" for p in payload["images"])
        lines.append(f"- **Images**: {imgs}")
    if payload.get("task_preview"):
        lines.extend(["", "## Prompt Sent to Codex", "", payload["task_preview"]])

    full_events = payload.get("full_events") or []
    if full_events:
        lines.extend(["", "## Execution Timeline", ""])
        for ev in full_events:
            ts_str = datetime.fromtimestamp(ev["ts"]).strftime("%H:%M:%S")
            lines.append(f"### Step {ev['step']} · `{ev['kind']}` ({ts_str})")
            lines.append("")
            detail = (ev.get("detail") or "").strip()
            if ev["kind"].startswith("command.") or ev["kind"].startswith("file."):
                lines.extend(["```text", detail, "```", ""])
            else:
                lines.extend([detail, ""])

    if payload.get("changed_files"):
        lines.extend(["## Changed Files", ""])
        for cf in payload["changed_files"]:
            lines.append(f"- `{cf['status']}` `{cf['path']}`")
        lines.append("")

    if payload.get("diff_preview"):
        lines.extend(["## Diff Preview", "", "```diff", payload["diff_preview"], "```", ""])

    if payload.get("summary"):
        lines.extend(["## Final Summary", "", payload["summary"], ""])

    if payload.get("errors"):
        lines.extend(["## Errors", "", "```text", "\n".join(payload["errors"]), "```", ""])

    return "\n".join(lines)


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _is_live_running(item: dict[str, Any]) -> bool:
    return item.get("status") == "running" and not bool(item.get("orphaned", False))


def _is_live_running_record(item: dict[str, Any]) -> bool:
    job_id = str(item.get("job_id") or "")
    task = _TASKS.get(job_id)
    return (
        job_id in _PROCS
        or (task is not None and not task.done())
        or (item.get("status") == "running" and job_id in _JOBS)
    )


def _build_job_summary(item: dict[str, Any]) -> dict[str, Any]:
    job_id = item.get("job_id")
    live = _JOBS.get(job_id) if isinstance(job_id, str) else None
    if live is not None:
        item = live
    changed_files = item.get("changed_files") or []
    has_stats = any(
        isinstance(changed, dict)
        and any(
            isinstance(changed.get(key), int) and not isinstance(changed.get(key), bool)
            for key in ("added", "removed")
        )
        for changed in changed_files
    )
    total_added = (
        sum(
            changed.get("added", 0)
            for changed in changed_files
            if isinstance(changed, dict)
            and isinstance(changed.get("added"), int)
            and not isinstance(changed.get("added"), bool)
        )
        if has_stats
        else None
    )
    total_removed = (
        sum(
            changed.get("removed", 0)
            for changed in changed_files
            if isinstance(changed, dict)
            and isinstance(changed.get("removed"), int)
            and not isinstance(changed.get("removed"), bool)
        )
        if has_stats
        else None
    )
    recent_events = item.get("recent_events") or []
    latest_detail = (
        recent_events[-1].get("detail", "")
        if recent_events and isinstance(recent_events[-1], dict)
        else ""
    )
    started_at = item.get("started_at", 0)
    return {
        "job_id": item.get("job_id"),
        "title": item.get("title")
        or _derive_job_title(None, item.get("task_preview") or "", item.get("tool") or "codex"),
        "status": item.get("status"),
        "tool": item.get("tool"),
        "model": item.get("model"),
        "reasoning_effort": item.get("reasoning_effort"),
        "provider_name": item.get("provider_name"),
        "batch_id": item.get("batch_id"),
        "role": item.get("role"),
        "parent_job_id": item.get("parent_job_id"),
        "conversation_id": item.get("conversation_id"),
        "parent_conversation_id": item.get("parent_conversation_id"),
        "root_conversation_id": item.get("root_conversation_id"),
        "workspace_root": item.get("workspace_root"),
        "images_count": len(item.get("images") or []),
        "worktree": item.get("worktree", False),
        "orphaned": item.get("status") == "running" and not _is_live_running_record(item),
        "latest_step": _truncate(str(latest_detail or ""), 100),
        "total_added": total_added,
        "total_removed": total_removed,
        "elapsed_sec": round(
            (item.get("finished_at") or time.time()) - started_at, 2
        )
        if live is not None
        else item.get("elapsed_sec"),
        "started_at": item.get("started_at"),
        "thread_id": item.get("thread_id"),
        "cwd": item.get("cwd"),
        "log_file": item.get("log_file"),
        "md_log_file": item.get("md_log_file"),
        "event_count": len(item.get("full_events") or recent_events),
        "changed_files_count": len(changed_files),
        "pinned": bool(item.get("pinned", False)),
        "archived": bool(item.get("archived", False)),
    }


def _cache_job_summary(job: dict[str, Any]) -> None:
    job_id = job.get("job_id")
    if not isinstance(job_id, str):
        return
    try:
        stat = (JOBS_DIR / f"{job_id}.json").stat()
    except OSError:
        _SUMMARY_CACHE.pop(job_id, None)
        return
    _lru_set(
        _SUMMARY_CACHE,
        job_id,
        (stat.st_mtime_ns, stat.st_size, _build_job_summary(job)),
        MAX_SUMMARY_CACHE_ENTRIES,
    )


def _persist_job(job: dict[str, Any], *, force: bool = True) -> None:
    now = time.monotonic()
    last_persisted = float(job.get("_last_persisted_mono") or 0.0)
    if not force and (now - last_persisted) < PERSIST_THROTTLE_SEC:
        return
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(JOBS_DIR, 0o700)
    payload = {k: v for k, v in job.items() if not str(k).startswith("_")}
    payload["elapsed_sec"] = round(
        (payload.get("finished_at") or time.time()) - payload["started_at"], 2
    )
    _atomic_write(JOBS_DIR / f"{job['job_id']}.json", json.dumps(payload, ensure_ascii=False, indent=2))
    job["_last_persisted_mono"] = now
    _cache_job_summary(job)
    try:
        _atomic_write(JOBS_DIR / f"{job['job_id']}.md", _render_markdown_log(payload))
    except Exception as exc:
        warning = f"Markdown export warning: {exc}"
        if warning not in job.get("errors", []):
            _append_job_error(job, warning)
            payload["errors"] = list(job["errors"])
            try:
                _atomic_write(
                    JOBS_DIR / f"{job['job_id']}.json",
                    json.dumps(payload, ensure_ascii=False, indent=2),
                )
                _cache_job_summary(job)
            except Exception as rewrite_exc:
                _append_job_error(job, f"JSON warning write-back failed: {rewrite_exc}")


def _validate_session_policy(raw: Any, *, strict: bool) -> dict[str, Any]:
    defaults = {"retention_mode": "keep_all", "retention_keep": 50, "retention_days": 14}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("Session policy must be an object")
        return defaults
    result = dict(defaults)
    mode = raw.get("retention_mode", defaults["retention_mode"])
    if isinstance(mode, str) and mode in _RETENTION_MODES:
        result["retention_mode"] = mode
    elif strict:
        raise ValueError(f"Invalid retention_mode: {mode}")
    for key, minimum, maximum in (("retention_keep", 5, 1000), ("retention_days", 1, 365)):
        value = raw.get(key, defaults[key])
        if isinstance(value, int) and not isinstance(value, bool) and minimum <= value <= maximum:
            result[key] = value
        elif strict:
            raise ValueError(f"{key} must be an integer from {minimum} to {maximum}")
    return result


def load_session_policy() -> dict[str, Any]:
    try:
        raw = json.loads(SESSION_POLICY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return _validate_session_policy({}, strict=False)
    return _validate_session_policy(raw, strict=False)


def save_session_policy(
    retention_mode: str, retention_keep: int, retention_days: int
) -> dict[str, Any]:
    policy = _validate_session_policy(
        {
            "retention_mode": retention_mode,
            "retention_keep": retention_keep,
            "retention_days": retention_days,
        },
        strict=True,
    )
    SESSION_POLICY_FILE.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(SESSION_POLICY_FILE.parent, 0o700)
    _atomic_write(SESSION_POLICY_FILE, json.dumps(policy, ensure_ascii=False, indent=2))
    return policy


def _new_job_record(
    tool: str,
    cwd: Path,
    model: str | None,
    reasoning_effort: str | None,
    provider_name: str | None,
    task_preview: str = "",
    title: str | None = None,
    directive_note: str = "",
    batch_id: str | None = None,
    role: str | None = None,
    parent_job_id: str | None = None,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    images: list[str] | None = None,
    worktree: bool = False,
    sandbox: str = "workspace-write",
) -> dict[str, Any]:
    job_id = uuid.uuid4().hex[:12]
    now = time.time()
    job_title = _derive_job_title(title, task_preview, tool)
    norm_cwd_str = str(Path(cwd).expanduser().resolve())
    canonical_ws = _resolve_canonical_workspace(norm_cwd_str)
    norm_conv = conversation_id.strip() if isinstance(conversation_id, str) and conversation_id.strip() else None
    norm_parent_conv = (
        parent_conversation_id.strip()
        if isinstance(parent_conversation_id, str) and parent_conversation_id.strip()
        else None
    )
    norm_root_conv = (
        root_conversation_id.strip()
        if isinstance(root_conversation_id, str) and root_conversation_id.strip()
        else (norm_conv if norm_parent_conv is None else None)
    )
    job: dict[str, Any] = {
        "job_id": job_id,
        "title": job_title,
        "pinned": False,
        "archived": False,
        "status": "running",
        "tool": tool,
        "cwd": str(cwd),
        **({"workspace_root": canonical_ws} if canonical_ws != norm_cwd_str else {}),
        **({"images": list(images)} if images else {}),
        "model": model,
        "reasoning_effort": reasoning_effort,
        "provider_name": provider_name,
        "batch_id": batch_id,
        "role": role,
        "parent_job_id": parent_job_id,
        "conversation_id": norm_conv,
        "parent_conversation_id": norm_parent_conv,
        "root_conversation_id": norm_root_conv,
        "worktree": worktree,
        "sandbox": "read-only" if tool == "codex_review" else sandbox,
        "task_preview": _truncate(task_preview, MAX_PROMPT_CHARS, single_line=False) if task_preview else "",
        "directive_note": directive_note,
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "thread_id": None,
        "exit_code": None,
        "recent_events": [],
        "full_events": [],
        "changed_files": [],
        "diff_preview": "",
        "summary": "",
        "git_status": None,
        "usage": None,
        "errors": [],
        "log_file": str(JOBS_DIR / f"{job_id}.json"),
        "md_log_file": str(JOBS_DIR / f"{job_id}.md"),
    }
    _persist_job(job)
    _JOBS[job_id] = job
    return job


async def _run_git(cwd: Path, *git_args: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *git_args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    return proc.returncode or 0, stdout.decode("utf-8", errors="replace").rstrip("\r\n")


def _normalize_git_path(raw_path: str, git_root: Path, cwd_root: Path) -> str | None:
    raw = Path(raw_path)
    prefix = cwd_root.relative_to(git_root)
    if raw.is_absolute():
        candidate = raw
    elif prefix.parts and raw.parts[: len(prefix.parts)] == prefix.parts:
        candidate = git_root / raw
    else:
        candidate = cwd_root / raw
    try:
        candidate.resolve().relative_to(cwd_root)
        return Path(os.path.abspath(candidate)).relative_to(cwd_root).as_posix()
    except (OSError, ValueError):
        return None


async def git_status_short(cwd: Path) -> str | None:
    rc, git_root_raw = await _run_git(cwd, "rev-parse", "--show-toplevel")
    if rc != 0 or not git_root_raw:
        return None
    git_root = Path(git_root_raw).resolve()
    cwd_root = cwd.resolve()
    if not cwd_root.is_relative_to(git_root):
        return None
    scope = ("--", ".") if cwd_root != git_root else ()
    rc, out = await _run_git(cwd, "status", "--short", *scope)
    if rc != 0:
        return None
    lines: list[str] = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:
            source, target = path.split(" -> ", 1)
            normalized_source = _normalize_git_path(source, git_root, cwd_root)
            normalized_target = _normalize_git_path(target, git_root, cwd_root)
            if normalized_source is None or normalized_target is None:
                continue
            path = f"{normalized_source} -> {normalized_target}"
        else:
            normalized = _normalize_git_path(path, git_root, cwd_root)
            if normalized is None:
                continue
            path = normalized
        lines.append(f"{line[:3]}{path}")
    return "\n".join(lines).strip() or "(clean)"


def _parse_numstat(raw: str) -> dict[str, tuple[int, int]]:
    stats: dict[str, tuple[int, int]] = {}
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        add_s, del_s, path = parts[0].strip(), parts[1].strip(), parts[-1].strip()
        if not add_s.isdigit() or not del_s.isdigit():
            continue
        cur_a, cur_d = stats.get(path, (0, 0))
        stats[path] = (cur_a + int(add_s), cur_d + int(del_s))
    return stats


def _split_diff_by_file(diff_text: str) -> tuple[dict[str, str], dict[str, list[dict[str, Any]]]]:
    patches: dict[str, list[str]] = {}
    hunks: dict[str, list[dict[str, Any]]] = {}
    current_path: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"^diff --git a/.+? b/(.+)$", line)
            current_path = m.group(1) if m else None
            if current_path:
                patches.setdefault(current_path, []).append(line)
                hunks.setdefault(current_path, [])
            continue
        if current_path:
            patches[current_path].append(line)
            hm = _HUNK_RE.match(line)
            if hm:
                start = int(hm.group(1))
                count = int(hm.group(2)) if hm.group(2) is not None else 1
                ctx_hdr = hm.group(3).strip()
                hunks[current_path].append({"start_line": start, "count": count, "header": ctx_hdr})
    joined = {
        k: (
            "\n".join(v)[:MAX_FILE_PATCH_CHARS]
            + ("\n... (patch truncated)" if len("\n".join(v)) > MAX_FILE_PATCH_CHARS else "")
        )
        for k, v in patches.items()
    }
    return joined, hunks


def _untracked_file_preview(
    candidate: Path, cwd_root: Path | None = None
) -> tuple[int, str]:
    if candidate.is_symlink():
        return 0, "(symlink)"
    try:
        resolved = candidate.resolve()
        if cwd_root is not None and not resolved.is_relative_to(cwd_root.resolve()):
            return 0, "(outside workspace)"
        if not resolved.is_file():
            return 0, ""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(resolved, flags)
        with os.fdopen(fd, "rb") as f:
            raw = f.read(256 * 1024)
    except OSError:
        return 0, ""
    if b"\x00" in raw[:4096]:
        return 0, "(binary file)"
    lines = raw.decode("utf-8", errors="replace").splitlines()
    preview_lines = [f"+{ln}" for ln in lines[:120]]
    if len(lines) > 120:
        preview_lines.append(f"... ({len(lines) - 120} more lines)")
    patch = f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join(preview_lines)
    return len(lines), patch[:MAX_FILE_PATCH_CHARS]


def _workspace_file_path(raw_path: Any, cwd_root: Path) -> tuple[Path, str] | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    path = Path(raw_path.strip())
    candidate = path if path.is_absolute() else cwd_root / path
    try:
        resolved = candidate.resolve()
        resolved.relative_to(cwd_root)
        absolute = Path(os.path.abspath(candidate))
        rel = absolute.relative_to(cwd_root)
    except (OSError, ValueError):
        return None
    return absolute, rel.as_posix()


def _limited_patch(existing: str, addition: str) -> str:
    joined = f"{existing}\n\n{addition}" if existing and addition else existing or addition
    if len(joined) <= MAX_FILE_PATCH_CHARS:
        return joined
    marker = "\n... (patch truncated)"
    return joined[: MAX_FILE_PATCH_CHARS - len(marker)] + marker


def _change_entries(changes: Any):
    if isinstance(changes, dict):
        yield from changes.items()
    elif isinstance(changes, list):
        for change in changes:
            if isinstance(change, dict):
                yield change.get("path") or change.get("raw_path"), change


def _find_rollout_paths(thread_id: str, sessions_dir: Path) -> list[Path]:
    if not isinstance(thread_id, str) or not _THREAD_ID_RE.fullmatch(thread_id):
        return []
    try:
        sessions_root = sessions_dir.resolve()
        paths = sessions_root.rglob(f"*{thread_id}.jsonl")
        rollout_paths: list[tuple[float, Path]] = []
        for path in paths:
            if path.is_symlink() or not path.name.endswith(f"{thread_id}.jsonl"):
                continue
            try:
                stat = path.stat()
                if path.resolve().is_relative_to(sessions_root) and path.is_file():
                    rollout_paths.append((stat.st_mtime, path))
            except (OSError, RuntimeError):
                continue
    except (OSError, RuntimeError):
        return []
    rollout_paths.sort(key=lambda entry: entry[0], reverse=True)
    return [path for _, path in rollout_paths]


def _rollout_paths_signature(paths: list[Path]) -> tuple[tuple[str, int, int], ...]:
    sig: list[tuple[str, int, int]] = []
    for p in paths:
        try:
            st = p.stat()
            sig.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    return tuple(sig)


def _read_rollout_thread(
    thread_id: str, sessions_dir: Path, cwd: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    rollout_paths = _find_rollout_paths(thread_id, sessions_dir)
    if not rollout_paths:
        return [], [], []
    cwd_root = cwd.resolve()
    sig = _rollout_paths_signature(rollout_paths)
    cache_key = (thread_id, str(cwd_root))
    cached = _ROLLOUT_THREAD_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        _ROLLOUT_THREAD_CACHE.move_to_end(cache_key)
        return (
            [{**d, "hunks": list(d.get("hunks") or [])} for d in cached[1]],
            [dict(a) for a in cached[2]],
            list(cached[3]),
        )
    collected: dict[str, dict[str, Any]] = {}
    activities: list[dict[str, Any]] = []
    spawn_task_names: list[str] = []

    def record_for(raw_path: Any, move_path: Any, kind: str) -> dict[str, Any] | None:
        source = _workspace_file_path(raw_path, cwd_root)
        target = (
            _workspace_file_path(move_path, cwd_root)
            if isinstance(move_path, str) and move_path.strip()
            else source
        )
        if source is None or target is None:
            return None
        abs_path, rel_path = target
        result = collected.setdefault(
            rel_path,
            {
                "path": rel_path,
                "source_path": source[1],
                "abs_path": str(abs_path),
                "status": {"add": "A", "delete": "D", "update": "M"}[kind],
                "added": 0,
                "removed": 0,
                "hunks": [],
                "patch": "",
            },
        )
        result["status"] = {"add": "A", "delete": "D", "update": "M"}[kind]
        return result

    for rollout_path in rollout_paths:
        try:
            with rollout_path.open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("type") == "response_item":
                        response = obj.get("payload")
                        if (
                            isinstance(response, dict)
                            and response.get("type") == "function_call"
                            and response.get("name") == "spawn_agent"
                        ):
                            arguments = response.get("arguments")
                            if isinstance(arguments, str):
                                with contextlib.suppress(ValueError, TypeError):
                                    arguments = json.loads(arguments)
                            if isinstance(arguments, dict) and isinstance(arguments.get("task_name"), str):
                                spawn_task_names.append(arguments["task_name"])
                        continue
                    if obj.get("type") != "event_msg":
                        continue
                    payload = obj.get("payload")
                    if not isinstance(payload, dict) or payload.get("type") != "item_completed":
                        continue
                    item = payload.get("item")
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "SubAgentActivity":
                        activities.append(item)
                        continue
                    if item.get("type") != "FileChange":
                        continue
                    for raw_path, change in _change_entries(item.get("changes")):
                        if not isinstance(change, dict):
                            continue
                        kind = change.get("type")
                        if kind not in ("update", "add", "delete"):
                            continue
                        unified_diff = change.get("unified_diff")
                        if kind == "update" and not isinstance(unified_diff, str):
                            continue
                        target = record_for(raw_path, change.get("move_path"), kind)
                        if target is None:
                            continue

                        if kind == "update":
                            diff_lines = unified_diff.splitlines()
                            target["added"] += sum(
                                line.startswith("+") and not line.startswith("+++")
                                for line in diff_lines
                            )
                            target["removed"] += sum(
                                line.startswith("-") and not line.startswith("---")
                                for line in diff_lines
                            )
                            for diff_line in diff_lines:
                                match = _HUNK_RE.match(diff_line)
                                if match:
                                    target["hunks"].append(
                                        {
                                            "start_line": int(match.group(1)),
                                            "count": int(match.group(2)) if match.group(2) is not None else 1,
                                            "header": match.group(3).strip(),
                                        }
                                    )
                            target["patch"] = _limited_patch(target["patch"], unified_diff.strip())
                            continue

                        content = change.get("content")
                        if not isinstance(content, str):
                            content = ""
                        lines = content.splitlines()
                        binary = "\x00" in content[:4096]
                        if kind == "add":
                            target["added"] += len(lines)
                            target["hunks"].append(
                                {"start_line": 1, "count": len(lines), "header": "new file"}
                            )
                            synthetic = f"@@ -0,0 +1,{len(lines)} @@"
                            if binary:
                                synthetic += "\n(binary file)"
                            else:
                                synthetic += "\n" + "\n".join(f"+{line}" for line in lines[:120])
                        else:
                            target["removed"] += len(lines)
                            target["hunks"].append(
                                {"start_line": 1, "count": 0, "header": "deleted file"}
                            )
                            synthetic = f"@@ -1,{len(lines)} +0,0 @@"
                            if binary:
                                synthetic += "\n(binary file)"
                            else:
                                synthetic += "\n" + "\n".join(f"-{line}" for line in lines[:120])
                        target["patch"] = _limited_patch(target["patch"], synthetic)
        except OSError:
            continue
    seen_task_threads: set[str] = set()
    started_idx = 0
    for activity in activities:
        cid = activity.get("agent_thread_id")
        if activity.get("kind") == "interacted" or (isinstance(cid, str) and cid in seen_task_threads):
            continue
        if isinstance(cid, str) and cid:
            seen_task_threads.add(cid)
        if not activity.get("task_name") and started_idx < len(spawn_task_names):
            activity["task_name"] = spawn_task_names[started_idx]
        started_idx += 1
    file_diffs = list(collected.values())
    _lru_set(
        _ROLLOUT_THREAD_CACHE,
        cache_key,
        (
            sig,
            [{**d, "hunks": list(d.get("hunks") or [])} for d in file_diffs],
            [dict(a) for a in activities],
            list(spawn_task_names),
        ),
        MAX_ROLLOUT_CACHE_ENTRIES,
    )
    return file_diffs, activities, spawn_task_names


def _collect_rollout_file_diffs(
    thread_id: str, sessions_dir: Path, cwd: Path
) -> list[dict[str, Any]]:
    if not isinstance(thread_id, str) or not _THREAD_ID_RE.fullmatch(thread_id):
        return []
    collected: dict[str, dict[str, Any]] = {}
    visited = {thread_id}
    pending = [thread_id]
    child_count = 0
    while pending:
        current = pending.pop(0)
        file_diffs, activities, _ = _read_rollout_thread(current, sessions_dir, cwd)
        for file_diff in file_diffs:
            if file_diff["path"] not in collected:
                collected[file_diff["path"]] = {
                    **file_diff,
                    "hunks": list(file_diff["hunks"]),
                    "patch": file_diff["patch"],
                }
                continue
            target = collected[file_diff["path"]]
            target["added"] += file_diff["added"]
            target["removed"] += file_diff["removed"]
            target["hunks"].extend(file_diff["hunks"])
            target["patch"] = _limited_patch(target["patch"], file_diff["patch"])
            target["status"] = file_diff["status"]
        for activity in activities:
            child_id = activity.get("agent_thread_id")
            if (
                isinstance(child_id, str)
                and _THREAD_ID_RE.fullmatch(child_id)
                and child_id not in visited
                and child_count < 20
                and _find_rollout_paths(child_id, sessions_dir)
            ):
                visited.add(child_id)
                child_count += 1
                pending.append(child_id)
    return list(collected.values())


def _normalize_rollout_item(raw_item: Any) -> dict[str, Any] | None:
    if not isinstance(raw_item, dict):
        return None
    itype = raw_item.get("type")
    if itype == "UserMessage":
        return None
    if itype == "AgentMessage":
        chunks = [
            c.get("text", "")
            for c in (raw_item.get("content") or [])
            if isinstance(c, dict) and isinstance(c.get("text"), str)
        ]
        return {"type": "agent_message", "text": "\n".join(chunks).strip()}
    if itype == "Reasoning":
        parts = [s.strip() for s in (raw_item.get("summary_text") or []) if isinstance(s, str) and s.strip()]
        text = "\n\n".join(parts) or str(raw_item.get("text") or "").strip()
        return {"type": "reasoning", "text": text}
    if itype == "CommandExecution":
        cmd = raw_item.get("command")
        cmd_str = " ".join(str(x) for x in cmd) if isinstance(cmd, list) else str(cmd or "")
        return {
            "type": "command_execution",
            "command": cmd_str,
            "aggregated_output": raw_item.get("aggregated_output") or raw_item.get("output") or "",
            "exit_code": raw_item.get("exit_code"),
        }
    if itype == "FileChange":
        changes = [
            {"path": p, "kind": ch.get("type", "edit") if isinstance(ch, dict) else "edit"}
            for p, ch in _change_entries(raw_item.get("changes"))
            if p
        ]
        return {"type": "file_change", "changes": changes}
    return raw_item


def _rollout_steps(thread_id: str, sessions_dir: Path) -> tuple[list[dict[str, Any]], str, str | None]:
    rollout_paths = _find_rollout_paths(thread_id, sessions_dir)
    if not rollout_paths:
        return [], "", None
    sig = _rollout_paths_signature(rollout_paths)
    cache_key = (thread_id, str(sessions_dir.resolve()))
    cached = _ROLLOUT_STEPS_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        _ROLLOUT_STEPS_CACHE.move_to_end(cache_key)
        return ([dict(s) for s in cached[1]], cached[2], cached[3])
    steps: list[dict[str, Any]] = []
    summary = ""
    status: str | None = None
    for rollout_path in rollout_paths:
        try:
            with rollout_path.open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    event = obj
                    if obj.get("type") == "event_msg":
                        payload = obj.get("payload")
                        if not isinstance(payload, dict):
                            continue
                        payload_type = payload.get("type")
                        if payload_type in ("task_complete", "turn_completed", "turn.completed"):
                            status = "completed"
                        elif payload_type in ("turn_aborted", "error"):
                            status = "failed"
                        if payload_type == "item_completed":
                            payload_type = "item.completed"
                        elif payload_type == "item_started":
                            payload_type = "item.started"
                        raw_item = payload.get("item")
                        norm_item = _normalize_rollout_item(raw_item) if raw_item is not None else None
                        if raw_item is not None and norm_item is None:
                            continue
                        event = {
                            "type": payload_type,
                            "item": norm_item,
                            "usage": payload.get("usage"),
                            "message": payload.get("message"),
                        }
                    extracted = _extract_event_details(event)
                    if extracted is None:
                        continue
                    kind, detail, full_detail = extracted
                    cmd_meta = _extract_command_meta(event)
                    ts = obj.get("timestamp") or obj.get("ts") or ""
                    step_entry: dict[str, Any] = {
                        "ts": ts,
                        "kind": kind,
                        "detail": _truncate_markdown(full_detail, 600)
                        if kind in ("reasoning", "agent_message")
                        else _truncate(detail, 240),
                    }
                    if cmd_meta is not None:
                        step_entry["meta"] = cmd_meta
                    steps.append(step_entry)
                    if kind == "agent_message":
                        summary = full_detail
        except OSError:
            continue
    _lru_set(
        _ROLLOUT_STEPS_CACHE,
        cache_key,
        (sig, [dict(s) for s in steps], summary, status),
        MAX_ROLLOUT_CACHE_ENTRIES,
    )
    return steps, summary, status


def _attach_rollout_subagents(job: dict[str, Any], sessions_dir: Path | None = None) -> None:
    root_thread = job.get("thread_id")
    if not isinstance(root_thread, str) or not _THREAD_ID_RE.fullmatch(root_thread):
        job["subagents"] = []
        return
    sessions = sessions_dir or CODEX_SESSIONS_DIR
    visited = {root_thread}
    pending = [root_thread]
    subagents: list[dict[str, Any]] = []
    child_count = 0
    while pending and child_count < 20:
        parent_thread = pending.pop(0)
        _, activities, _ = _read_rollout_thread(parent_thread, sessions, Path(job.get("cwd") or "."))
        for activity in activities:
            child_id = activity.get("agent_thread_id")
            if (
                not isinstance(child_id, str)
                or not _THREAD_ID_RE.fullmatch(child_id)
                or child_id in visited
                or child_count >= 20
                or not _find_rollout_paths(child_id, sessions)
            ):
                continue
            visited.add(child_id)
            child_count += 1
            steps, rollout_summary, rollout_status = _rollout_steps(child_id, sessions)
            activity_summary = activity.get("summary") or activity.get("result")
            summary = activity_summary if isinstance(activity_summary, str) else rollout_summary
            resolved_status = (
                activity.get("status")
                or activity.get("state")
                or rollout_status
                or ("running" if job.get("status") == "running" else "completed")
            )
            subagents.append(
                {
                    "thread_id": child_id,
                    "task_name": activity.get("task_name"),
                    "kind": activity.get("kind") or "subagent",
                    "status": resolved_status,
                    "model": activity.get("model"),
                    "reasoning_effort": activity.get("reasoning_effort") or activity.get("effort"),
                    "step_count": len(steps),
                    "summary": _truncate_markdown(summary, 1600) if summary else "",
                    "recent_steps": steps[-15:],
                }
            )
            pending.append(child_id)
    job["subagents"] = subagents


def _enrich_changed_files_from_rollout(
    job: dict[str, Any], sessions_dir: Path | None = None
) -> None:
    thread_id = job.get("thread_id")
    if not thread_id:
        return
    cwd = Path(job.get("cwd") or ".").resolve()
    rollout_files = _collect_rollout_file_diffs(thread_id, sessions_dir or CODEX_SESSIONS_DIR, cwd)
    changed_files = job.setdefault("changed_files", [])
    if not isinstance(changed_files, list):
        changed_files = []
        job["changed_files"] = changed_files

    existing_by_path: dict[str, dict[str, Any]] = {}
    for changed in changed_files:
        if not isinstance(changed, dict):
            continue
        normalized = _workspace_file_path(changed.get("path"), cwd)
        if normalized is not None:
            existing_by_path[normalized[1]] = changed

    for file_diff in rollout_files:
        changed = existing_by_path.get(file_diff["path"]) or existing_by_path.get(file_diff["source_path"])
        if changed is None:
            changed = {"status": file_diff["status"], "path": file_diff["path"]}
            changed_files.append(changed)
        if (
            isinstance(changed.get("patch"), str)
            and changed["patch"]
            and isinstance(changed.get("added"), int)
            and isinstance(changed.get("removed"), int)
        ):
            continue
        changed["path"] = file_diff["path"]
        changed["abs_path"] = file_diff["abs_path"]
        changed.setdefault("status", file_diff["status"])
        changed["added"] = file_diff["added"]
        changed["removed"] = file_diff["removed"]
        changed["hunks"] = file_diff["hunks"]
        if not changed.get("patch"):
            changed["patch"] = file_diff["patch"]


async def _collect_git_details(cwd: Path) -> tuple[str | None, list[dict[str, Any]], str]:
    rc, git_root_raw = await _run_git(cwd, "rev-parse", "--show-toplevel")
    if rc != 0 or not git_root_raw:
        return None, [], ""
    git_root = Path(git_root_raw).resolve()
    cwd_root = cwd.resolve()
    if not cwd_root.is_relative_to(git_root):
        return None, [], ""
    scope = ("--", ".") if cwd_root != git_root else ()

    rc, status_out = await _run_git(cwd, "status", "--short", *scope)
    if rc != 0:
        return None, [], ""

    _, numstat_work = await _run_git(cwd, "diff", "--numstat", *scope)
    _, numstat_staged = await _run_git(cwd, "diff", "--cached", "--numstat", *scope)
    stats: dict[str, tuple[int, int]] = {}
    for raw_path, (a, d) in _parse_numstat(numstat_work).items():
        k = _normalize_git_path(raw_path, git_root, cwd_root)
        if k is None:
            continue
        stats[k] = (stats.get(k, (0, 0))[0] + a, stats.get(k, (0, 0))[1] + d)
    for raw_path, (a, d) in _parse_numstat(numstat_staged).items():
        k = _normalize_git_path(raw_path, git_root, cwd_root)
        if k is None:
            continue
        ca, cd = stats.get(k, (0, 0))
        stats[k] = (ca + a, cd + d)

    _, diff_stat = await _run_git(cwd, "diff", "--stat", *scope)
    _, diff_work = await _run_git(cwd, "diff", "--no-color", *scope)
    _, diff_staged = await _run_git(cwd, "diff", "--cached", "--no-color", *scope)
    combined_raw_diff = "\n".join(p for p in (diff_work, diff_staged) if p)
    raw_file_patches, raw_file_hunks = _split_diff_by_file(combined_raw_diff)
    file_patches = {
        rel: patch for raw, patch in raw_file_patches.items()
        if (rel := _normalize_git_path(raw, git_root, cwd_root)) is not None
    }
    file_hunks = {
        rel: hunks for raw, hunks in raw_file_hunks.items()
        if (rel := _normalize_git_path(raw, git_root, cwd_root)) is not None
    }

    changed: list[dict[str, Any]] = []
    for line in status_out.splitlines():
        if len(line) < 4:
            continue
        code = line[:2].strip() or "?"
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        normalized = _normalize_git_path(rel, git_root, cwd_root)
        if normalized is None:
            continue
        candidate = cwd_root / normalized
        resolved = candidate.resolve()
        in_workspace = resolved.is_relative_to(cwd_root)
        added, removed = stats.get(normalized, (0, 0))
        hunk_list = file_hunks.get(normalized, [])
        patch = file_patches.get(normalized, "")
        if code == "??":
            if candidate.is_symlink() or not in_workspace:
                patch = "(symlink)" if in_workspace else "(symlink outside workspace)"
            elif resolved.is_file():
                added, patch = _untracked_file_preview(candidate, cwd_root=cwd_root)
                if added:
                    hunk_list = [{"start_line": 1, "count": added, "header": "new file"}]
        changed.append(
            {
                "status": code,
                "path": normalized,
                "abs_path": str(resolved if in_workspace else candidate),
                "added": added,
                "removed": removed,
                "hunks": hunk_list,
                "patch": patch,
            }
        )

    combined_diff = "\n\n".join(part for part in (diff_stat, combined_raw_diff) if part)
    if len(combined_diff) > MAX_DIFF_CHARS:
        combined_diff = f"{combined_diff[:MAX_DIFF_CHARS]}\n... (diff truncated)"
    return (status_out or "(clean)"), changed, combined_diff


def _merge_file_change(job: dict[str, Any], cwd: Path, changes: list[Any]) -> None:
    existing = {cf["path"]: cf for cf in job.get("changed_files") or [] if isinstance(cf, dict)}
    for ch in changes:
        if isinstance(ch, dict):
            raw_path = str(ch.get("path") or "").strip()
            kind = str(ch.get("kind") or "M")
            status = {"add": "A", "update": "M", "delete": "D"}.get(kind.lower(), kind[:2].upper())
        else:
            raw_path = str(ch).strip()
            status = "M"
        if not raw_path:
            continue
        p = Path(raw_path)
        abs_p = p if p.is_absolute() else (cwd / p).resolve()
        try:
            rel = str(abs_p.relative_to(cwd.resolve()))
        except ValueError:
            rel = raw_path
        existing[rel] = {"status": status, "path": rel, "abs_path": str(abs_p)}
    job["changed_files"] = list(existing.values())


async def _emit_progress(ctx: Any, step: int, message: str) -> None:
    if ctx is None:
        return
    with contextlib.suppress(Exception):
        await ctx.report_progress(float(step), None, message=message)


async def _read_stderr(stream: asyncio.StreamReader | None) -> str:
    if stream is None:
        return ""
    tail = bytearray()
    while True:
        try:
            read = stream.read(8192)
        except TypeError:  # Line-oriented readers without a sized read().
            read = stream.readline()
        chunk = await read
        if not chunk:
            break
        tail.extend(chunk)
        del tail[:-MAX_STDERR_BYTES]
    return tail.decode("utf-8", errors="replace").strip()


async def _terminate_process(proc: asyncio.subprocess.Process, deadline: float | None = None) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    # Only grant a grace period within the remaining execution budget.
    grace = 1.0 if deadline is None else max(0.0, min(1.0, deadline - time.monotonic()))
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


async def _stream_codex_process(
    proc: asyncio.subprocess.Process,
    job: dict[str, Any],
    cwd: Path,
    ctx: Any,
    deadline: float | None,
    stdin_text: str | None,
) -> tuple[list[str], str, bool]:
    raw_lines: deque[str] = deque(maxlen=MAX_RAW_TAIL_LINES)
    last_message = ""
    step_count = 0
    timed_out = False

    async def _consume_stdout() -> None:
        nonlocal step_count, last_message
        if proc.stdout is None:
            return
        while True:
            line_b = await proc.stdout.readline()
            if not line_b:
                break
            line = line_b.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            raw_lines.append(line)
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = event.get("type")
            if etype == "thread.started" and event.get("thread_id"):
                job["thread_id"] = event["thread_id"]
            elif etype == "turn.completed":
                job["usage"] = event.get("usage")
            elif etype == "item.completed":
                item = event.get("item") or {}
                itype = item.get("type")
                if itype == "agent_message":
                    txt = (item.get("text") or "").strip()
                    if txt:
                        last_message = txt
                elif itype == "file_change":
                    _merge_file_change(job, cwd, item.get("changes") or item.get("files") or [])
                elif itype == "error":
                    err_msg = (item.get("message") or "").strip()
                    if err_msg and not is_deprecation_noise(err_msg):
                        _append_job_error(job, err_msg)
            elif etype == "error":
                err_msg = (event.get("message") or "").strip()
                if err_msg and not is_deprecation_noise(err_msg):
                    _append_job_error(job, err_msg)

            extracted = _extract_event_details(event)
            if extracted is not None:
                kind, short_detail, full_detail = extracted
                step_count += 1
                ts = round(time.time(), 2)
                job["updated_at"] = ts
                job["recent_events"].append(
                    {"step": step_count, "ts": ts, "kind": kind, "detail": short_detail}
                )
                if len(job["recent_events"]) > MAX_RECENT_EVENTS:
                    job["recent_events"] = job["recent_events"][-MAX_RECENT_EVENTS:]
                job["full_events"].append(
                    {
                        "step": step_count,
                        "ts": ts,
                        "kind": kind,
                        "detail": full_detail,
                        **({"meta": cmd_meta} if (cmd_meta := _extract_command_meta(event)) is not None else {}),
                    }
                )
                if len(job["full_events"]) > MAX_FULL_EVENTS:
                    job["full_events"] = job["full_events"][-MAX_FULL_EVENTS:]
                force_flush = kind in {"thread.started", "turn.started", "turn.completed", "error", "file.completed"}
                _persist_job(job, force=force_flush)
                await _emit_progress(ctx, step_count, f"[{kind}] {short_detail}")

    stderr_str = ""
    stderr_task = asyncio.create_task(_read_stderr(proc.stderr))
    try:
        remaining = None if deadline is None else deadline - time.monotonic()
        async with asyncio.timeout(remaining):
            if stdin_text is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_text.encode("utf-8"))
                    await proc.stdin.drain()
                finally:
                    proc.stdin.close()
            await _consume_stdout()
            await proc.wait()
            stderr_str = await stderr_task
    except TimeoutError:
        timed_out = True
        await _terminate_process(proc, deadline)
    finally:
        stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)

    job["summary"] = last_message
    return list(raw_lines), stderr_str, timed_out


def _finish_job(job: dict[str, Any], status: str) -> None:
    if job["status"] != "cancelled":
        job["status"] = status
    job["finished_at"] = time.time()
    _persist_job(job)
    try:
        apply_session_retention()
    except Exception as exc:
        _append_job_error(job, f"Session retention warning: {exc}")
        _persist_job(job)


async def execute_codex_job(
    *,
    tool: str,
    args: list[str],
    cwd: Path,
    stdin_text: str | None,
    timeout_sec: int,
    include_git_status: bool,
    model: str | None,
    reasoning_effort: str | None,
    provider_name: str | None,
    task_preview: str = "",
    title: str | None = None,
    directive_note: str = "",
    batch_id: str | None = None,
    role: str | None = None,
    parent_job_id: str | None = None,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    images: list[str] | None = None,
    worktree: bool = False,
    sandbox: str = "workspace-write",
    env: dict[str, str] | None = None,
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ctx: Any = None,
    job: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute Codex CLI, stream events/progress, and finalize the job record."""
    if job is None:
        job = _new_job_record(
            tool,
            cwd,
            model,
            reasoning_effort,
            provider_name,
            task_preview=task_preview,
            title=title,
            directive_note=directive_note,
            batch_id=batch_id,
            role=role,
            parent_job_id=parent_job_id,
            conversation_id=conversation_id,
            parent_conversation_id=parent_conversation_id,
            root_conversation_id=root_conversation_id,
            images=images,
            worktree=worktree,
            sandbox=sandbox,
        )
    else:
        for key, value in (
            ("batch_id", batch_id),
            ("role", role),
            ("parent_job_id", parent_job_id),
            ("conversation_id", conversation_id),
            ("parent_conversation_id", parent_conversation_id),
            ("root_conversation_id", root_conversation_id),
        ):
            job.setdefault(key, value)
            if job.get(key) is None and value is not None:
                job[key] = value
        job.setdefault("worktree", worktree)
        if job.get("tool") == "codex_review":
            job["sandbox"] = "read-only"
        else:
            job.setdefault("sandbox", sandbox)

    if not Path(CODEX_BIN).is_file():
        _append_job_error(job, f"Codex binary not found at {CODEX_BIN}")
        _finish_job(job, "failed")
        _evict_finished_jobs_from_memory()
        if tmp_dir is not None:
            tmp_dir.cleanup()
        return {
            "ok": False,
            "job_id": job["job_id"],
            "log_file": job["log_file"],
            "md_log_file": job["md_log_file"],
            "error": job["errors"][-1],
        }

    proc: asyncio.subprocess.Process | None = None
    try:
        deadline = time.monotonic() + timeout_sec if timeout_sec > 0 else None
        proc = await asyncio.create_subprocess_exec(
            CODEX_BIN,
            *args,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LINE_LIMIT,
        )
        _PROCS[job["job_id"]] = proc

        raw_lines, stderr_str, timed_out = await _stream_codex_process(proc, job, cwd, ctx, deadline, stdin_text)
        terminal_status = "timed_out" if timed_out else ("completed" if proc.returncode == 0 else "failed")
        stderr_tail = stderr_str[-1500:] if terminal_status == "failed" else ""
        warnings = [f"Codex execution timed out after {timeout_sec}s"] if timed_out else []

        if include_git_status:
            try:
                git_stat, git_files, git_diff = await _collect_git_details(cwd)
                if git_stat is not None:
                    job["git_status"] = git_stat
                if git_files:
                    job["changed_files"] = git_files
                if git_diff:
                    job["diff_preview"] = git_diff
            except Exception as exc:
                warnings.append(f"Git diagnostics warning: {exc}")

        try:
            sessions_dir = (
                Path(env["CODEX_HOME"]).expanduser() / "sessions"
                if env and env.get("CODEX_HOME")
                else CODEX_SESSIONS_DIR
            )
            _enrich_changed_files_from_rollout(job, sessions_dir=sessions_dir)
        except Exception as exc:
            warnings.append(f"Rollout enrichment warning: {exc}")

        job["exit_code"] = proc.returncode
        if stderr_tail:
            job["stderr_tail"] = stderr_tail
        for warning in warnings:
            _append_job_error(job, warning)
        if not job["summary"] and terminal_status == "completed" and raw_lines:
            job["raw_tail"] = "\n".join(raw_lines)[-1500:]

        _finish_job(job, terminal_status)

        response: dict[str, Any] = {
            "ok": job["status"] == "completed",
            "status": job["status"],
            "job_id": job["job_id"],
            "title": job.get("title"),
            "log_file": job["log_file"],
            "md_log_file": job["md_log_file"],
            "exit_code": job["exit_code"],
            "elapsed_sec": round(job["finished_at"] - job["started_at"], 2),
            "thread_id": job["thread_id"],
            "summary": job["summary"],
            "usage": job["usage"],
        }
        if job["git_status"] is not None:
            response["git_status"] = job["git_status"]
        if job["changed_files"]:
            response["changed_files"] = job["changed_files"]
        if job["errors"]:
            response["errors"] = job["errors"]
        if job.get("stderr_tail"):
            response["stderr_tail"] = job["stderr_tail"]
        if job.get("raw_tail"):
            response["raw_tail"] = job["raw_tail"]
        return response
    except BaseException as exc:
        if proc is not None:
            await _terminate_process(proc)
        _finish_job(job, "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed")
        raise
    finally:
        _PROCS.pop(job["job_id"], None)
        _evict_finished_jobs_from_memory()
        if tmp_dir is not None:
            tmp_dir.cleanup()


def start_codex_background_job(
    *,
    tool: str,
    args: list[str],
    cwd: Path,
    stdin_text: str | None,
    timeout_sec: int,
    include_git_status: bool,
    model: str | None,
    reasoning_effort: str | None,
    provider_name: str | None,
    task_preview: str = "",
    title: str | None = None,
    directive_note: str = "",
    batch_id: str | None = None,
    role: str | None = None,
    parent_job_id: str | None = None,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    images: list[str] | None = None,
    worktree: bool = False,
    sandbox: str = "workspace-write",
    env: dict[str, str] | None = None,
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None,
) -> dict[str, Any]:
    """Launch a Codex execution job in the background and return its handle immediately."""
    max_concurrent = _max_concurrent_jobs()
    running_now = sum(1 for task in _TASKS.values() if not task.done())
    if max_concurrent > 0 and running_now >= max_concurrent:
        if tmp_dir is not None:
            tmp_dir.cleanup()
        return {
            "ok": False,
            "error": f"Too many concurrent background Codex jobs ({running_now}/{max_concurrent}); wait or cancel a running job first.",
        }
    job = _new_job_record(
        tool,
        cwd,
        model,
        reasoning_effort,
        provider_name,
        task_preview=task_preview,
        title=title,
        directive_note=directive_note,
        batch_id=batch_id,
        role=role,
        parent_job_id=parent_job_id,
        conversation_id=conversation_id,
        parent_conversation_id=parent_conversation_id,
        root_conversation_id=root_conversation_id,
        images=images,
        worktree=worktree,
        sandbox=sandbox,
    )
    job_id = job["job_id"]

    async def _runner() -> None:
        try:
            await execute_codex_job(
                tool=tool,
                args=args,
                cwd=cwd,
                stdin_text=stdin_text,
                timeout_sec=timeout_sec,
                include_git_status=include_git_status,
                model=model,
                reasoning_effort=reasoning_effort,
                provider_name=provider_name,
                task_preview=task_preview,
                title=title,
                directive_note=directive_note,
                batch_id=batch_id,
                role=role,
                parent_job_id=parent_job_id,
                conversation_id=conversation_id,
                parent_conversation_id=parent_conversation_id,
                root_conversation_id=root_conversation_id,
                worktree=worktree,
                sandbox=sandbox,
                env=env,
                tmp_dir=tmp_dir,
                ctx=None,
                job=job,
            )
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            job["status"] = "failed"
            job["finished_at"] = time.time()
            _append_job_error(job, str(exc))
            _persist_job(job)

    def _on_task_done(_task: asyncio.Task[Any], jid: str = job_id) -> None:
        _TASKS.pop(jid, None)
        if _task.cancelled() and tmp_dir is not None:  # Cancelled before _runner started.
            tmp_dir.cleanup()
        _evict_finished_jobs_from_memory()

    task = asyncio.create_task(_runner(), name=f"codex-job-{job_id}")
    _TASKS[job_id] = task
    task.add_done_callback(_on_task_done)
    return {
        "ok": True,
        "job_id": job_id,
        "title": job["title"],
        "status": "running",
        "log_file": job["log_file"],
        "md_log_file": job["md_log_file"],
    }


def _load_job_record(job_id: str) -> dict[str, Any] | None:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        return None
    if job_id in _JOBS:
        rec = dict(_JOBS[job_id])
        rec["elapsed_sec"] = round((rec.get("finished_at") or time.time()) - rec["started_at"], 2)
    else:
        disk_path = (JOBS_DIR / f"{job_id}.json").resolve()
        if disk_path.parent != JOBS_DIR.resolve() or not disk_path.is_file():
            return None
        rec = json.loads(disk_path.read_text(encoding="utf-8"))
    if rec.get("tool") == "codex_review":
        rec["sandbox"] = "read-only"
    return rec


def get_job_status(job_id: str, tail_events: int = 10) -> dict[str, Any]:
    """Return a compact job snapshot for LLM consumption (excludes heavy full_events/diff)."""
    rec = _load_job_record(job_id)
    if rec is None:
        return {"ok": False, "error": f"Unknown job_id: {job_id}"}
    events = rec.get("recent_events") or []
    rec["recent_events"] = events[-max(1, tail_events) :] if tail_events > 0 else []
    rec.pop("full_events", None)
    rec.pop("diff_preview", None)
    rec.pop("subagents", None)
    if isinstance(rec.get("changed_files"), list):
        rec["changed_files"] = [
            {k: v for k, v in cf.items() if k != "patch"} if isinstance(cf, dict) else cf
            for cf in rec["changed_files"]
        ]
    rec["ok"] = rec["status"] in ("running", "completed")
    return rec


async def wait_for_job(job_id: str, timeout_sec: int = 120) -> dict[str, Any]:
    """Await completion of an active background job up to `timeout_sec` (<= 150s)."""
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        return {"ok": False, "error": f"Unknown job_id: {job_id}"}
    task = _TASKS.get(job_id)
    if task is not None and not task.done():
        bounded = min(max(1, int(timeout_sec)), 150)
        await asyncio.wait([task], timeout=bounded)
    return get_job_status(job_id, tail_events=12)


async def wait_for_jobs(
    job_ids: list[str], wait_mode: Literal["any", "all"] = "any", timeout_sec: int = 120
) -> dict[str, Any]:
    valid_ids = list(
        dict.fromkeys(
            job_id
            for job_id in job_ids
            if isinstance(job_id, str) and _JOB_ID_RE.fullmatch(job_id)
        )
    )
    if not valid_ids:
        return {"ok": False, "error": "No valid job_ids provided"}
    if wait_mode not in ("any", "all"):
        return {"ok": False, "error": f"Invalid wait_mode: {wait_mode}"}

    tasks = {jid: _TASKS[jid] for jid in valid_ids if jid in _TASKS and not _TASKS[jid].done()}
    ready = wait_mode == "any" and any(
        jid not in tasks and get_job_status(jid, tail_events=0).get("status") not in (None, "running")
        for jid in valid_ids
    )
    if tasks and not ready:
        bounded_timeout = min(max(1, int(timeout_sec)), 150)
        await asyncio.wait(
            tasks.values(),
            timeout=bounded_timeout,
            return_when=asyncio.FIRST_COMPLETED if wait_mode == "any" else asyncio.ALL_COMPLETED,
        )

    jobs = [get_job_status(job_id, tail_events=8) for job_id in valid_ids]
    completed, running = [], []
    for jid, job in zip(valid_ids, jobs):
        if job.get("status") == "running" or (jid in tasks and not tasks[jid].done()):
            running.append(jid)
        elif job.get("status") is not None:
            completed.append(jid)
    return {
        "ok": True,
        "wait_mode": wait_mode,
        "completed_job_ids": completed,
        "running_job_ids": running,
        "jobs": jobs,
    }


async def cancel_job(job_id: str) -> dict[str, Any]:
    rec = _JOBS.get(job_id)
    proc = _PROCS.get(job_id)
    task = _TASKS.get(job_id)

    if rec is None:
        disk_rec = _load_job_record(job_id)
        if disk_rec is None:
            return {"ok": False, "error": f"Unknown job_id: {job_id}"}
        if disk_rec.get("status") == "running":
            return {
                "ok": False,
                "status": disk_rec["status"],
                "error": "Job is orphaned (previous MCP server exited); delete or resume by thread_id instead",
            }
        return {"ok": False, "status": disk_rec.get("status"), "error": "Job is not running in this process"}

    if rec["status"] != "running":
        return {"ok": True, "job_id": job_id, "status": rec["status"], "message": "Job already finished"}

    rec["status"] = "cancelled"
    if task is not None and not task.done():
        task.cancel()
        await asyncio.wait([task])
    elif proc is not None:
        await _terminate_process(proc)

    if rec.get("finished_at") is None:
        rec["finished_at"] = time.time()
        _persist_job(rec)
    return {**get_job_status(job_id, tail_events=5), "ok": True}


def _read_cached_summary(path: Path) -> dict[str, Any] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    cached = _SUMMARY_CACHE.get(path.stem)
    if cached and cached[:2] == (stat.st_mtime_ns, stat.st_size):
        _SUMMARY_CACHE.move_to_end(path.stem)
        summary = dict(cached[2])
        summary["orphaned"] = summary.get("status") == "running" and not _is_live_running_record(summary)
        return summary
    try:
        item = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(item, dict) or not item.get("job_id"):
        return None
    summary = _build_job_summary(item)
    _lru_set(
        _SUMMARY_CACHE,
        str(item["job_id"]),
        (stat.st_mtime_ns, stat.st_size, summary),
        MAX_SUMMARY_CACHE_ENTRIES,
    )
    return dict(summary)


def lookup_thread_conversation(thread_id: str) -> dict[str, str | None]:
    """Inherit the newest conversation linkage and preserve a review thread's sandbox."""
    if not isinstance(thread_id, str) or not thread_id.strip():
        return {"conversation_id": None, "parent_conversation_id": None, "root_conversation_id": None}
    matches = [s for s in _all_job_summaries() if s.get("thread_id") == thread_id]
    if not matches:
        return {"conversation_id": None, "parent_conversation_id": None, "root_conversation_id": None}
    matches.sort(key=_started_at_value, reverse=True)
    newest = matches[0]
    return {
        "conversation_id": newest.get("conversation_id"),
        "parent_conversation_id": newest.get("parent_conversation_id"),
        "root_conversation_id": newest.get("root_conversation_id"),
        **({"sandbox": "read-only"} if any(s.get("tool") == "codex_review" for s in matches) else {}),
    }


def _all_job_summaries() -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    disk_ids: set[str] = set()
    if JOBS_DIR.is_dir():
        for path in JOBS_DIR.glob("*.json"):
            disk_ids.add(path.stem)
            summary = _read_cached_summary(path)
            if summary is not None:
                by_id[str(summary["job_id"])] = summary
    for cached_id in list(_SUMMARY_CACHE):
        if cached_id not in disk_ids:
            _SUMMARY_CACHE.pop(cached_id, None)
    for job_id, item in _JOBS.items():
        by_id[job_id] = _build_job_summary(item)
    return list(by_id.values())


def _started_at_value(item: dict[str, Any]) -> float:
    try:
        return float(item.get("started_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def _normalize_cwd_filter(cwd_filter: str | None) -> Path | None:
    return Path(_resolve_canonical_workspace(cwd_filter.strip())) if cwd_filter and cwd_filter.strip() else None


def _matches_cwd(
    item: dict[str, Any],
    cwd_filter: Path | None,
    repo_aliases: dict[str, str] | None = None,
) -> bool:
    if cwd_filter is None:
        return True
    candidates: list[Path] = []
    raw_cwd = item.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd:
        candidates.append(Path(raw_cwd).expanduser().resolve())
    effective = _effective_workspace(item, repo_aliases)
    if effective:
        candidates.append(Path(effective))
    for candidate in candidates:
        try:
            if candidate.is_relative_to(cwd_filter):
                return True
        except AttributeError:
            if str(candidate) == str(cwd_filter) or str(candidate).startswith(
                str(cwd_filter).rstrip(os.sep) + os.sep
            ):
                return True
    return False


def _matches_conversation(
    item: dict[str, Any],
    *,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
) -> bool:
    cid = conversation_id.strip() if isinstance(conversation_id, str) and conversation_id.strip() else None
    rcid = (
        root_conversation_id.strip()
        if isinstance(root_conversation_id, str) and root_conversation_id.strip()
        else None
    )
    if cid is None and rcid is None:
        return True
    item_cid = item.get("conversation_id")
    item_pcid = item.get("parent_conversation_id")
    item_rcid = item.get("root_conversation_id")
    if cid == "__unscoped__":
        return not item_cid and not item_rcid
    if cid is not None:
        return cid in (item_cid, item_pcid, item_rcid)
    return rcid in (item_rcid, item_cid)


def _filter_summaries(
    summaries: list[dict[str, Any]],
    *,
    include_archived: bool = False,
    cwd_filter: str | None = None,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    scope: str | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    items = [item for item in summaries if include_archived or not item.get("archived")]
    if scope == "conversation" or (scope is None and (conversation_id or root_conversation_id)):
        if not ((conversation_id or "").strip() or (root_conversation_id or "").strip()):
            return []
        items = [
            item
            for item in items
            if _matches_conversation(
                item,
                conversation_id=conversation_id,
                root_conversation_id=root_conversation_id,
            )
        ]
    base = _normalize_cwd_filter(cwd_filter)
    if base is not None:
        repo_aliases = _repo_aliases_by_name(summaries)
        items = [item for item in items if _matches_cwd(item, base, repo_aliases)]
    elif scope == "workspace":
        return []

    if search:
        needle = search.casefold()
        fields = ("title", "job_id", "cwd", "role", "batch_id", "conversation_id")
        items = [
            item
            for item in items
            if any(needle in str(item.get(key) or "").casefold() for key in fields)
        ]
    return items


def _filter_and_sort_summaries(
    summaries: list[dict[str, Any]],
    *,
    limit: int = 30,
    include_archived: bool = False,
    cwd_filter: str | None = None,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    scope: str | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    items = _filter_summaries(
        summaries,
        include_archived=include_archived,
        cwd_filter=cwd_filter,
        conversation_id=conversation_id,
        root_conversation_id=root_conversation_id,
        scope=scope,
        search=search,
    )
    items.sort(
        key=lambda item: (
            _is_live_running(item),
            bool(item.get("pinned", False)),
            _started_at_value(item),
        ),
        reverse=True,
    )
    return items[: max(1, limit)]


def list_jobs(
    limit: int = 30,
    include_archived: bool = False,
    cwd_filter: str | None = None,
    search: str | None = None,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    scope: str | None = None,
) -> list[dict[str, Any]]:
    return _filter_and_sort_summaries(
        _all_job_summaries(),
        limit=limit,
        include_archived=include_archived,
        cwd_filter=cwd_filter,
        conversation_id=conversation_id,
        root_conversation_id=root_conversation_id,
        scope=scope,
        search=search,
    )


def get_session_stats(summaries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    total_bytes = 0
    if JOBS_DIR.is_dir():
        for path in JOBS_DIR.iterdir():
            if path.suffix in (".json", ".md"):
                with contextlib.suppress(OSError):
                    total_bytes += path.stat().st_size
    jobs = summaries if summaries is not None else _all_job_summaries()
    archived_count = sum(bool(job.get("archived", False)) for job in jobs)
    return {
        "total_count": len(jobs),
        "active_count": len(jobs) - archived_count,
        "archived_count": archived_count,
        "pinned_count": sum(bool(job.get("pinned", False)) for job in jobs),
        "running_count": sum(_is_live_running(job) for job in jobs),
        "total_bytes": total_bytes,
    }


def _all_job_records() -> list[dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    if JOBS_DIR.is_dir():
        for path in JOBS_DIR.glob("*.json"):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if isinstance(item, dict) and isinstance(item.get("job_id"), str):
                records[item["job_id"]] = item
    records.update(_JOBS)
    return list(records.values())


def _validate_job_id(job_id: str) -> None:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError(f"Invalid job_id: {job_id}")


def update_job_metadata(
    job_id: str,
    *,
    title: str | None = None,
    pinned: bool | None = None,
    archived: bool | None = None,
) -> dict[str, Any]:
    _validate_job_id(job_id)
    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise ValueError("title must not be empty")
    if pinned is not None and not isinstance(pinned, bool):
        raise ValueError("pinned must be a boolean")
    if archived is not None and not isinstance(archived, bool):
        raise ValueError("archived must be a boolean")
    rec = _load_job_record(job_id)
    if rec is None:
        raise ValueError(f"Unknown job_id: {job_id}")
    target = _JOBS.get(job_id, rec)
    target.setdefault("pinned", False)
    target.setdefault("archived", False)
    if title is not None:
        target["title"] = title.strip()
    if pinned is not None:
        target["pinned"] = pinned
    if archived is not None:
        target["archived"] = archived
    _persist_job(target)
    return _load_job_record(job_id) or dict(target)


def delete_job_files(job_id: str) -> bool:
    _validate_job_id(job_id)
    rec = _load_job_record(job_id)
    if _is_live_running_record(rec or {"job_id": job_id}):
        raise ValueError("Cannot delete a running job")
    removed = False
    for suffix in (".json", ".md"):
        path = JOBS_DIR / f"{job_id}{suffix}"
        try:
            path.unlink()
            removed = True
        except FileNotFoundError:
            pass
    _JOBS.pop(job_id, None)
    _SUMMARY_CACHE.pop(job_id, None)
    return removed


def apply_session_retention(policy: dict[str, Any] | None = None) -> dict[str, int]:
    settings = load_session_policy() if policy is None else _validate_session_policy(policy, strict=True)
    result = {"archived": 0, "deleted": 0}
    mode = settings["retention_mode"]
    if mode == "keep_all":
        return result
    candidates = [
        item
        for item in _all_job_summaries()
        if not _is_live_running_record(item) and not item.get("pinned", False)
    ]
    if mode == "auto_archive":
        candidates = [item for item in candidates if not item.get("archived", False)]
    candidates.sort(key=_started_at_value, reverse=True)
    cutoff = time.time() - settings["retention_days"] * 86400
    for index, item in enumerate(candidates):
        if index < settings["retention_keep"] and _started_at_value(item) >= cutoff:
            continue
        job_id = str(item.get("job_id") or "")
        if not job_id:
            continue
        if mode == "auto_archive":
            update_job_metadata(job_id, archived=True)
            result["archived"] += 1
        elif delete_job_files(job_id):
            result["deleted"] += 1
    return result


def manage_sessions(
    action: str,
    *,
    job_id: str | None = None,
    title: str | None = None,
    retention_mode: str | None = None,
    retention_keep: int | None = None,
    retention_days: int | None = None,
    cwd_filter: str | None = None,
    scope: str | None = None,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    actions = {
        "pin", "unpin", "rename", "archive", "unarchive", "delete",
        "archive_completed", "clear_completed", "clear_archived", "set_retention",
        "apply_retention",
    }
    if action not in actions:
        raise ValueError(f"Invalid session action: {action}")
    counts = {"updated": 0, "archived": 0, "deleted": 0}
    response: dict[str, Any] = {"action": action}
    if action in {"pin", "unpin", "rename", "archive", "unarchive", "delete"}:
        if job_id is None:
            raise ValueError(f"job_id is required for {action}")
        if action == "rename" and title is None:
            raise ValueError("title is required for rename")
        if action == "delete":
            counts["deleted"] = int(delete_job_files(job_id))
        else:
            changes: dict[str, Any] = {}
            if action in {"pin", "unpin"}:
                changes["pinned"] = action == "pin"
            elif action in {"archive", "unarchive"}:
                changes["archived"] = action == "archive"
                counts["archived"] = int(action == "archive")
            else:
                changes["title"] = title
            update_job_metadata(job_id, **changes)
            counts["updated"] = 1
    elif action == "set_retention":
        current = load_session_policy()
        response["session_policy"] = save_session_policy(
            retention_mode if retention_mode is not None else current["retention_mode"],
            retention_keep if retention_keep is not None else current["retention_keep"],
            retention_days if retention_days is not None else current["retention_days"],
        )
    elif action == "apply_retention":
        counts.update(apply_session_retention())
        counts["updated"] = counts["archived"]
    else:
        records = _filter_summaries(
            _all_job_summaries(),
            include_archived=action == "clear_archived",
            cwd_filter=cwd_filter,
            scope=scope,
            conversation_id=conversation_id,
            root_conversation_id=root_conversation_id,
            search=search,
        )
        for item in records:
            if _is_live_running_record(item) or item.get("pinned"):
                continue
            if action == "clear_archived" and not item.get("archived"):
                continue
            if action == "archive_completed":
                update_job_metadata(str(item["job_id"]), archived=True)
                counts["updated"] += 1
                counts["archived"] += 1
            else:
                counts["deleted"] += int(delete_job_files(str(item["job_id"])))
    response.update(counts)
    response["session_stats"] = get_session_stats()
    return response


def get_monitor_snapshot(
    job_id: str | None = None,
    limit: int = 30,
    include_archived: bool = False,
    cwd_filter: str | None = None,
    search: str | None = None,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    scope: str | None = None,
    host_conversation_id: str | None = None,
    host_root_conversation_id: str | None = None,
    host_workspace_cwd: str | None = None,
) -> dict[str, Any]:
    """Return full rich payload for the Codex Monitor MCP App UI."""
    norm_host_conv = (
        host_conversation_id.strip()
        if isinstance(host_conversation_id, str) and host_conversation_id.strip()
        else None
    )
    norm_host_root_conv = (
        host_root_conversation_id.strip()
        if isinstance(host_root_conversation_id, str) and host_root_conversation_id.strip()
        else None
    )
    norm_host_cwd = (
        _resolve_canonical_workspace(host_workspace_cwd.strip())
        if isinstance(host_workspace_cwd, str) and host_workspace_cwd.strip()
        else None
    )
    norm_scope_cwd = (
        _resolve_canonical_workspace(cwd_filter.strip())
        if isinstance(cwd_filter, str) and cwd_filter.strip()
        else None
    )
    resolved_scope = scope or (
        "conversation" if (conversation_id or root_conversation_id) else ("workspace" if norm_scope_cwd or norm_host_cwd else "all")
    )
    filter_cwd = norm_scope_cwd or (norm_host_cwd if resolved_scope == "workspace" else None)
    all_summaries = _all_job_summaries()
    jobs = _filter_and_sort_summaries(
        all_summaries,
        limit=limit,
        include_archived=include_archived,
        cwd_filter=filter_cwd,
        conversation_id=conversation_id,
        root_conversation_id=root_conversation_id,
        scope=resolved_scope,
        search=search,
    )
    selected_id = job_id
    if not selected_id and jobs:
        selected_id = next(
            (job["job_id"] for job in jobs if _is_live_running(job)),
            jobs[0].get("job_id"),
        )
    selected = _load_job_record(selected_id) if selected_id else None
    if selected is not None:
        selected = dict(selected)
        selected.setdefault("pinned", False)
        selected.setdefault("archived", False)
        selected["orphaned"] = bool(
            selected.get("status") == "running" and not _is_live_running_record(selected)
        )
        selected["changed_files"] = [
            dict(changed) if isinstance(changed, dict) else changed
            for changed in selected.get("changed_files") or []
        ]
        _enrich_changed_files_from_rollout(selected)
        _attach_rollout_subagents(selected)
    repo_aliases = _repo_aliases_by_name(all_summaries)
    latest_by_cwd: dict[str, float] = {}
    conversations_by_key: dict[str, dict[str, Any]] = {}
    for summary in all_summaries:
        eff = _effective_workspace(summary, repo_aliases)
        ts_val = _started_at_value(summary)
        if eff:
            if ts_val >= latest_by_cwd.get(eff, -1.0):
                latest_by_cwd[eff] = ts_val
        if summary.get("archived", False):
            continue
        key = summary.get("root_conversation_id") or summary.get("conversation_id") or "__unscoped__"
        conversation = conversations_by_key.setdefault(key, {
            "conversation_key": key,
            "job_count": 0,
            "live_running_count": 0,
        })
        conversation["job_count"] += 1
        conversation["live_running_count"] += int(_is_live_running(summary))
        if ts_val >= conversation.get("latest_started_at", float("-inf")):
            title = _truncate(str(summary.get("title") or "Codex"), 48)
            unscoped = key == "__unscoped__"
            label = f"{Path(eff).name} · {title}" if eff else title
            conversation.update(
                conversation_id=None if unscoped else summary.get("conversation_id"),
                root_conversation_id=None if unscoped else summary.get("root_conversation_id"),
                label="早期未绑定对话" if unscoped else label,
                workspace=eff,
                latest_started_at=ts_val,
            )
    conversations = list(conversations_by_key.values())
    conversations.sort(
        key=lambda item: (item["live_running_count"] > 0, item["latest_started_at"]),
        reverse=True,
    )
    workspaces = [p for p, _ in sorted(latest_by_cwd.items(), key=lambda kv: kv[1], reverse=True)]
    for cwd in (norm_host_cwd, norm_scope_cwd):
        if cwd and cwd not in workspaces:
            workspaces.insert(0, cwd)
    home = Path.home().resolve()
    skip_parents = {
        home,
        home / "Desktop",
        home / "Documents",
        home / "Downloads",
        Path("/"),
        Path("/tmp"),
        Path("/var"),
        Path("/private/tmp"),
        Path("/private/var"),
    }
    parent_counts: dict[Path, int] = {}
    for ws in list(workspaces):
        parent = Path(ws).parent
        if parent in skip_parents or len(parent.parts) < 4 or str(parent).startswith(("/private/var", "/var/folders")):
            continue
        parent_counts[parent] = parent_counts.get(parent, 0) + 1
    for parent, count in parent_counts.items():
        p_str = str(parent)
        if count >= 2 and p_str not in workspaces:
            workspaces.append(p_str)
    return {
        "jobs": jobs,
        "selected_job_id": selected_id,
        "selected_job": selected,
        "session_stats": get_session_stats(summaries=all_summaries),
        "conversations": conversations,
        "scope": resolved_scope,
        "scope_conversation_id": conversation_id,
        "scope_root_conversation_id": root_conversation_id,
        "scope_workspace_cwd": norm_scope_cwd or norm_host_cwd,
        "host_conversation_id": norm_host_conv,
        "host_root_conversation_id": norm_host_root_conv,
        "host_workspace_cwd": norm_host_cwd,
        "workspaces": workspaces,
    }
