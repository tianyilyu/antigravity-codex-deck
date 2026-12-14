"""Rollout discovery, diff enrichment, and dynamic spawn_agent subagent inspection."""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

MAX_ROLLOUT_CACHE_ENTRIES = 256
MAX_FILE_PATCH_CHARS = 6000
_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_HUNK_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,(\d+))?\s+@@(.*)$")

_ROLLOUT_THREAD_CACHE: OrderedDict[
    tuple[str, str],
    tuple[tuple[tuple[str, int, int], ...], list[dict[str, Any]], list[dict[str, Any]], list[str]],
] = OrderedDict()
_ROLLOUT_STEPS_CACHE: OrderedDict[
    tuple[str, str],
    tuple[tuple[tuple[str, int, int], ...], list[dict[str, Any]], str, str | None],
] = OrderedDict()


def _lru_set(cache: OrderedDict[Any, Any], key: Any, value: Any, max_entries: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_entries:
        cache.popitem(last=False)


def workspace_file_path(raw_path: Any, cwd_root: Path) -> tuple[Path, str] | None:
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


def limited_patch(existing: str, addition: str, max_chars: int = MAX_FILE_PATCH_CHARS) -> str:
    joined = f"{existing}\n\n{addition}" if existing and addition else existing or addition
    if len(joined) <= max_chars:
        return joined
    marker = "\n... (patch truncated)"
    return joined[: max_chars - len(marker)] + marker


def change_entries(changes: Any):
    if isinstance(changes, dict):
        yield from changes.items()
    elif isinstance(changes, list):
        for change in changes:
            if isinstance(change, dict):
                yield change.get("path") or change.get("raw_path"), change


def find_rollout_paths(
    thread_id: str,
    sessions_dir: Path,
    path_index: dict[str, list[Path]] | None = None,
) -> list[Path]:
    if not isinstance(thread_id, str) or not _THREAD_ID_RE.fullmatch(thread_id):
        return []
    if path_index is not None and thread_id in path_index:
        return path_index[thread_id]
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
        result: list[Path] = []
        if path_index is not None:
            path_index[thread_id] = result
        return result
    rollout_paths.sort(key=lambda entry: entry[0], reverse=True)
    result = [path for _, path in rollout_paths]
    if path_index is not None:
        path_index[thread_id] = result
    return result


def rollout_paths_signature(paths: list[Path]) -> tuple[tuple[str, int, int], ...]:
    sig: list[tuple[str, int, int]] = []
    for p in paths:
        try:
            st = p.stat()
            sig.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    return tuple(sig)


def read_rollout_thread(
    thread_id: str,
    sessions_dir: Path,
    cwd: Path,
    *,
    path_index: dict[str, list[Path]] | None = None,
    find_paths_fn: Callable[[str, Path], list[Path]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    if path_index is not None and thread_id in path_index:
        rollout_paths = path_index[thread_id]
    elif find_paths_fn is not None:
        rollout_paths = find_paths_fn(thread_id, sessions_dir)
        if path_index is not None:
            path_index[thread_id] = rollout_paths
    else:
        rollout_paths = find_rollout_paths(thread_id, sessions_dir, path_index=path_index)
    if not rollout_paths:
        return [], [], []
    cwd_root = cwd.resolve()
    sig = rollout_paths_signature(rollout_paths)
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
        source = workspace_file_path(raw_path, cwd_root)
        target = (
            workspace_file_path(move_path, cwd_root)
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
                    for raw_path, change in change_entries(item.get("changes")):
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
                            target["patch"] = limited_patch(target["patch"], unified_diff.strip())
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
                        target["patch"] = limited_patch(target["patch"], synthetic)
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


def collect_rollout_file_diffs(
    thread_id: str,
    sessions_dir: Path,
    cwd: Path,
    *,
    path_index: dict[str, list[Path]] | None = None,
    find_paths_fn: Callable[[str, Path], list[Path]] | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(thread_id, str) or not _THREAD_ID_RE.fullmatch(thread_id):
        return []
    index = path_index if path_index is not None else {}
    collected: dict[str, dict[str, Any]] = {}
    visited = {thread_id}
    pending = [thread_id]
    child_count = 0
    while pending:
        current = pending.pop(0)
        file_diffs, activities, _ = read_rollout_thread(
            current, sessions_dir, cwd, path_index=index, find_paths_fn=find_paths_fn
        )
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
            target["patch"] = limited_patch(target["patch"], file_diff["patch"])
            target["status"] = file_diff["status"]
        for activity in activities:
            child_id = activity.get("agent_thread_id")
            if (
                isinstance(child_id, str)
                and _THREAD_ID_RE.fullmatch(child_id)
                and child_id not in visited
                and child_count < 20
            ):
                child_paths = (
                    index[child_id]
                    if child_id in index
                    else (
                        find_paths_fn(child_id, sessions_dir)
                        if find_paths_fn is not None
                        else find_rollout_paths(child_id, sessions_dir, path_index=index)
                    )
                )
                index[child_id] = child_paths
                if child_paths:
                    visited.add(child_id)
                    child_count += 1
                    pending.append(child_id)
    return list(collected.values())


def normalize_rollout_item(raw_item: Any) -> dict[str, Any] | None:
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
            for p, ch in change_entries(raw_item.get("changes"))
            if p
        ]
        return {"type": "file_change", "changes": changes}
    return raw_item


def rollout_steps(
    thread_id: str,
    sessions_dir: Path,
    *,
    extract_event_details: Callable[[dict[str, Any]], tuple[str, str, str] | None],
    extract_command_meta: Callable[[dict[str, Any]], dict[str, Any] | None],
    truncate_markdown: Callable[[str, int], str],
    truncate_text: Callable[[str, int], str],
    path_index: dict[str, list[Path]] | None = None,
    find_paths_fn: Callable[[str, Path], list[Path]] | None = None,
) -> tuple[list[dict[str, Any]], str, str | None]:
    if path_index is not None and thread_id in path_index:
        rollout_paths = path_index[thread_id]
    elif find_paths_fn is not None:
        rollout_paths = find_paths_fn(thread_id, sessions_dir)
        if path_index is not None:
            path_index[thread_id] = rollout_paths
    else:
        rollout_paths = find_rollout_paths(thread_id, sessions_dir, path_index=path_index)
    if not rollout_paths:
        return [], "", None
    sig = rollout_paths_signature(rollout_paths)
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
                        norm_item = normalize_rollout_item(raw_item) if raw_item is not None else None
                        if raw_item is not None and norm_item is None:
                            continue
                        event = {
                            "type": payload_type,
                            "item": norm_item,
                            "usage": payload.get("usage"),
                            "message": payload.get("message"),
                        }
                    extracted = extract_event_details(event)
                    if extracted is None:
                        continue
                    kind, detail, full_detail = extracted
                    cmd_meta = extract_command_meta(event)
                    ts = obj.get("timestamp") or obj.get("ts") or ""
                    step_entry: dict[str, Any] = {
                        "ts": ts,
                        "kind": kind,
                        "detail": truncate_markdown(full_detail, 600)
                        if kind in ("reasoning", "agent_message")
                        else truncate_text(detail, 240),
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


def attach_rollout_subagents(
    job: dict[str, Any],
    sessions_dir: Path,
    *,
    extract_event_details: Callable[[dict[str, Any]], tuple[str, str, str] | None],
    extract_command_meta: Callable[[dict[str, Any]], dict[str, Any] | None],
    truncate_markdown: Callable[[str, int], str],
    truncate_text: Callable[[str, int], str],
    path_index: dict[str, list[Path]] | None = None,
    find_paths_fn: Callable[[str, Path], list[Path]] | None = None,
) -> None:
    root_thread = job.get("thread_id")
    if not isinstance(root_thread, str) or not _THREAD_ID_RE.fullmatch(root_thread):
        job["subagents"] = []
        return
    index = path_index if path_index is not None else {}
    visited = {root_thread}
    pending = [root_thread]
    subagents: list[dict[str, Any]] = []
    child_count = 0
    while pending and child_count < 20:
        parent_thread = pending.pop(0)
        _, activities, _ = read_rollout_thread(
            parent_thread,
            sessions_dir,
            Path(job.get("cwd") or "."),
            path_index=index,
            find_paths_fn=find_paths_fn,
        )
        for activity in activities:
            child_id = activity.get("agent_thread_id")
            if (
                not isinstance(child_id, str)
                or not _THREAD_ID_RE.fullmatch(child_id)
                or child_id in visited
                or child_count >= 20
            ):
                continue
            child_paths = (
                index[child_id]
                if child_id in index
                else (
                    find_paths_fn(child_id, sessions_dir)
                    if find_paths_fn is not None
                    else find_rollout_paths(child_id, sessions_dir, path_index=index)
                )
            )
            index[child_id] = child_paths
            if not child_paths:
                continue
            visited.add(child_id)
            child_count += 1
            steps, rollout_summary, rollout_status = rollout_steps(
                child_id,
                sessions_dir,
                extract_event_details=extract_event_details,
                extract_command_meta=extract_command_meta,
                truncate_markdown=truncate_markdown,
                truncate_text=truncate_text,
                path_index=index,
                find_paths_fn=find_paths_fn,
            )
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
                    "summary": truncate_markdown(summary, 1600) if summary else "",
                    "recent_steps": steps[-15:],
                }
            )
            pending.append(child_id)
    job["subagents"] = subagents


def enrich_changed_files_from_rollout(
    job: dict[str, Any],
    sessions_dir: Path,
    *,
    path_index: dict[str, list[Path]] | None = None,
    find_paths_fn: Callable[[str, Path], list[Path]] | None = None,
    force: bool = False,
) -> None:
    if not force and job.get("rollout_enriched") and job.get("status") != "running":
        return
    thread_id = job.get("thread_id")
    if not thread_id:
        return
    cwd = Path(job.get("cwd") or ".").resolve()
    rollout_files = collect_rollout_file_diffs(
        thread_id, sessions_dir, cwd, path_index=path_index, find_paths_fn=find_paths_fn
    )
    changed_files = job.setdefault("changed_files", [])
    if not isinstance(changed_files, list):
        changed_files = []
        job["changed_files"] = changed_files

    existing_by_path: dict[str, dict[str, Any]] = {}
    for changed in changed_files:
        if not isinstance(changed, dict):
            continue
        normalized = workspace_file_path(changed.get("path"), cwd)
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
