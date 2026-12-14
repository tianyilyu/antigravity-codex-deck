"""FastMCP stdio server bridging Antigravity (Gemini) to local Codex CLI + MCP App UI.

Supports dynamic capability discovery from `~/.codex/` and `~/.cc-switch/`,
streaming MCP progress updates, non-blocking background subagent jobs
(`codex_start` / `codex_status` / `codex_cancel`), optional Git `--worktree`,
and a native Antigravity `Codex Monitor` side-pane MCP App (`ui://codex-worker/monitor.html`).
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import runner  # noqa: E402
from runner import (  # noqa: E402
    cancel_job,
    execute_codex_job,
    get_job_status,
    get_monitor_snapshot,
    list_jobs,
    lookup_thread_conversation,
    start_codex_background_job,
    wait_for_job,
    wait_for_jobs,
)

CODEX_HOME_DIR = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
CC_SWITCH_DB = Path("~/.cc-switch/cc-switch.db").expanduser()
DEFAULTS_FILE = Path(
    os.environ.get("CODEX_WORKER_DEFAULTS_FILE")
    or str(Path.home() / ".codex" / "worker_defaults.json")
).expanduser()
MONITOR_APP_URI = "ui://codex-worker/monitor.html"
DEFAULT_MONITOR_HTML = _HERE / "ui" / "dist" / "monitor.html"

MONITOR_PANE_META = {
    "ui": {"resourceUri": MONITOR_APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Codex Monitor"},
            {"type": "global", "title": "Codex Monitor"},
        ]
    },
}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}

_BASE_DIRECTIVE = (
    "[EXECUTION DIRECTIVE]\n"
    "Be concise and factual. Avoid contrastive filler ('not X, but Y' / '不是……而是……'), apologies, and praise.\n"
    "Distinguish reproduced, inferred, and unverified findings.\n"
    "Write minimal, idiomatic code. Avoid speculative wrappers and preserve necessary error handling "
    "at real failure boundaries. Follow the caller's requested output format."
)
ANTI_HEDGING_DIRECTIVE = _BASE_DIRECTIVE + (
    "\nUnless the caller specifies another output format, return only (a) modified file paths, "
    "(b) a concise factual summary of changes, and (c) exact verification command exit status and key output."
)


def _build_prompt_with_directive(
    prompt: str, *, mode: Literal["edit", "readonly", "review"]
) -> tuple[str, str]:
    directive = ANTI_HEDGING_DIRECTIVE if mode == "edit" else _BASE_DIRECTIVE
    return f"{directive}\n\n{prompt.strip()}", directive


mcp = MCPServer("codex-worker")


_ALLOWED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".tif"}


def _validate_cwd(cwd: str) -> Path:
    path = Path(cwd).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"cwd does not exist or is not a directory: {cwd}")
    return path


def _validate_images(images: list[str] | None, work_dir: Path) -> list[str]:
    if not images:
        return []
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in images:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("Each image path must be a non-empty string")
        candidate = Path(raw.strip()).expanduser()
        if not candidate.is_absolute():
            candidate = work_dir / candidate
        path = candidate.resolve()
        if not path.is_file():
            raise ValueError(f"Image file not found: {raw}")
        if path.suffix.lower() not in _ALLOWED_IMAGE_SUFFIXES:
            raise ValueError(f"Unsupported image file extension: {path.name}")
        path_str = str(path)
        if path_str not in seen:
            seen.add(path_str)
            resolved.append(path_str)
    return resolved


def _load_codex_config() -> dict:
    cfg_path = CODEX_HOME_DIR / "config.toml"
    if not cfg_path.is_file():
        return {}
    return tomllib.loads(cfg_path.read_text(encoding="utf-8"))


_DEFAULT_POLICY_MODES = {"auto", "fallback", "strict"}
_DEFAULT_EFFORTS = ["low", "medium", "high", "xhigh", "max"]


def load_defaults() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "policy_mode": "auto",
        "model": None,
        "reasoning_effort": None,
        "provider_name": None,
    }
    try:
        raw = json.loads(DEFAULTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return defaults
    if not isinstance(raw, dict):
        return defaults
    mode = raw.get("policy_mode")
    if isinstance(mode, str) and mode in _DEFAULT_POLICY_MODES:
        defaults["policy_mode"] = mode
    for key in ("model", "reasoning_effort", "provider_name"):
        value = raw.get(key)
        defaults[key] = value.strip() if isinstance(value, str) and value.strip() else None
    return defaults


def _resolve_execution_options(
    model: str | None,
    reasoning_effort: str | None,
    provider_name: str | None,
) -> tuple[str | None, str | None, str | None, dict[str, Any]]:
    defaults = load_defaults()
    mode = defaults["policy_mode"]
    pairs = (
        (model, "model"),
        (reasoning_effort, "reasoning_effort"),
        (provider_name, "provider_name"),
    )
    if mode == "fallback":
        resolved = tuple(caller if isinstance(caller, str) and caller.strip() else defaults[key] for caller, key in pairs)
    elif mode == "strict":
        resolved = tuple(defaults[key] if defaults[key] else caller for caller, key in pairs)
    else:
        resolved = (model, reasoning_effort, provider_name)
    return (*resolved, defaults)


def _extract_catalog_models(raw_catalog: dict) -> list[dict]:
    items = []
    for m in raw_catalog.get("models", []):
        if not isinstance(m, dict):
            continue
        efforts = (
            m.get("supported_reasoning_levels")
            or m.get("reasoning_levels")
            or m.get("reasoningLevels")
            or []
        )
        if isinstance(efforts, list) and efforts and isinstance(efforts[0], dict):
            efforts = [e.get("effort") for e in efforts if isinstance(e, dict) and e.get("effort")]
        items.append(
            {
                "slug": m.get("slug") or m.get("model"),
                "display_name": m.get("display_name") or m.get("displayName"),
                "default_reasoning_level": m.get("default_reasoning_level")
                or m.get("defaultReasoningLevel"),
                "supported_reasoning_levels": efforts,
                "context_window": m.get("context_window") or m.get("contextWindow"),
            }
        )
    return items


def _read_cc_switch_providers(include_secrets: bool = False) -> list[dict]:
    if not CC_SWITCH_DB.is_file():
        return []
    providers = []
    try:
        conn = sqlite3.connect(f"file:{CC_SWITCH_DB}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT id, name, is_current, settings_config "
            "FROM providers WHERE app_type = 'codex' ORDER BY is_current DESC, sort_index ASC"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    for pid, name, is_current, raw_cfg in rows:
        try:
            cfg_obj = json.loads(raw_cfg or "{}")
            toml_str = cfg_obj.get("config") if isinstance(cfg_obj, dict) else ""
            parsed_toml = tomllib.loads(toml_str) if isinstance(toml_str, str) and toml_str.strip() else {}
        except (ValueError, TypeError, tomllib.TOMLDecodeError):
            continue
        mp_name = parsed_toml.get("model_provider")
        mp_block = (parsed_toml.get("model_providers") or {}).get(mp_name, {}) if mp_name else {}

        entry: dict = {
            "id": pid,
            "name": name,
            "is_current": bool(is_current),
            "model": parsed_toml.get("model"),
            "model_reasoning_effort": parsed_toml.get("model_reasoning_effort"),
            "model_provider": mp_name,
            "base_url": mp_block.get("base_url") if isinstance(mp_block, dict) else None,
            "wire_api": mp_block.get("wire_api") if isinstance(mp_block, dict) else None,
        }
        if isinstance(cfg_obj, dict) and isinstance(cfg_obj.get("modelCatalog"), dict):
            entry["catalog_models"] = _extract_catalog_models(cfg_obj["modelCatalog"])
        if include_secrets:
            entry["_raw_toml"] = toml_str or ""
            entry["_auth"] = cfg_obj.get("auth") if isinstance(cfg_obj, dict) else {}
        providers.append(entry)
    return providers


def _cc_switch_auth_configured() -> bool:
    if not CC_SWITCH_DB.is_file():
        return False
    conn = sqlite3.connect(f"file:{CC_SWITCH_DB}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT settings_config FROM providers WHERE app_type = 'codex'").fetchall()
    finally:
        conn.close()
    for (raw_cfg,) in rows:
        try:
            cfg_obj = json.loads(raw_cfg or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(cfg_obj, dict) and cfg_obj.get("auth"):
            return True
    return False


def _query_remote_models_sync(base_url: str, token: str) -> dict:
    base = base_url.rstrip("/")
    candidates = [f"{base}/models"] if base.endswith("/v1") else [f"{base}/v1/models", f"{base}/models"]
    last_error = None
    for url in candidates:
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "User-Agent": "codex-worker/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                ids = [m.get("id") for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]
                return {"ok": True, "endpoint": url, "models": ids}
        except Exception as exc:  # noqa: BLE001
            last_error = f"{url}: {exc}"
    return {"ok": False, "error": last_error}


def _common_codex_overrides(
    sandbox: str,
    reasoning_effort: str | None,
    model: str | None,
) -> list[str]:
    opts = [
        "-c",
        "notify=[]",
        "-c",
        "mcp_servers={}",
        "-c",
        f'sandbox_mode="{sandbox}"',
        "-c",
        'approval_policy="never"',
    ]
    if reasoning_effort and reasoning_effort.strip():
        opts.extend(["-c", f'model_reasoning_effort="{reasoning_effort.strip()}"'])
    if model and model.strip():
        opts.extend(["-m", model.strip()])
    return opts


def _prepare_provider_env(
    provider_name: str | None,
) -> tuple[tempfile.TemporaryDirectory[str] | None, dict[str, str] | None]:
    if not provider_name or not provider_name.strip():
        return None, None

    target = provider_name.strip().lower()
    providers = _read_cc_switch_providers(include_secrets=True)
    matched = next(
        (p for p in providers if p["name"].lower() == target or p["id"].lower() == target),
        None,
    )
    if not matched:
        available = [p["name"] for p in providers]
        raise ValueError(f"Unknown cc-switch Codex provider '{provider_name}'. Available: {available}")
    if matched.get("is_current"):
        return None, None

    tmp_dir = tempfile.TemporaryDirectory(prefix="codex_home_")
    home_path = Path(tmp_dir.name)
    os.chmod(home_path, 0o700)

    raw_toml = matched.get("_raw_toml") or ""
    auth_obj = matched.get("_auth")
    if raw_toml:
        (home_path / "config.toml").write_text(raw_toml, encoding="utf-8")
        os.chmod(home_path / "config.toml", 0o600)
    if isinstance(auth_obj, dict) and auth_obj:
        (home_path / "auth.json").write_text(json.dumps(auth_obj), encoding="utf-8")
        os.chmod(home_path / "auth.json", 0o600)

    env = os.environ.copy()
    env["CODEX_HOME"] = str(home_path)
    return tmp_dir, env


def _build_exec_args(
    work_dir: Path,
    sandbox: str,
    reasoning_effort: str | None,
    model: str | None,
    worktree: bool,
    images: list[str] | None = None,
) -> list[str]:
    args = [
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-C",
        str(work_dir),
    ]
    if worktree:
        args.append("--worktree")
    for img in images or []:
        args.append(f"--image={img}")
    args.extend(_common_codex_overrides(sandbox, reasoning_effort, model))
    args.append("-")
    return args


def _monitor_summary_text(snapshot: dict) -> str:
    jobs = snapshot.get("jobs") or []
    sel = snapshot.get("selected_job")
    if not sel:
        return "Codex Monitor opened. No Codex jobs recorded yet."
    label = sel.get("title") or sel.get("job_id")
    return (
        f"Codex Monitor showing `{label}` (`{sel.get('job_id')}`, "
        f"status={sel.get('status')}, elapsed={sel.get('elapsed_sec')}s, "
        f"events={len(sel.get('full_events') or [])}, total_jobs={len(jobs)})."
    )


def _collect_capabilities(query_remote_models: bool = False) -> dict:
    cfg = _load_codex_config()
    active_provider_id = cfg.get("model_provider")
    providers_cfg = cfg.get("model_providers") or {}
    active_provider_block = providers_cfg.get(active_provider_id, {}) if active_provider_id else {}

    catalog_path = Path(
        cfg.get("model_catalog_json") or (CODEX_HOME_DIR / "cc-switch-model-catalog.json")
    ).expanduser()
    catalog_models: list[dict] = []
    if catalog_path.is_file():
        try:
            catalog_models = _extract_catalog_models(
                json.loads(catalog_path.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError, TypeError):
            catalog_models = []

    desktop_cfg = cfg.get("desktop") or {}
    available_efforts: list[str] = []
    for model_info in catalog_models:
        for effort in model_info.get("supported_reasoning_levels") or []:
            if effort not in available_efforts:
                available_efforts.append(effort)
    if not available_efforts:
        configured_efforts = desktop_cfg.get("enabled-reasoning-efforts")
        if isinstance(configured_efforts, list):
            available_efforts = [e for e in configured_efforts if isinstance(e, str) and e]
    if not available_efforts:
        available_efforts = list(_DEFAULT_EFFORTS)

    auth_path = CODEX_HOME_DIR / "auth.json"
    auth_configured = bool(
        os.environ.get("OPENAI_API_KEY")
        or auth_path.is_file()
        or (isinstance(active_provider_block, dict) and active_provider_block.get("experimental_bearer_token"))
        or _cc_switch_auth_configured()
    )
    payload: dict[str, Any] = {
        "active": {
            "model": cfg.get("model"),
            "model_provider": active_provider_id,
            "provider_name": active_provider_block.get("name")
            if isinstance(active_provider_block, dict)
            else None,
            "base_url": active_provider_block.get("base_url")
            if isinstance(active_provider_block, dict)
            else None,
            "wire_api": active_provider_block.get("wire_api")
            if isinstance(active_provider_block, dict)
            else None,
            "model_reasoning_effort": cfg.get("model_reasoning_effort"),
            "desktop_enabled_reasoning_efforts": desktop_cfg.get("enabled-reasoning-efforts"),
        },
        "catalog_models": catalog_models,
        "cc_switch_installed": CC_SWITCH_DB.is_file(),
        "cc_switch_providers": _read_cc_switch_providers(include_secrets=False),
        "auth_configured": auth_configured,
        "available_efforts": available_efforts,
        "worker_defaults": load_defaults(),
    }

    if query_remote_models and isinstance(active_provider_block, dict):
        base_url = active_provider_block.get("base_url")
        token = active_provider_block.get("experimental_bearer_token") or ""
        if not token and auth_path.is_file():
            try:
                auth_json = json.loads(auth_path.read_text(encoding="utf-8"))
                token = auth_json.get("OPENAI_API_KEY", "")
            except (OSError, ValueError, TypeError):
                token = ""
        if base_url and token:
            payload["remote_models_probe"] = _query_remote_models_sync(base_url, token)
    return payload


_CAPABILITIES_CACHE: dict[str, Any] = {"key": None, "ts": 0.0, "payload": None}
_CAPABILITIES_CACHE_TTL_SEC = 5.0


def _safe_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _clean_conv_id(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _extract_meta_dict(ctx: Context | None) -> dict[str, Any]:
    if ctx is None:
        return {}
    req_ctx = getattr(ctx, "request_context", None)
    meta = getattr(req_ctx, "meta", None)
    if meta is None:
        return {}
    if isinstance(meta, dict):
        return meta
    if hasattr(meta, "model_dump"):
        dumped = meta.model_dump()
        return dumped if isinstance(dumped, dict) else {}
    return {}


def _resolve_conversation_context(
    ctx: Context | None,
    *,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    meta = _extract_meta_dict(ctx)
    conv_id = (
        _clean_conv_id(conversation_id)
        or _clean_conv_id(meta.get("antigravity.google/conversation_id"))
        or _clean_conv_id(meta.get("conversation_id"))
    )
    parent_conv_id = (
        _clean_conv_id(parent_conversation_id)
        or _clean_conv_id(meta.get("antigravity.google/parent_conversation_id"))
        or _clean_conv_id(meta.get("parent_conversation_id"))
    )
    root_conv_id = (
        _clean_conv_id(root_conversation_id)
        or _clean_conv_id(meta.get("antigravity.google/root_conversation_id"))
        or _clean_conv_id(meta.get("root_conversation_id"))
    )
    if root_conv_id is None and conv_id is not None and parent_conv_id is None:
        root_conv_id = conv_id
    return conv_id, parent_conv_id, root_conv_id


async def _resolve_workspace_cwd(
    ctx: Context | None,
    cwd_filter: str | None = None,
) -> str | None:
    if isinstance(cwd_filter, str) and cwd_filter.strip():
        return cwd_filter.strip()
    meta = _extract_meta_dict(ctx)
    for key in ("antigravity.google/cwd", "cwd"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    roots_meta = meta.get("antigravity.google/workspace_roots") or meta.get("workspace_roots")
    if isinstance(roots_meta, list) and roots_meta and isinstance(roots_meta[0], str) and roots_meta[0].strip():
        return roots_meta[0].strip()
    session = getattr(ctx, "session", None) if ctx is not None else None
    list_roots = getattr(session, "list_roots", None)
    if callable(list_roots):
        try:
            roots_res = await asyncio.wait_for(list_roots(), timeout=0.35)
            roots = getattr(roots_res, "roots", None) or []
            for root_item in roots:
                uri = str(getattr(root_item, "uri", "") or "")
                parsed = urlparse(uri)
                if parsed.scheme == "file" and parsed.path:
                    local_path = unquote(parsed.path)
                    if Path(local_path).is_dir():
                        return local_path
        except Exception:
            pass
    return None


def _collect_capabilities_cached() -> dict:
    cache_key = (
        str(CODEX_HOME_DIR),
        str(DEFAULTS_FILE),
        str(CC_SWITCH_DB),
        _safe_mtime_ns(CODEX_HOME_DIR / "config.toml"),
        _safe_mtime_ns(CODEX_HOME_DIR / "cc-switch-model-catalog.json"),
        _safe_mtime_ns(CODEX_HOME_DIR / "auth.json"),
        _safe_mtime_ns(DEFAULTS_FILE),
        _safe_mtime_ns(CC_SWITCH_DB),
    )
    now = time.monotonic()
    cached = _CAPABILITIES_CACHE.get("payload")
    if (
        cached is not None
        and _CAPABILITIES_CACHE.get("key") == cache_key
        and (now - float(_CAPABILITIES_CACHE.get("ts") or 0.0)) < _CAPABILITIES_CACHE_TTL_SEC
    ):
        return cached
    payload = _collect_capabilities(query_remote_models=False)
    _CAPABILITIES_CACHE["key"] = cache_key
    _CAPABILITIES_CACHE["ts"] = now
    _CAPABILITIES_CACHE["payload"] = payload
    return payload


def _with_app_metadata(payload: dict | None = None) -> dict:
    result = dict(payload or {})
    caps = _collect_capabilities_cached()
    result["defaults"] = caps.get("worker_defaults") or load_defaults()
    result["session_policy"] = runner.load_session_policy()
    result["capabilities"] = caps
    return result


@mcp.resource(
    MONITOR_APP_URI,
    name="Codex Monitor",
    description="Live Antigravity side-pane UI for monitoring and steering Codex worker jobs",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def monitor_html() -> str:
    html_path = Path(os.environ.get("CODEX_MONITOR_HTML", str(DEFAULT_MONITOR_HTML))).expanduser()
    if not html_path.is_file():
        return (
            "<!doctype html><html><body><pre>"
            f"Codex Monitor UI bundle not found at {html_path}."
            "</pre></body></html>"
        )
    return html_path.read_text(encoding="utf-8")


@mcp.tool(
    name="codex_monitor",
    title="Codex Monitor",
    description=(
        "Open or refresh the interactive Codex Monitor side-pane UI showing live execution "
        "timeline, command outputs, git diffs, changed files, Stop control, and Gemini steering."
    ),
    meta=MONITOR_PANE_META,
)
async def codex_monitor(
    job_id: str | None = None,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    cwd_filter: str | None = None,
    scope: Literal["conversation", "workspace", "all"] | None = None,
    ctx: Context | None = None,
) -> CallToolResult:
    """Open or update the Codex Monitor MCP App view."""
    host_conv_id, _, host_root_conv_id = _resolve_conversation_context(ctx)
    host_cwd = await _resolve_workspace_cwd(ctx, None)
    conv_id, _, root_conv_id = _resolve_conversation_context(
        ctx,
        conversation_id=conversation_id,
        root_conversation_id=root_conversation_id,
    )
    snap = _with_app_metadata(
        get_monitor_snapshot(
            job_id=job_id,
            cwd_filter=cwd_filter,
            conversation_id=conv_id,
            root_conversation_id=root_conv_id,
            scope=scope,
            host_conversation_id=host_conv_id,
            host_root_conversation_id=host_root_conv_id,
            host_workspace_cwd=host_cwd,
        )
    )
    return CallToolResult(
        content=[TextContent(type="text", text=_monitor_summary_text(snap))],
        structuredContent=snap,
    )


@mcp.tool(meta=APP_ONLY_META)
async def codex_monitor_snapshot(
    job_id: str | None = None,
    include_archived: bool = False,
    cwd_filter: str | None = None,
    search: str | None = None,
    limit: int = 30,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    scope: Literal["conversation", "workspace", "all"] | None = None,
    ctx: Context | None = None,
    follow_host: bool = False,
) -> CallToolResult:
    """App-only tool for polling live Codex job state and full event logs."""
    host_conv_id, _, host_root_conv_id = _resolve_conversation_context(ctx)
    host_cwd = await _resolve_workspace_cwd(ctx, None)
    conv_id, _, root_conv_id = _resolve_conversation_context(
        ctx,
        conversation_id=(host_conv_id or conversation_id) if follow_host else conversation_id,
        root_conversation_id=(host_root_conv_id or root_conversation_id) if follow_host else root_conversation_id,
    )
    snap = _with_app_metadata(
        get_monitor_snapshot(
            job_id=job_id,
            include_archived=include_archived,
            cwd_filter=cwd_filter,
            search=search,
            limit=limit,
            conversation_id=conv_id,
            root_conversation_id=root_conv_id,
            scope=scope,
            host_conversation_id=host_conv_id,
            host_root_conversation_id=host_root_conv_id,
            host_workspace_cwd=host_cwd,
        )
    )
    return CallToolResult(
        content=[TextContent(type="text", text="ok")],
        structuredContent=snap,
    )


@mcp.tool(meta=APP_ONLY_META)
async def codex_app_cancel(
    job_id: str,
    include_archived: bool = False,
    cwd_filter: str | None = None,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    scope: Literal["conversation", "workspace", "all"] | None = None,
) -> CallToolResult:
    """App-only tool allowing the Codex Monitor Stop button to cancel a running job."""
    cancel_result = await cancel_job(job_id)
    snap_kwargs: dict[str, Any] = {"job_id": job_id}
    if include_archived:
        snap_kwargs["include_archived"] = True
    if cwd_filter is not None:
        snap_kwargs["cwd_filter"] = cwd_filter
    if _clean_conv_id(conversation_id) is not None:
        snap_kwargs["conversation_id"] = _clean_conv_id(conversation_id)
    if _clean_conv_id(root_conversation_id) is not None:
        snap_kwargs["root_conversation_id"] = _clean_conv_id(root_conversation_id)
    if scope is not None:
        snap_kwargs["scope"] = scope
    snap = _with_app_metadata(get_monitor_snapshot(**snap_kwargs))
    snap["cancel_result"] = cancel_result
    message = cancel_result.get("error") or cancel_result.get("status") or "Cancellation failed"
    return CallToolResult(
        content=[TextContent(type="text", text=message)],
        structuredContent=snap,
        isError=not cancel_result.get("ok"),
    )


@mcp.tool(meta=APP_ONLY_META)
async def codex_app_steer(
    job_id: str,
    prompt: str,
    include_archived: bool = False,
    cwd_filter: str | None = None,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    scope: Literal["conversation", "workspace", "all"] | None = None,
) -> CallToolResult:
    """App-only tool to cancel a worker and continue its Codex thread."""
    try:
        steer_result = await _steer_job_impl(job_id, prompt)
    except ValueError as exc:
        steer_result = {"ok": False, "error": str(exc)}
    # Older launchers returned a job handle without an explicit success flag.
    steer_result.setdefault("ok", bool(steer_result.get("job_id") and not steer_result.get("error")))
    if not steer_result.get("ok") or not steer_result.get("job_id"):
        error = steer_result.get("error") or "Steering failed to start a new job"
        return CallToolResult(
            content=[TextContent(type="text", text=error)],
            structuredContent={"error": error, "steer_result": steer_result},
            isError=True,
        )
    snap_kwargs: dict[str, Any] = {"job_id": steer_result["job_id"]}
    if include_archived:
        snap_kwargs["include_archived"] = True
    if cwd_filter is not None:
        snap_kwargs["cwd_filter"] = cwd_filter
    if _clean_conv_id(conversation_id) is not None:
        snap_kwargs["conversation_id"] = _clean_conv_id(conversation_id)
    if _clean_conv_id(root_conversation_id) is not None:
        snap_kwargs["root_conversation_id"] = _clean_conv_id(root_conversation_id)
    if scope is not None:
        snap_kwargs["scope"] = scope
    snap = _with_app_metadata(get_monitor_snapshot(**snap_kwargs))
    return CallToolResult(
        content=[TextContent(type="text", text="steered")],
        structuredContent=snap,
    )


@mcp.tool(meta=APP_ONLY_META)
async def codex_app_manage_sessions(
    action: str,
    job_id: str | None = None,
    title: str | None = None,
    retention_mode: str | None = None,
    retention_keep: int | None = None,
    retention_days: int | None = None,
    include_archived: bool = False,
    cwd_filter: str | None = None,
    search: str | None = None,
    limit: int = 30,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    scope: Literal["conversation", "workspace", "all"] | None = None,
) -> CallToolResult:
    """App-only session lifecycle controls and retention settings."""
    filters = {
        "cwd_filter": cwd_filter,
        "scope": scope,
        "conversation_id": _clean_conv_id(conversation_id),
        "root_conversation_id": _clean_conv_id(root_conversation_id),
        "search": search,
    }
    action_result = runner.manage_sessions(
        action,
        job_id=job_id,
        title=title,
        retention_mode=retention_mode,
        retention_keep=retention_keep,
        retention_days=retention_days,
        **filters,
    )
    selected_job_id = job_id
    if selected_job_id and runner._load_job_record(selected_job_id) is None:
        selected_job_id = None
    snap = get_monitor_snapshot(
        job_id=selected_job_id,
        include_archived=include_archived,
        limit=limit,
        **filters,
    )
    snap["session_action"] = action_result
    snap = _with_app_metadata(snap)
    return CallToolResult(
        content=[TextContent(type="text", text=action)],
        structuredContent=snap,
    )


@mcp.tool(meta=APP_ONLY_META)
async def codex_get_defaults() -> CallToolResult:
    """App-only tool returning persisted Model/Effort policy defaults."""
    payload = _with_app_metadata()
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload["defaults"], ensure_ascii=False))],
        structuredContent=payload,
    )


@mcp.tool(meta=APP_ONLY_META)
async def codex_set_defaults(
    policy_mode: Literal["auto", "fallback", "strict"] = "auto",
    model: str | None = None,
    reasoning_effort: str | None = None,
    provider_name: str | None = None,
) -> CallToolResult:
    """App-only tool persisting Model/Effort policy defaults."""
    if policy_mode not in _DEFAULT_POLICY_MODES:
        raise ValueError(f"Invalid policy_mode: {policy_mode}")
    payload = {
        "policy_mode": policy_mode,
        "model": model.strip() if isinstance(model, str) and model.strip() else None,
        "reasoning_effort": reasoning_effort.strip()
        if isinstance(reasoning_effort, str) and reasoning_effort.strip()
        else None,
        "provider_name": provider_name.strip()
        if isinstance(provider_name, str) and provider_name.strip()
        else None,
    }
    DEFAULTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(DEFAULTS_FILE.parent, 0o700)
    runner._atomic_write(DEFAULTS_FILE, json.dumps(payload, ensure_ascii=False, indent=2))
    _CAPABILITIES_CACHE["key"] = None
    result = _with_app_metadata()
    return CallToolResult(
        content=[TextContent(type="text", text="ok")],
        structuredContent=result,
    )


@mcp.tool()
async def codex_capabilities(query_remote_models: bool = False) -> str:
    """Inspect available Codex models, reasoning efforts, and cc-switch providers dynamically."""
    capabilities = await asyncio.to_thread(_collect_capabilities, query_remote_models=query_remote_models)
    return json.dumps(
        {
            "defaults": load_defaults(),
            "capabilities": capabilities,
            **capabilities,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def codex_run(
    prompt: str,
    cwd: str,
    title: str | None = None,
    sandbox: Literal["read-only", "workspace-write"] = "workspace-write",
    reasoning_effort: str | None = None,
    model: str | None = None,
    provider_name: str | None = None,
    worktree: bool = False,
    images: list[str] | None = None,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    timeout_sec: int = 150,
    ctx: Context | None = None,
) -> str:
    """Run a Codex agent session synchronously with live MCP progress streaming."""
    conv_id, parent_conv_id, root_conv_id = _resolve_conversation_context(
        ctx,
        conversation_id=conversation_id,
        parent_conversation_id=parent_conversation_id,
        root_conversation_id=root_conversation_id,
    )
    model, reasoning_effort, provider_name, _ = _resolve_execution_options(
        model, reasoning_effort, provider_name
    )
    work_dir = _validate_cwd(cwd)
    validated_images = _validate_images(images, work_dir)
    tmp_dir, env = _prepare_provider_env(provider_name)
    full_prompt, directive_note = _build_prompt_with_directive(
        f"[TASK]\n{prompt.strip()}", mode="edit" if sandbox == "workspace-write" else "readonly"
    )
    args = _build_exec_args(work_dir, sandbox, reasoning_effort, model, worktree, images=validated_images)
    result = await execute_codex_job(
        tool="codex_run",
        args=args,
        cwd=work_dir,
        stdin_text=full_prompt,
        timeout_sec=timeout_sec,
        include_git_status=(sandbox == "workspace-write"),
        model=model,
        reasoning_effort=reasoning_effort,
        provider_name=provider_name,
        task_preview=prompt.strip(),
        title=title,
        directive_note=directive_note,
        conversation_id=conv_id,
        parent_conversation_id=parent_conv_id,
        root_conversation_id=root_conv_id,
        images=validated_images,
        worktree=worktree,
        sandbox=sandbox,
        env=env,
        tmp_dir=tmp_dir,
        ctx=ctx,
    )
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def codex_start(
    prompt: str,
    cwd: str,
    title: str | None = None,
    sandbox: Literal["read-only", "workspace-write"] = "workspace-write",
    reasoning_effort: str | None = None,
    model: str | None = None,
    provider_name: str | None = None,
    worktree: bool = False,
    images: list[str] | None = None,
    timeout_sec: int = 0,
    batch_id: str | None = None,
    role: str | None = None,
    parent_job_id: str | None = None,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    ctx: Context | None = None,
) -> str:
    """Start a long-running Codex task in the background and return `job_id` immediately.

    `timeout_sec <= 0` (the default) imposes no hard wall-clock limit so deep `high`/`max`
    tasks can finish naturally; stop manually anytime via `codex_cancel` or Monitor `Stop`.
    """
    conv_id, parent_conv_id, root_conv_id = _resolve_conversation_context(
        ctx,
        conversation_id=conversation_id,
        parent_conversation_id=parent_conversation_id,
        root_conversation_id=root_conversation_id,
    )
    model, reasoning_effort, provider_name, _ = _resolve_execution_options(
        model, reasoning_effort, provider_name
    )
    work_dir = _validate_cwd(cwd)
    validated_images = _validate_images(images, work_dir)
    tmp_dir, env = _prepare_provider_env(provider_name)
    full_prompt, directive_note = _build_prompt_with_directive(
        f"[TASK]\n{prompt.strip()}", mode="edit" if sandbox == "workspace-write" else "readonly"
    )
    args = _build_exec_args(work_dir, sandbox, reasoning_effort, model, worktree, images=validated_images)
    handle = start_codex_background_job(
        tool="codex_start",
        args=args,
        cwd=work_dir,
        stdin_text=full_prompt,
        timeout_sec=timeout_sec,
        include_git_status=(sandbox == "workspace-write"),
        model=model,
        reasoning_effort=reasoning_effort,
        provider_name=provider_name,
        task_preview=prompt.strip(),
        title=title,
        directive_note=directive_note,
        batch_id=batch_id,
        role=role,
        parent_job_id=parent_job_id,
        conversation_id=conv_id,
        parent_conversation_id=parent_conv_id,
        root_conversation_id=root_conv_id,
        images=validated_images,
        worktree=worktree,
        sandbox=sandbox,
        env=env,
        tmp_dir=tmp_dir,
    )
    return json.dumps(handle, ensure_ascii=False, indent=2)


@mcp.tool()
async def codex_status(job_id: str, tail_events: int = 10) -> str:
    """Inspect compact live progress and final result of a Codex job by `job_id`."""
    return json.dumps(get_job_status(job_id, tail_events=tail_events), ensure_ascii=False, indent=2)


@mcp.tool()
async def codex_wait(job_id: str, timeout_sec: int = 120) -> str:
    """Wait up to `timeout_sec` (max 150s) for a background job to finish and wake immediately on completion."""
    return json.dumps(await wait_for_job(job_id, timeout_sec=timeout_sec), ensure_ascii=False, indent=2)


@mcp.tool()
async def codex_wait_any(
    job_ids: list[str], wait_mode: Literal["any", "all"] = "any", timeout_sec: int = 120
) -> str:
    """Wait for any or all background jobs to finish, up to 150 seconds."""
    return json.dumps(
        await wait_for_jobs(job_ids, wait_mode=wait_mode, timeout_sec=timeout_sec),
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def codex_cancel(job_id: str) -> str:
    """Terminate a running background Codex job by `job_id`."""
    return json.dumps(await cancel_job(job_id), ensure_ascii=False, indent=2)


@mcp.tool()
async def codex_list_jobs(
    limit: int = 10,
    conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    cwd_filter: str | None = None,
    scope: Literal["conversation", "workspace", "all"] | None = None,
) -> str:
    """List recent and active Codex worker jobs newest-first."""
    return json.dumps(
        {
            "jobs": list_jobs(
                limit=limit,
                cwd_filter=cwd_filter,
                conversation_id=_clean_conv_id(conversation_id),
                root_conversation_id=_clean_conv_id(root_conversation_id),
                scope=scope,
            )
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def codex_reply(
    thread_id: str,
    prompt: str,
    cwd: str,
    title: str | None = None,
    sandbox: Literal["read-only", "workspace-write"] = "workspace-write",
    reasoning_effort: str | None = None,
    model: str | None = None,
    provider_name: str | None = None,
    images: list[str] | None = None,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    timeout_sec: int = 150,
    ctx: Context | None = None,
) -> str:
    """Continue an existing Codex thread by `thread_id` with live MCP progress streaming."""
    conv_id, parent_conv_id, root_conv_id = _resolve_conversation_context(
        ctx,
        conversation_id=conversation_id,
        parent_conversation_id=parent_conversation_id,
        root_conversation_id=root_conversation_id,
    )
    inherited = lookup_thread_conversation(thread_id)
    if inherited.get("sandbox") == "read-only":
        sandbox = "read-only"
    if conv_id is None and root_conv_id is None:
        conv_id = inherited["conversation_id"]
        parent_conv_id = parent_conv_id or inherited["parent_conversation_id"]
        root_conv_id = inherited["root_conversation_id"]
    model, reasoning_effort, provider_name, _ = _resolve_execution_options(
        model, reasoning_effort, provider_name
    )
    work_dir = _validate_cwd(cwd)
    validated_images = _validate_images(images, work_dir)
    tmp_dir, env = _prepare_provider_env(provider_name)
    args, (full_prompt, directive_note) = _build_resume_command(
        thread_id, prompt, sandbox, reasoning_effort, model, images=validated_images
    )
    result = await execute_codex_job(
        tool="codex_reply",
        args=args,
        cwd=work_dir,
        stdin_text=full_prompt,
        timeout_sec=timeout_sec,
        include_git_status=(sandbox == "workspace-write"),
        model=model,
        reasoning_effort=reasoning_effort,
        provider_name=provider_name,
        task_preview=prompt.strip(),
        title=title or f"Follow-up: {prompt.strip()[:40]}",
        directive_note=directive_note,
        conversation_id=conv_id,
        parent_conversation_id=parent_conv_id,
        root_conversation_id=root_conv_id,
        images=validated_images,
        sandbox=sandbox,
        env=env,
        tmp_dir=tmp_dir,
        ctx=ctx,
    )
    return json.dumps(result, ensure_ascii=False, indent=2)


def _build_resume_command(
    thread_id: str,
    prompt: str,
    sandbox: str,
    reasoning_effort: str | None,
    model: str | None,
    images: list[str] | None = None,
) -> tuple[list[str], tuple[str, str]]:
    args = [
        "exec",
        "resume",
        "--json",
        "--skip-git-repo-check",
        *_common_codex_overrides(sandbox, reasoning_effort, model),
        *(f"--image={img}" for img in (images or [])),
        thread_id,
        "-",
    ]
    return args, _build_prompt_with_directive(
        f"[FOLLOW-UP]\n{prompt.strip()}", mode="edit" if sandbox == "workspace-write" else "readonly"
    )


@mcp.tool()
async def codex_reply_start(
    thread_id: str,
    prompt: str,
    cwd: str,
    title: str | None = None,
    sandbox: Literal["read-only", "workspace-write"] = "workspace-write",
    reasoning_effort: str | None = None,
    model: str | None = None,
    provider_name: str | None = None,
    images: list[str] | None = None,
    batch_id: str | None = None,
    role: str | None = None,
    parent_job_id: str | None = None,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    timeout_sec: int = 0,
    ctx: Context | None = None,
) -> str:
    """Start a background continuation of an existing Codex thread."""
    conv_id, parent_conv_id, root_conv_id = _resolve_conversation_context(
        ctx,
        conversation_id=conversation_id,
        parent_conversation_id=parent_conversation_id,
        root_conversation_id=root_conversation_id,
    )
    inherited = lookup_thread_conversation(thread_id)
    if inherited.get("sandbox") == "read-only":
        sandbox = "read-only"
    if conv_id is None and root_conv_id is None:
        conv_id = inherited["conversation_id"]
        parent_conv_id = parent_conv_id or inherited["parent_conversation_id"]
        root_conv_id = inherited["root_conversation_id"]
    model, reasoning_effort, provider_name, _ = _resolve_execution_options(
        model, reasoning_effort, provider_name
    )
    work_dir = _validate_cwd(cwd)
    validated_images = _validate_images(images, work_dir)
    tmp_dir, env = _prepare_provider_env(provider_name)
    args, (full_prompt, directive_note) = _build_resume_command(
        thread_id, prompt, sandbox, reasoning_effort, model, images=validated_images
    )
    handle = start_codex_background_job(
        tool="codex_reply_start",
        args=args,
        cwd=work_dir,
        stdin_text=full_prompt,
        timeout_sec=timeout_sec,
        include_git_status=(sandbox == "workspace-write"),
        model=model,
        reasoning_effort=reasoning_effort,
        provider_name=provider_name,
        task_preview=prompt.strip(),
        title=title or f"Follow-up: {prompt.strip()[:40]}",
        directive_note=directive_note,
        batch_id=batch_id,
        role=role,
        parent_job_id=parent_job_id,
        conversation_id=conv_id,
        parent_conversation_id=parent_conv_id,
        root_conversation_id=root_conv_id,
        images=validated_images,
        sandbox=sandbox,
        env=env,
        tmp_dir=tmp_dir,
    )
    return json.dumps(handle, ensure_ascii=False, indent=2)


async def _steer_job_impl(
    job_id: str,
    prompt: str,
    title: str | None = None,
    reasoning_effort: str | None = None,
    model: str | None = None,
    provider_name: str | None = None,
) -> dict[str, Any]:
    prior = runner.get_job_status(job_id, tail_events=1)
    if not prior.get("status"):
        raise ValueError(prior.get("error") or f"Unknown job_id: {job_id}")
    thread_id = _clean_conv_id(prior.get("thread_id"))
    if not thread_id:
        raise ValueError("Job has no thread_id yet")
    if prior["status"] == "running":
        cancelled = await runner.cancel_job(job_id)
        if isinstance(cancelled, dict) and not cancelled.get("ok"):
            return cancelled
    extra_conv: dict[str, Any] = {}
    for key in ("conversation_id", "parent_conversation_id", "root_conversation_id"):
        if prior.get(key) is not None:
            extra_conv[key] = prior.get(key)
    result = await codex_reply_start(
        thread_id=thread_id,
        prompt=prompt,
        cwd=prior.get("cwd") or str(Path.cwd()),
        title=title,
        sandbox="read-only" if prior.get("tool") == "codex_review" else prior.get("sandbox") or "workspace-write",
        reasoning_effort=(reasoning_effort if reasoning_effort is not None else prior.get("reasoning_effort")),
        model=model if model is not None else prior.get("model"),
        provider_name=provider_name if provider_name is not None else prior.get("provider_name"),
        batch_id=prior.get("batch_id"),
        role=prior.get("role"),
        parent_job_id=job_id,
        **extra_conv,
    )
    return json.loads(result)


@mcp.tool()
async def codex_steer(
    job_id: str,
    prompt: str,
    title: str | None = None,
    reasoning_effort: str | None = None,
    model: str | None = None,
    provider_name: str | None = None,
) -> str:
    """Cancel a running worker and continue its Codex thread with a new prompt."""
    result = await _steer_job_impl(
        job_id, prompt, title, reasoning_effort, model, provider_name
    )
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def codex_review(
    cwd: str,
    title: str | None = None,
    uncommitted: bool = True,
    base_branch: str | None = None,
    commit: str | None = None,
    prompt: str | None = None,
    reasoning_effort: str | None = None,
    model: str | None = None,
    provider_name: str | None = None,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    root_conversation_id: str | None = None,
    timeout_sec: int = 150,
    ctx: Context | None = None,
) -> str:
    """Run a read-only Codex code review on uncommitted changes, a branch diff, or a commit."""
    conv_id, parent_conv_id, root_conv_id = _resolve_conversation_context(
        ctx,
        conversation_id=conversation_id,
        parent_conversation_id=parent_conversation_id,
        root_conversation_id=root_conversation_id,
    )
    model, reasoning_effort, provider_name, _ = _resolve_execution_options(
        model, reasoning_effort, provider_name
    )
    work_dir = _validate_cwd(cwd)
    tmp_dir, env = _prepare_provider_env(provider_name)
    args = [
        "exec",
        "review",
        "--json",
        "--skip-git-repo-check",
        *_common_codex_overrides("read-only", reasoning_effort, model),
    ]
    stdin_text: str | None = None
    directive_note = ""
    if base_branch:
        args.extend(["--base", base_branch])
    elif commit:
        args.extend(["--commit", commit])
    elif uncommitted and not (prompt and prompt.strip()):
        args.append("--uncommitted")
    elif prompt and prompt.strip():
        stdin_text, directive_note = _build_prompt_with_directive(f"[REVIEW FOCUS]\n{prompt.strip()}", mode="review")
        args.append("-")
    else:
        args.append("--uncommitted")

    result = await execute_codex_job(
        tool="codex_review",
        sandbox="read-only",
        args=args,
        cwd=work_dir,
        stdin_text=stdin_text,
        timeout_sec=timeout_sec,
        include_git_status=False,
        model=model,
        reasoning_effort=reasoning_effort,
        provider_name=provider_name,
        task_preview=(prompt or "code review").strip(),
        title=title or "Code Review",
        directive_note=directive_note,
        conversation_id=conv_id,
        parent_conversation_id=parent_conv_id,
        root_conversation_id=root_conv_id,
        env=env,
        tmp_dir=tmp_dir,
        ctx=ctx,
    )
    return json.dumps(result, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")
