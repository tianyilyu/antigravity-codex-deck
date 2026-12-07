"""Offline unit tests for codex-worker MCP server, runner, and MCP App UI."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

MCP_DIR = Path(__file__).resolve().parents[1]
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import runner  # noqa: E402
import server  # noqa: E402


class _FakeStreamReader:
    def __init__(self, lines: list[bytes], delay: float = 0.0) -> None:
        self._lines = list(lines)
        self._delay = delay

    async def readline(self) -> bytes:
        if self._delay:
            await asyncio.sleep(self._delay)
        if not self._lines:
            return b""
        return self._lines.pop(0)

    async def read(self) -> bytes:
        return b"".join(self._lines)


class _FakeStdin:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class _FakeProcess:
    def __init__(
        self,
        stdout_lines: list[bytes],
        stderr_bytes: bytes = b"",
        returncode: int = 0,
        line_delay: float = 0.0,
        hang: bool = False,
    ) -> None:
        self.stdin = _FakeStdin()
        self.stdout = _FakeStreamReader(stdout_lines, delay=line_delay)
        self.stderr = _FakeStreamReader([stderr_bytes] if stderr_bytes else [])
        self.returncode: int | None = None
        self._final_rc = returncode
        self._done = asyncio.Event()
        if not hang:
            self._done.set()
        self.killed = False
        self.terminated = False

    async def wait(self) -> int:
        await self._done.wait()
        if self.returncode is None:
            self.returncode = self._final_rc
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._done.set()


class _FakeContext:
    def __init__(self) -> None:
        self.progress_calls: list[tuple[float, float | None, str | None]] = []

    async def report_progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        self.progress_calls.append((progress, total, message))


class CodexWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp_jobs = tempfile.TemporaryDirectory()
        self._tmp_defaults = tempfile.TemporaryDirectory()
        self._tmp_policy = tempfile.TemporaryDirectory()
        self._orig_jobs_dir = runner.JOBS_DIR
        self._orig_runner_defaults_file = runner.DEFAULTS_FILE
        self._orig_server_defaults_file = server.DEFAULTS_FILE
        self._orig_session_policy_file = runner.SESSION_POLICY_FILE
        runner.JOBS_DIR = Path(self._tmp_jobs.name)
        runner.DEFAULTS_FILE = Path(self._tmp_defaults.name) / "worker_defaults.json"
        runner.SESSION_POLICY_FILE = Path(self._tmp_policy.name) / "worker_session_policy.json"
        server.DEFAULTS_FILE = runner.DEFAULTS_FILE
        runner._JOBS.clear()
        runner._PROCS.clear()
        runner._TASKS.clear()
        runner._SUMMARY_CACHE.clear()
        runner._ROLLOUT_THREAD_CACHE.clear()
        runner._ROLLOUT_STEPS_CACHE.clear()
        runner._CANONICAL_WS_CACHE.clear()
        server._CAPABILITIES_CACHE["key"] = None
        server._CAPABILITIES_CACHE["payload"] = None

    def tearDown(self) -> None:
        runner.JOBS_DIR = self._orig_jobs_dir
        runner.DEFAULTS_FILE = self._orig_runner_defaults_file
        server.DEFAULTS_FILE = self._orig_server_defaults_file
        runner.SESSION_POLICY_FILE = self._orig_session_policy_file
        self._tmp_jobs.cleanup()
        self._tmp_defaults.cleanup()
        self._tmp_policy.cleanup()

    @staticmethod
    def _write_rollout(sessions: Path, thread_id: str, events: list[dict[str, object]]) -> Path:
        rollout = sessions / "2026" / "12" / "04" / f"rollout-2026-12-04-{thread_id}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        return rollout

    def _create_job(
        self,
        *,
        cwd: str = "/tmp",
        started_at: float | None = None,
        status: str = "completed",
        title: str = "Session",
        pinned: bool = False,
        archived: bool = False,
        batch_id: str | None = None,
        role: str | None = None,
        orphaned: bool = False,
    ) -> dict[str, object]:
        job = runner._new_job_record(
            "codex_start", Path(cwd), None, None, None, title=title, batch_id=batch_id, role=role
        )
        job["status"] = status
        job["started_at"] = started_at if started_at is not None else runner.time.time()
        job["finished_at"] = None if status == "running" else runner.time.time()
        job["pinned"] = pinned
        job["archived"] = archived
        runner._persist_job(job)
        if orphaned:
            runner._JOBS.pop(str(job["job_id"]))
        return job

    @staticmethod
    def _file_change_event(changes: dict[str, dict[str, str]]) -> dict[str, object]:
        return {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "item": {"type": "FileChange", "changes": changes},
            },
        }

    @staticmethod
    def _rollout_changes() -> list[dict[str, object]]:
        return [
            CodexWorkerTests._file_change_event(
                {"new.txt": {"type": "add", "content": "one\ntwo\n"}}
            ),
            CodexWorkerTests._file_change_event(
                {
                    "edit.txt": {
                        "type": "update",
                        "unified_diff": "@@ -1,2 +1,3 @@ first\n-old\n+new1\n+new2",
                    }
                }
            ),
            CodexWorkerTests._file_change_event(
                {
                    "edit.txt": {
                        "type": "update",
                        "unified_diff": "@@ -8 +9 @@ second\n-before\n+after",
                    }
                }
            ),
            CodexWorkerTests._file_change_event(
                {"gone.txt": {"type": "delete", "content": "old1\nold2\n"}}
            ),
        ]

    async def test_tools_resources_and_mcp_app_metadata(self) -> None:
        tools = {t.name: t for t in await server.mcp.list_tools()}
        expected = {
            "codex_capabilities",
            "codex_get_defaults",
            "codex_set_defaults",
            "codex_run",
            "codex_start",
            "codex_status",
            "codex_wait",
            "codex_wait_any",
            "codex_cancel",
            "codex_list_jobs",
            "codex_reply",
            "codex_reply_start",
            "codex_steer",
            "codex_review",
            "codex_monitor",
            "codex_monitor_snapshot",
            "codex_app_cancel",
            "codex_app_manage_sessions",
            "codex_app_steer",
        }
        self.assertEqual(set(tools.keys()), expected)
        for tool in tools.values():
            props = tool.input_schema.get("properties", {})
            self.assertNotIn("ctx", props, f"ctx leaked into {tool.name} schema")

        self.assertEqual(
            tools["codex_start"].input_schema["properties"]["timeout_sec"]["default"],
            0,
        )
        self.assertIn("title", tools["codex_start"].input_schema["properties"])

        mon = tools["codex_monitor"]
        self.assertEqual(mon.meta["ui"]["resourceUri"], server.MONITOR_APP_URI)
        entrypoints = mon.meta["com.google.antigravity/ui"]["entrypoints"]
        self.assertEqual([e["type"] for e in entrypoints], ["aux_pane", "global"])

        self.assertEqual(tools["codex_monitor_snapshot"].meta["ui"]["visibility"], ["app"])
        self.assertFalse(tools["codex_monitor_snapshot"].input_schema["properties"]["follow_host"]["default"])
        self.assertEqual(tools["codex_app_cancel"].meta["ui"]["visibility"], ["app"])
        self.assertEqual(tools["codex_app_manage_sessions"].meta["ui"]["visibility"], ["app"])
        self.assertEqual(tools["codex_app_steer"].meta["ui"]["visibility"], ["app"])
        self.assertEqual(tools["codex_get_defaults"].meta["ui"]["visibility"], ["app"])
        self.assertEqual(tools["codex_set_defaults"].meta["ui"]["visibility"], ["app"])

        resources = await server.mcp.list_resources()
        self.assertEqual(len(resources), 1)
        self.assertEqual(str(resources[0].uri), server.MONITOR_APP_URI)
        self.assertEqual(resources[0].mime_type, "text/html;profile=mcp-app")

        html = server.monitor_html()
        self.assertIn("<script type=\"module\">", html)
        self.assertNotIn("<script src=\"http", html)
        self.assertLess(len(html.encode("utf-8")), 10 * 1024 * 1024)

    def test_extract_catalog_models_both_casings(self) -> None:
        raw = {
            "models": [
                {
                    "slug": "gpt-6.1-sol",
                    "display_name": "gpt-6.1-sol",
                    "default_reasoning_level": "low",
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "max"}],
                    "context_window": 272000,
                },
                {
                    "model": "gpt-5.4",
                    "displayName": "GPT 5.4",
                    "defaultReasoningLevel": "medium",
                    "reasoningLevels": ["low", "high", "xhigh"],
                    "contextWindow": 1050000,
                },
            ]
        }
        parsed = server._extract_catalog_models(raw)
        self.assertEqual(parsed[0]["slug"], "gpt-6.1-sol")
        self.assertEqual(parsed[0]["supported_reasoning_levels"], ["low", "max"])
        self.assertEqual(parsed[1]["slug"], "gpt-5.4")
        self.assertEqual(parsed[1]["supported_reasoning_levels"], ["low", "high", "xhigh"])

    def test_execution_option_policy_modes(self) -> None:
        server.DEFAULTS_FILE.write_text(
            json.dumps(
                {
                    "policy_mode": "auto",
                    "model": "default-model",
                    "reasoning_effort": "high",
                    "provider_name": "default-provider",
                }
            ),
            encoding="utf-8",
        )
        caller = ("caller-model", None, "  ")
        resolved = server._resolve_execution_options(*caller)
        self.assertEqual(resolved[:3], caller)

        defaults = json.loads(server.DEFAULTS_FILE.read_text(encoding="utf-8"))
        defaults["policy_mode"] = "fallback"
        server.DEFAULTS_FILE.write_text(json.dumps(defaults), encoding="utf-8")
        resolved = server._resolve_execution_options(*caller)
        self.assertEqual(resolved[:3], ("caller-model", "high", "default-provider"))

        defaults["policy_mode"] = "strict"
        server.DEFAULTS_FILE.write_text(json.dumps(defaults), encoding="utf-8")
        resolved = server._resolve_execution_options(*caller)
        self.assertEqual(resolved[:3], ("default-model", "high", "default-provider"))

    async def test_set_defaults_persists_securely_and_returns_app_metadata(self) -> None:
        result = await server.codex_set_defaults(
            policy_mode="fallback", model=" gpt-test ", reasoning_effort=" max ", provider_name=" alt "
        )
        self.assertEqual(
            json.loads(server.DEFAULTS_FILE.read_text(encoding="utf-8")),
            {
                "policy_mode": "fallback",
                "model": "gpt-test",
                "reasoning_effort": "max",
                "provider_name": "alt",
            },
        )
        self.assertEqual(server.DEFAULTS_FILE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(server.DEFAULTS_FILE.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(result.structured_content["defaults"]["policy_mode"], "fallback")
        self.assertIn("capabilities", result.structured_content)
        self.assertIn("session_policy", result.structured_content)

    def test_collect_capabilities_without_cc_switch(self) -> None:
        with tempfile.TemporaryDirectory() as codex_home:
            with (
                mock.patch.object(server, "CODEX_HOME_DIR", Path(codex_home)),
                mock.patch.object(server, "CC_SWITCH_DB", Path(codex_home) / "missing.db"),
                mock.patch.dict("os.environ", {"OPENAI_API_KEY": ""}),
            ):
                capabilities = server._collect_capabilities()
        self.assertFalse(capabilities["cc_switch_installed"])
        self.assertEqual(capabilities["cc_switch_providers"], [])
        self.assertFalse(capabilities["auth_configured"])
        self.assertEqual(capabilities["available_efforts"], ["low", "medium", "high", "xhigh", "max"])
        self.assertIn("worker_defaults", capabilities)

        plugin_root = Path(__file__).resolve().parents[2]
        mcp_cfg = json.loads((plugin_root / "mcp_config.json").read_text(encoding="utf-8"))
        srv = mcp_cfg["mcpServers"]["codex-worker"]
        self.assertNotIn("${PLUGIN_ROOT}", srv["command"])
        self.assertEqual(srv["command"], "/bin/sh")
        self.assertEqual(srv["args"], ["${PLUGIN_ROOT}/scripts/run_server.sh"])
        self.assertTrue((plugin_root / "scripts/run_server.sh").is_file())

    def test_summarize_codex_event_filters_deprecation_noise(self) -> None:
        self.assertIsNone(
            runner.summarize_codex_event(
                {"type": "error", "message": "`[features].multi_agent` is deprecated."}
            )
        )
        self.assertEqual(
            runner.summarize_codex_event({"type": "thread.started", "thread_id": "abc-123"}),
            ("thread.started", "Session started: abc-123"),
        )
        self.assertEqual(
            runner.summarize_codex_event(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "command": "pytest -q",
                        "aggregated_output": "1 passed",
                        "exit_code": 0,
                    },
                }
            ),
            ("command.completed", "pytest -q (exit=0)"),
        )
        extracted = runner._extract_event_details(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": "pytest -q",
                    "aggregated_output": "line1\n1 passed in 0.1s",
                    "exit_code": 0,
                },
            }
        )
        assert extracted is not None
        self.assertIn("1 passed in 0.1s", extracted[2])

    async def test_execute_codex_job_streams_rich_traces_and_md_log(self) -> None:
        long_output = "COMMAND_OUTPUT_MARKER " + ("x" * 350)
        lines = [
            b'{"type":"thread.started","thread_id":"thr-1"}\n',
            b'{"type":"turn.started"}\n',
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "command": "python3 -V",
                        "aggregated_output": long_output,
                        "exit_code": 0,
                    },
                }
            ).encode()
            + b"\n",
            b'{"type":"item.completed","item":{"type":"file_change","changes":[{"path":"demo.py","kind":"update"}]}}\n',
            b'{"type":"item.completed","item":{"type":"agent_message","text":"DONE_OK"}}\n',
            b'{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}\n',
        ]
        fake_proc = _FakeProcess(lines)
        ctx = _FakeContext()

        with (
            mock.patch.object(runner, "CODEX_BIN", "/bin/sh"),
            mock.patch("asyncio.create_subprocess_exec", return_value=fake_proc),
            mock.patch.object(runner, "_collect_git_details", return_value=(None, [], "")),
        ):
            res = await runner.execute_codex_job(
                tool="codex_run",
                args=["exec", "--json"],
                cwd=Path("/tmp"),
                stdin_text="hello",
                timeout_sec=30,
                include_git_status=True,
                model="gpt-6.1-sol",
                reasoning_effort="max",
                provider_name=None,
                task_preview="Verify rich trace",
                ctx=ctx,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["thread_id"], "thr-1")
        self.assertEqual(res["summary"], "DONE_OK")
        self.assertGreaterEqual(len(ctx.progress_calls), 4)
        self.assertTrue(Path(res["log_file"]).is_file())
        self.assertTrue(Path(res["md_log_file"]).is_file())
        md_text = Path(res["md_log_file"]).read_text(encoding="utf-8")
        self.assertIn("COMMAND_OUTPUT_MARKER", md_text)
        self.assertIn("Verify rich trace", md_text)

        compact = runner.get_job_status(res["job_id"])
        self.assertNotIn("full_events", compact)
        self.assertNotIn("diff_preview", compact)

        monitor_snap = runner.get_monitor_snapshot(res["job_id"])
        full_events = monitor_snap["selected_job"]["full_events"]
        self.assertTrue(any("COMMAND_OUTPUT_MARKER" in ev["detail"] for ev in full_events))
        self.assertEqual(monitor_snap["selected_job"]["changed_files"][0]["path"], "demo.py")

    async def test_background_job_start_status_and_cleanup(self) -> None:
        lines = [
            b'{"type":"thread.started","thread_id":"thr-bg"}\n',
            b'{"type":"item.completed","item":{"type":"agent_message","text":"BG_DONE"}}\n',
            b'{"type":"turn.completed","usage":{"input_tokens":20,"output_tokens":8}}\n',
        ]
        fake_proc = _FakeProcess(lines, line_delay=0.01)
        fake_tmp = mock.MagicMock()

        with (
            mock.patch.object(runner, "CODEX_BIN", "/bin/sh"),
            mock.patch("asyncio.create_subprocess_exec", return_value=fake_proc),
            mock.patch.object(runner, "_collect_git_details", return_value=(None, [], "")),
        ):
            handle = runner.start_codex_background_job(
                tool="codex_start",
                args=["exec", "--json"],
                cwd=Path("/tmp"),
                stdin_text="bg task",
                timeout_sec=0,
                include_git_status=False,
                model="gpt-6.1-sol",
                reasoning_effort="max",
                provider_name="alt",
                batch_id="background-batch",
                role="worker",
                parent_job_id="abcdef012345",
                worktree=True,
                sandbox="read-only",
                task_preview="Long background prompt",
                title="BG Refactor Job",
                directive_note="directive",
                tmp_dir=fake_tmp,
            )
            self.assertEqual(handle["status"], "running")
            self.assertEqual(handle["title"], "BG Refactor Job")
            for _ in range(50):
                snap = runner.get_job_status(handle["job_id"])
                if snap["status"] != "running":
                    break
                await asyncio.sleep(0.02)

        self.assertEqual(snap["status"], "completed")
        self.assertEqual(snap["summary"], "BG_DONE")
        self.assertEqual(snap["batch_id"], "background-batch")
        self.assertEqual(snap["role"], "worker")
        self.assertEqual(snap["parent_job_id"], "abcdef012345")
        self.assertTrue(snap["worktree"])
        self.assertEqual(snap["sandbox"], "read-only")
        fake_tmp.cleanup.assert_called_once()
        listed = runner.list_jobs(limit=5)
        self.assertEqual(listed[0]["job_id"], handle["job_id"])

    async def test_cancel_and_timeout_paths(self) -> None:
        hanging_proc = _FakeProcess([], hang=True)
        fake_tmp = mock.MagicMock()
        with (
            mock.patch.object(runner, "CODEX_BIN", "/bin/sh"),
            mock.patch("asyncio.create_subprocess_exec", return_value=hanging_proc),
        ):
            handle = runner.start_codex_background_job(
                tool="codex_start",
                args=["exec"],
                cwd=Path("/tmp"),
                stdin_text="slow",
                timeout_sec=30,
                include_git_status=False,
                model=None,
                reasoning_effort=None,
                provider_name=None,
                tmp_dir=fake_tmp,
            )
            await asyncio.sleep(0.03)
            cancelled = await runner.cancel_job(handle["job_id"])

        self.assertEqual(cancelled["status"], "cancelled")
        fake_tmp.cleanup.assert_called_once()

        timeout_proc = _FakeProcess([], hang=True)
        with (
            mock.patch.object(runner, "CODEX_BIN", "/bin/sh"),
            mock.patch("asyncio.create_subprocess_exec", return_value=timeout_proc),
            mock.patch.object(runner, "_collect_git_details", return_value=(None, [], "")),
        ):
            res = await runner.execute_codex_job(
                tool="codex_run",
                args=["exec"],
                cwd=Path("/tmp"),
                stdin_text="slow",
                timeout_sec=0.05,  # type: ignore[arg-type]
                include_git_status=False,
                model=None,
                reasoning_effort=None,
                provider_name=None,
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "timed_out")
        self.assertTrue(timeout_proc.killed)

    async def test_path_traversal_and_git_status_leading_space(self) -> None:
        self.assertIsNone(runner._load_job_record("../etc/passwd"))
        self.assertIsNone(runner._load_job_record("/tmp/evil"))
        bad = runner.get_job_status("../../secret")
        self.assertFalse(bad["ok"])

        with tempfile.TemporaryDirectory() as outer_dir:
            outside_secret = Path(outer_dir) / "outside_secret.txt"
            outside_secret.write_text("TOP_SECRET_OUTSIDE_CWD\n", encoding="utf-8")
            repo_path = Path(outer_dir) / "repo"
            repo_path.mkdir()
            (repo_path / ".git").mkdir()
            (repo_path / "new.txt").write_text("hello\nworld\n", encoding="utf-8")
            (repo_path / "escape_link.txt").symlink_to(outside_secret)
            with mock.patch.object(
                runner,
                "_run_git",
                side_effect=[
                    (0, str(repo_path)),
                    (0, " M demo.py\n?? new.txt\n?? escape_link.txt"),
                    (0, "3\t1\tdemo.py"),
                    (0, ""),
                    (0, "1 file changed"),
                    (0, "diff --git a/demo.py b/demo.py\n@@ -10,1 +10,3 @@ def foo():\n-old\n+new1\n+new2\n+new3"),
                    (0, ""),
                ],
            ):
                stat, files, diff = await runner._collect_git_details(repo_path)
            self.assertIn("M demo.py", stat or "")
            self.assertEqual([f["path"] for f in files], ["demo.py", "new.txt"])
            self.assertEqual(files[0]["added"], 3)
            self.assertEqual(files[0]["removed"], 1)
            self.assertEqual(files[0]["hunks"][0]["start_line"], 10)
            self.assertIn("+new1", files[0]["patch"])
            self.assertEqual(files[1]["added"], 2)
            self.assertIn("+hello", files[1]["patch"])
            self.assertNotIn("escape_link.txt", [item["path"] for item in files])
            self.assertNotIn("TOP_SECRET_OUTSIDE_CWD", json.dumps(files))
            self.assertIn("1 file changed", diff)

    async def test_rollout_enrichment_during_execution_in_non_git_workspace(self) -> None:
        thread_id = "thread_12345678"
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as codex_home:
            cwd = Path(workspace)
            sessions = Path(codex_home) / "sessions"
            rollout = self._write_rollout(sessions, thread_id, self._rollout_changes())
            fake_proc = _FakeProcess(
                [
                    json.dumps({"type": "thread.started", "thread_id": thread_id}).encode() + b"\n",
                    b'{"type":"item.completed","item":{"type":"agent_message","text":"DONE"}}\n',
                ]
            )
            fake_tmp = mock.MagicMock()
            fake_tmp.cleanup.side_effect = rollout.unlink
            with (
                mock.patch.object(runner, "CODEX_BIN", "/bin/sh"),
                mock.patch("asyncio.create_subprocess_exec", return_value=fake_proc),
                mock.patch.object(runner, "_collect_git_details", return_value=(None, [], "")),
            ):
                result = await runner.execute_codex_job(
                    tool="codex_run",
                    args=["exec", "--json"],
                    cwd=cwd,
                    stdin_text=None,
                    timeout_sec=30,
                    include_git_status=True,
                    model=None,
                    reasoning_effort=None,
                    provider_name=None,
                    env={"CODEX_HOME": codex_home},
                    tmp_dir=fake_tmp,
                )

            files = {item["path"]: item for item in result["changed_files"]}
            self.assertEqual(set(files), {"new.txt", "edit.txt", "gone.txt"})
            self.assertEqual((files["new.txt"]["added"], files["new.txt"]["removed"]), (2, 0))
            self.assertIn("+one", files["new.txt"]["patch"])
            self.assertEqual((files["edit.txt"]["added"], files["edit.txt"]["removed"]), (3, 2))
            self.assertEqual(len(files["edit.txt"]["hunks"]), 2)
            self.assertIn("second", files["edit.txt"]["patch"])
            self.assertEqual((files["gone.txt"]["added"], files["gone.txt"]["removed"]), (0, 2))
            self.assertIn("-old2", files["gone.txt"]["patch"])
            self.assertTrue(all(len(item["patch"]) <= runner.MAX_FILE_PATCH_CHARS for item in files.values()))
            fake_tmp.cleanup.assert_called_once()

    async def test_monitor_snapshot_retroactively_enriches_legacy_job(self) -> None:
        thread_id = "thread_legacy123"
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as sessions_dir:
            cwd = Path(workspace)
            sessions = Path(sessions_dir)
            self._write_rollout(sessions, thread_id, self._rollout_changes())
            job = runner._new_job_record("codex_run", cwd, None, None, None)
            job["thread_id"] = thread_id
            job["status"] = "completed"
            job["changed_files"] = [{"status": "M", "path": "edit.txt"}]
            runner._persist_job(job)
            with mock.patch.object(runner, "CODEX_SESSIONS_DIR", sessions):
                snapshot = runner.get_monitor_snapshot(job["job_id"])

            selected = snapshot["selected_job"]
            files = {item["path"]: item for item in selected["changed_files"]}
            self.assertEqual(set(files), {"new.txt", "edit.txt", "gone.txt"})
            self.assertEqual(files["edit.txt"]["added"], 3)
            self.assertIn("patch", files["edit.txt"])
            self.assertNotIn("patch", runner._JOBS[job["job_id"]]["changed_files"][0])
            status = runner.get_job_status(job["job_id"])
            self.assertTrue(all("patch" not in item for item in status["changed_files"]))

    async def test_rollout_enrichment_rejects_invalid_thread_and_external_symlinks(self) -> None:
        thread_id = "thread_safe123"
        with (
            tempfile.TemporaryDirectory() as workspace,
            tempfile.TemporaryDirectory() as sessions_dir,
            tempfile.TemporaryDirectory() as outside,
        ):
            cwd = Path(workspace)
            sessions = Path(sessions_dir)
            outside_file = Path(outside) / f"rollout-{thread_id}.jsonl"
            outside_file.write_text(
                json.dumps(self._file_change_event({"secret.txt": {"type": "add", "content": "secret"}})),
                encoding="utf-8",
            )
            symlink = sessions / "rollout-2026-12-04-thread_safe123.jsonl"
            symlink.parent.mkdir(parents=True, exist_ok=True)
            symlink.symlink_to(outside_file)
            self.assertEqual(runner._collect_rollout_file_diffs(thread_id, sessions, cwd), [])

            symlink.unlink()
            link = cwd / "outside.txt"
            link.symlink_to(Path(outside) / "outside.txt")
            valid_rollout = self._write_rollout(
                sessions,
                thread_id,
                [self._file_change_event({"outside.txt": {"type": "add", "content": "private"}})],
            )
            job = {"thread_id": "../invalid", "cwd": str(cwd), "changed_files": []}
            runner._enrich_changed_files_from_rollout(job, sessions)
            self.assertEqual(job["changed_files"], [])
            self.assertEqual(runner._collect_rollout_file_diffs(thread_id, sessions, cwd), [])
            self.assertTrue(valid_rollout.is_file())

    async def test_git_details_from_subdirectory_use_parent_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir) / "repo"
            cwd = root / "sub"
            cwd.mkdir(parents=True)

            calls: list[tuple[str, ...]] = []

            async def fake_run_git(_cwd: Path, *args: str) -> tuple[int, str]:
                calls.append(args)
                if args == ("rev-parse", "--show-toplevel"):
                    return 0, str(root)
                if args[:2] == ("status", "--short"):
                    return 0, " M edited.txt\n M ../outside.txt"
                if "--numstat" in args and "--cached" not in args:
                    return 0, "2\t1\tsub/edited.txt"
                if "--numstat" in args:
                    return 0, ""
                if "--stat" in args:
                    return 0, " 1 file changed"
                if "--no-color" in args and "--cached" not in args:
                    return 0, (
                        "diff --git a/sub/edited.txt b/sub/edited.txt\n"
                        "@@ -1 +1,2 @@ change\n-old\n+new\n+extra"
                    )
                return 0, ""

            with mock.patch.object(runner, "_run_git", side_effect=fake_run_git):
                status, files, diff = await runner._collect_git_details(cwd)
                short_status = await runner.git_status_short(cwd)

            self.assertIn("M edited.txt", status or "")
            self.assertEqual([item["path"] for item in files], ["edited.txt"])
            self.assertEqual((files[0]["added"], files[0]["removed"]), (2, 1))
            self.assertIn("+extra", files[0]["patch"])
            self.assertIn("1 file changed", diff)
            self.assertIn("edited.txt", short_status or "")
            self.assertNotIn("outside.txt", short_status or "")
            scoped_calls = [args for args in calls if args[0] != "rev-parse"]
            self.assertTrue(all(args[-2:] == ("--", ".") for args in scoped_calls))

    async def test_wait_for_job_wakes_on_completion(self) -> None:
        lines = [
            b'{"type":"thread.started","thread_id":"thr-wait"}\n',
            b'{"type":"item.completed","item":{"type":"agent_message","text":"WAIT_OK"}}\n',
            b'{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":2}}\n',
        ]
        fake_proc = _FakeProcess(lines, line_delay=0.02)
        with (
            mock.patch.object(runner, "CODEX_BIN", "/bin/sh"),
            mock.patch("asyncio.create_subprocess_exec", return_value=fake_proc),
            mock.patch.object(runner, "_collect_git_details", return_value=(None, [], "")),
        ):
            handle = runner.start_codex_background_job(
                tool="codex_start",
                args=["exec", "--json"],
                cwd=Path("/tmp"),
                stdin_text="wait test",
                timeout_sec=0,
                include_git_status=False,
                model="gpt-6.1-sol",
                reasoning_effort="max",
                provider_name=None,
            )
            waited = await runner.wait_for_job(handle["job_id"], timeout_sec=10)
        self.assertEqual(waited["status"], "completed")
        self.assertEqual(waited["summary"], "WAIT_OK")

    async def test_wait_for_jobs_any_returns_when_first_finishes(self) -> None:
        jobs = [
            runner._new_job_record("codex_start", Path("/tmp"), None, None, None)
            for _ in range(2)
        ]
        gates = [asyncio.Event(), asyncio.Event()]

        async def worker(job: dict[str, object], gate: asyncio.Event) -> None:
            await gate.wait()
            job["status"] = "completed"
            job["finished_at"] = runner.time.time()

        tasks = [asyncio.create_task(worker(job, gate)) for job, gate in zip(jobs, gates)]
        for job, task in zip(jobs, tasks):
            runner._TASKS[job["job_id"]] = task  # type: ignore[index]
        waiter = asyncio.create_task(
            runner.wait_for_jobs(
                [jobs[0]["job_id"], jobs[0]["job_id"], jobs[1]["job_id"]], "any", 5  # type: ignore[list-item]
            )
        )
        await asyncio.sleep(0.01)
        gates[0].set()
        result = await asyncio.wait_for(waiter, timeout=0.5)

        self.assertEqual(result["completed_job_ids"], [jobs[0]["job_id"]])
        self.assertEqual(result["running_job_ids"], [jobs[1]["job_id"]])
        self.assertEqual([job["job_id"] for job in result["jobs"]], [job["job_id"] for job in jobs])
        gates[1].set()
        await asyncio.gather(*tasks)

    async def test_wait_for_jobs_all_waits_for_every_task(self) -> None:
        jobs = [
            runner._new_job_record("codex_start", Path("/tmp"), None, None, None)
            for _ in range(2)
        ]
        gates = [asyncio.Event(), asyncio.Event()]

        async def worker(job: dict[str, object], gate: asyncio.Event) -> None:
            await gate.wait()
            job["status"] = "completed"
            job["finished_at"] = runner.time.time()

        tasks = [asyncio.create_task(worker(job, gate)) for job, gate in zip(jobs, gates)]
        for job, task in zip(jobs, tasks):
            runner._TASKS[job["job_id"]] = task  # type: ignore[index]
        waiter = asyncio.create_task(
            runner.wait_for_jobs([jobs[0]["job_id"], jobs[1]["job_id"]], "all", 5)  # type: ignore[list-item]
        )
        await asyncio.sleep(0.01)
        gates[0].set()
        await asyncio.sleep(0.02)
        self.assertFalse(waiter.done())
        gates[1].set()
        result = await asyncio.wait_for(waiter, timeout=0.5)

        self.assertCountEqual(result["completed_job_ids"], [job["job_id"] for job in jobs])
        self.assertEqual(result["running_job_ids"], [])

    async def test_reply_start_builds_resume_job_with_lineage(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            fake_tmp = mock.MagicMock()
            handle = {"ok": True, "job_id": "0123456789ab", "status": "running"}
            with (
                mock.patch.object(server, "_prepare_provider_env", return_value=(fake_tmp, {"CODEX_HOME": "/tmp/codex"})),
                mock.patch.object(server, "start_codex_background_job", return_value=handle) as start,
            ):
                result = json.loads(
                    await server.codex_reply_start(
                        thread_id="thread_resume123",
                        prompt="continue the batch",
                        cwd=workspace,
                        batch_id="batch-1",
                        role="implementer",
                        parent_job_id="abcdef012345",
                    )
                )

        self.assertEqual(result, handle)
        kwargs = start.call_args.kwargs
        self.assertEqual(kwargs["tool"], "codex_reply_start")
        self.assertEqual(kwargs["args"][1:3], ["resume", "--json"])
        self.assertEqual(kwargs["args"][-2:], ["thread_resume123", "-"])
        self.assertIn("[FOLLOW-UP]\ncontinue the batch", kwargs["stdin_text"])
        self.assertEqual(kwargs["timeout_sec"], 0)
        self.assertEqual(kwargs["batch_id"], "batch-1")
        self.assertEqual(kwargs["role"], "implementer")
        self.assertEqual(kwargs["parent_job_id"], "abcdef012345")
        self.assertEqual(kwargs["sandbox"], "workspace-write")

    async def test_steer_cancels_and_inherits_prior_job_fields(self) -> None:
        running = {
            "status": "running",
            "thread_id": "thread_steer123",
            "cwd": "/tmp/workspace",
            "batch_id": "batch-7",
            "role": "reviewer",
            "sandbox": "read-only",
            "model": "model-old",
            "reasoning_effort": "high",
            "provider_name": "provider-old",
        }
        completed = {**running, "status": "cancelled"}
        start_result = {"ok": True, "job_id": "fedcba987654", "status": "running"}
        with (
            mock.patch.object(server.runner, "get_job_status", side_effect=[running, completed]),
            mock.patch.object(server.runner, "cancel_job", new=mock.AsyncMock()) as cancel,
            mock.patch.object(server, "codex_reply_start", new=mock.AsyncMock(return_value=json.dumps(start_result))) as reply,
        ):
            result = await server._steer_job_impl("abcdef012345", "new direction")

        self.assertEqual(result, start_result)
        cancel.assert_awaited_once_with("abcdef012345")
        reply.assert_awaited_once_with(
            thread_id="thread_steer123",
            prompt="new direction",
            cwd="/tmp/workspace",
            title=None,
            sandbox="read-only",
            reasoning_effort="high",
            model="model-old",
            provider_name="provider-old",
            batch_id="batch-7",
            role="reviewer",
            parent_job_id="abcdef012345",
        )

    async def test_steer_reports_missing_thread_id(self) -> None:
        with mock.patch.object(
            server.runner, "get_job_status", return_value={"status": "completed", "thread_id": None}
        ):
            with self.assertRaisesRegex(ValueError, "Job has no thread_id yet"):
                await server._steer_job_impl("abcdef012345", "continue")

    async def test_codex_steer_wrapper_serializes_result(self) -> None:
        result = {"job_id": "fedcba987654", "status": "running"}
        with mock.patch.object(server, "_steer_job_impl", new=mock.AsyncMock(return_value=result)) as steer:
            serialized = await server.codex_steer(
                "abcdef012345", "continue", title="Follow-up", model="model-new"
            )
        self.assertEqual(json.loads(serialized), result)
        steer.assert_awaited_once_with(
            "abcdef012345", "continue", "Follow-up", None, "model-new", None
        )

    async def test_codex_wait_any_tool_returns_barrier_result(self) -> None:
        result = {"ok": True, "wait_mode": "any", "completed_job_ids": ["abcdef012345"]}
        with mock.patch.object(server, "wait_for_jobs", new=mock.AsyncMock(return_value=result)) as wait:
            serialized = await server.codex_wait_any(["abcdef012345"], wait_mode="any", timeout_sec=9)
        self.assertEqual(json.loads(serialized), result)
        wait.assert_awaited_once_with(["abcdef012345"], wait_mode="any", timeout_sec=9)

    async def test_app_steer_returns_new_job_monitor_snapshot(self) -> None:
        snapshot = {"selected_job_id": "fedcba987654", "selected_job": {"job_id": "fedcba987654"}}
        with (
            mock.patch.object(server, "_steer_job_impl", new=mock.AsyncMock(return_value={"job_id": "fedcba987654"})),
            mock.patch.object(server, "get_monitor_snapshot", return_value=snapshot) as get_snapshot,
            mock.patch.object(server, "_with_app_metadata", side_effect=lambda value: value),
        ):
            result = await server.codex_app_steer("abcdef012345", "steer from app")

        get_snapshot.assert_called_once_with(job_id="fedcba987654")
        self.assertEqual(result.structured_content, snapshot)

    async def test_subagent_rollout_tree_and_child_diffs_in_non_git_workspace(self) -> None:
        root_thread = "thread_root123"
        child_thread = "thread_child123"
        linked_thread = "thread_link123"
        with (
            tempfile.TemporaryDirectory() as workspace,
            tempfile.TemporaryDirectory() as sessions_dir,
            tempfile.TemporaryDirectory() as outside_dir,
        ):
            cwd = Path(workspace)
            sessions = Path(sessions_dir)
            root_events = [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "spawn_agent",
                        "arguments": json.dumps({"task_name": "inspect module"}),
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "type": "SubAgentActivity",
                            "agent_thread_id": child_thread,
                            "status": "completed",
                            "model": "child-model",
                            "reasoning_effort": "medium",
                            "summary": "child finished",
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "SubAgentActivity", "agent_thread_id": "../bad"},
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "SubAgentActivity", "agent_thread_id": linked_thread},
                    },
                },
            ]
            child_events = [
                self._file_change_event(
                    {"shared.py": {"type": "update", "unified_diff": "@@ -1 +1 @@\n-old\n+new"}}
                ),
                self._file_change_event({"child.txt": {"type": "add", "content": "one\ntwo\n"}}),
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "agent_message", "text": "CHILD SUMMARY"},
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "SubAgentActivity", "agent_thread_id": root_thread},
                    },
                },
            ]
            self._write_rollout(sessions, root_thread, root_events)
            self._write_rollout(sessions, child_thread, child_events)
            outside_rollout = Path(outside_dir) / f"rollout-{linked_thread}.jsonl"
            outside_rollout.write_text(
                json.dumps(self._file_change_event({"secret.txt": {"type": "add", "content": "secret"}})),
                encoding="utf-8",
            )
            symlink = sessions / "2026" / "12" / "04" / f"rollout-{linked_thread}.jsonl"
            symlink.symlink_to(outside_rollout)

            job = runner._new_job_record("codex_start", cwd, "parent-model", "high", None)
            job["thread_id"] = root_thread
            job["status"] = "completed"
            runner._persist_job(job)
            with mock.patch.object(runner, "CODEX_SESSIONS_DIR", sessions):
                selected = runner.get_monitor_snapshot(job["job_id"])["selected_job"]

            files = {item["path"]: item for item in selected["changed_files"]}
            self.assertEqual(files["shared.py"]["added"], 1)
            self.assertEqual(files["shared.py"]["removed"], 1)
            self.assertIn("+new", files["shared.py"]["patch"])
            self.assertEqual(files["child.txt"]["added"], 2)
            self.assertNotIn("secret.txt", files)
            self.assertEqual(len(selected["subagents"]), 1)
            child = selected["subagents"][0]
            self.assertEqual(child["thread_id"], child_thread)
            self.assertEqual(child["task_name"], "inspect module")
            self.assertEqual(child["model"], "child-model")
            self.assertEqual(child["reasoning_effort"], "medium")
            self.assertEqual(child["status"], "completed")
            self.assertGreaterEqual(child["step_count"], 1)
            self.assertEqual(child["summary"], "child finished")
            self.assertLessEqual(len(child["recent_steps"]), 15)
            self.assertNotIn("subagents", runner.get_job_status(job["job_id"]))

    async def test_list_jobs_includes_fleet_lineage_and_change_totals(self) -> None:
        job = runner._new_job_record(
            "codex_start",
            Path("/tmp"),
            None,
            None,
            None,
            batch_id="batch-22",
            role="worker",
            parent_job_id="abcdef012345",
            worktree=True,
            sandbox="read-only",
        )
        job["recent_events"] = [{"detail": "step " + ("x" * 130)}]
        job["changed_files"] = [
            {"status": "M", "path": "a.py", "added": 4, "removed": 2},
            {"status": "A", "path": "b.py", "added": 3},
            {"status": "M", "path": "c.py", "added": "ignored", "removed": 1},
        ]
        runner._persist_job(job)
        listed = runner.list_jobs(limit=1)[0]

        self.assertEqual(listed["batch_id"], "batch-22")
        self.assertEqual(listed["role"], "worker")
        self.assertEqual(listed["parent_job_id"], "abcdef012345")
        self.assertTrue(listed["worktree"])
        self.assertEqual(len(listed["latest_step"]), 100)
        self.assertEqual(listed["total_added"], 7)
        self.assertEqual(listed["total_removed"], 3)
        job["changed_files"] = [{"status": "M", "path": "empty.txt"}]
        runner._persist_job(job)
        self.assertIsNone(runner.list_jobs(limit=1)[0]["total_added"])
        self.assertIsNone(runner.list_jobs(limit=1)[0]["total_removed"])

    def test_summary_cache_reuses_disk_summary_and_syncs_metadata(self) -> None:
        job = self._create_job(title="Original")
        job_id = str(job["job_id"])
        runner._JOBS.pop(job_id)
        with mock.patch.object(runner.json, "loads", side_effect=AssertionError("unexpected parse")):
            self.assertEqual(runner.list_jobs()[0]["job_id"], job_id)

        runner.update_job_metadata(job_id, title="Renamed", pinned=True)
        listed = next(item for item in runner.list_jobs() if item["job_id"] == job_id)
        self.assertEqual(listed["title"], "Renamed")
        self.assertTrue(listed["pinned"])
        runner.update_job_metadata(job_id, archived=True)
        self.assertNotIn(job_id, {item["job_id"] for item in runner.list_jobs()})
        archived = next(item for item in runner.list_jobs(include_archived=True) if item["job_id"] == job_id)
        self.assertTrue(archived["archived"])

        (runner.JOBS_DIR / f"{job_id}.json").unlink()
        (runner.JOBS_DIR / f"{job_id}.md").unlink()
        runner.list_jobs()
        self.assertNotIn(job_id, runner._SUMMARY_CACHE)

    def test_legacy_job_summaries_default_pin_and_archive_flags(self) -> None:
        job = self._create_job()
        job_id = str(job["job_id"])
        runner._JOBS.pop(job_id)
        path = runner.JOBS_DIR / f"{job_id}.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record.pop("pinned")
        record.pop("archived")
        path.write_text(json.dumps(record), encoding="utf-8")
        runner._SUMMARY_CACHE.clear()
        summary = next(item for item in runner.list_jobs() if item["job_id"] == job_id)
        self.assertFalse(summary["pinned"])
        self.assertFalse(summary["archived"])

    def test_session_lifecycle_metadata_sorting_and_delete_safety(self) -> None:
        now = runner.time.time()
        older_pinned = self._create_job(started_at=now - 20, pinned=True, title="Pinned")
        recent = self._create_job(started_at=now, title="Recent")
        running = self._create_job(started_at=now - 100, status="running", title="Running")
        older_id = str(older_pinned["job_id"])
        recent_id = str(recent["job_id"])
        running_id = str(running["job_id"])

        self.assertEqual(runner.list_jobs()[0]["job_id"], running_id)
        self.assertEqual(runner.list_jobs()[1]["job_id"], older_id)
        runner.manage_sessions("unpin", job_id=older_id)
        runner.manage_sessions("pin", job_id=recent_id)
        runner.manage_sessions("rename", job_id=recent_id, title="Renamed session")
        recent["summary"] = "stream update"
        runner._persist_job(recent)
        live_summary = next(item for item in runner.list_jobs() if item["job_id"] == recent_id)
        self.assertEqual(live_summary["title"], "Renamed session")
        self.assertTrue(live_summary["pinned"])
        runner.manage_sessions("archive", job_id=recent_id)
        self.assertNotIn(recent_id, {item["job_id"] for item in runner.list_jobs()})
        snap = runner.get_monitor_snapshot(job_id=recent_id)
        self.assertEqual(snap["selected_job"]["job_id"], recent_id)
        self.assertTrue(snap["selected_job"]["archived"])
        self.assertIn("session_stats", snap)
        runner.manage_sessions("unarchive", job_id=recent_id)
        self.assertEqual(
            next(item["title"] for item in runner.list_jobs() if item["job_id"] == recent_id),
            "Renamed session",
        )
        with self.assertRaises(ValueError):
            runner.update_job_metadata(recent_id, title="  ")
        with self.assertRaises(ValueError):
            runner.delete_job_files(running_id)
        self.assertTrue(runner.delete_job_files(recent_id))
        self.assertFalse((runner.JOBS_DIR / f"{recent_id}.json").exists())
        self.assertNotIn(recent_id, runner._SUMMARY_CACHE)

    def test_orphaned_job_status_archive_and_delete_protect_live_jobs(self) -> None:
        live = self._create_job(status="running", started_at=runner.time.time() - 60)
        orphan = self._create_job(status="running", orphaned=True)
        live_id = str(live["job_id"])
        orphan_id = str(orphan["job_id"])
        self.assertFalse(runner._SUMMARY_CACHE[orphan_id][2]["orphaned"])
        snapshot = runner.get_monitor_snapshot(scope="all")
        self.assertEqual(snapshot["selected_job_id"], live_id)
        self.assertFalse(snapshot["selected_job"]["orphaned"])
        self.assertTrue(next(job for job in snapshot["jobs"] if job["job_id"] == orphan_id)["orphaned"])
        self.assertEqual(snapshot["session_stats"]["running_count"], 1)
        self.assertTrue(runner.get_monitor_snapshot(orphan_id)["selected_job"]["orphaned"])

        runner.manage_sessions("archive", job_id=orphan_id)
        archived = runner.get_monitor_snapshot(orphan_id)["selected_job"]
        self.assertTrue(archived["archived"])
        self.assertTrue(archived["orphaned"])
        self.assertNotIn(orphan_id, runner._JOBS)
        self.assertEqual(runner.manage_sessions("delete", job_id=orphan_id)["deleted"], 1)
        self.assertNotIn(orphan_id, runner._SUMMARY_CACHE)
        for suffix in (".json", ".md"):
            self.assertFalse((runner.JOBS_DIR / f"{orphan_id}{suffix}").exists())
            self.assertTrue((runner.JOBS_DIR / f"{live_id}{suffix}").exists())
        with self.assertRaisesRegex(ValueError, "^Cannot delete a running job$"):
            runner.delete_job_files(live_id)
        self.assertIs(runner._JOBS[live_id], live)

    def test_bulk_session_actions_clean_orphaned_jobs_and_protect_live_and_pinned(self) -> None:
        for action in ("archive_completed", "clear_archived", "clear_completed"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as workspace:
                archived = action == "clear_archived"
                orphan = self._create_job(cwd=workspace, status="running", archived=archived, orphaned=True)
                pinned = self._create_job(cwd=workspace, status="running", pinned=True, archived=archived, orphaned=True)
                live = self._create_job(cwd=workspace, status="running", archived=archived)
                outside = self._create_job(status="running", archived=archived, orphaned=True)
                result = runner.manage_sessions(action, cwd_filter=workspace)
                if action == "archive_completed":
                    self.assertEqual(result["archived"], 1)
                    record = runner._load_job_record(str(orphan["job_id"]))
                    self.assertTrue(record["archived"])
                    self.assertEqual(record["status"], "running")
                    self.assertNotIn(str(orphan["job_id"]), runner._JOBS)
                else:
                    self.assertEqual(result["deleted"], 1)
                    self.assertIsNone(runner._load_job_record(str(orphan["job_id"])))
                for protected in (pinned, live, outside):
                    record = runner._load_job_record(str(protected["job_id"]))
                    self.assertIsNotNone(record)
                    self.assertEqual(record["archived"], archived)
                self.assertIn(str(live["job_id"]), runner._JOBS)

    def test_retention_archives_and_prunes_orphaned_jobs(self) -> None:
        old = runner.time.time() - 30 * 86400
        orphan = self._create_job(status="running", started_at=old, orphaned=True)
        pinned = self._create_job(status="running", started_at=old, pinned=True, orphaned=True)
        live = self._create_job(status="running", started_at=old)
        policy = {"retention_mode": "keep_all", "retention_keep": 5, "retention_days": 14}
        self.assertEqual(runner.apply_session_retention(policy), {"archived": 0, "deleted": 0})
        policy["retention_mode"] = "auto_archive"
        self.assertEqual(runner.apply_session_retention(policy), {"archived": 1, "deleted": 0})
        record = runner._load_job_record(str(orphan["job_id"]))
        self.assertTrue(record["archived"])
        self.assertNotIn(str(orphan["job_id"]), runner._JOBS)
        policy["retention_mode"] = "auto_prune"
        self.assertEqual(runner.apply_session_retention(policy), {"archived": 0, "deleted": 1})
        self.assertIsNone(runner._load_job_record(str(orphan["job_id"])))
        for protected in (pinned, live):
            record = runner._load_job_record(str(protected["job_id"]))
            self.assertEqual(record["status"], "running")
            self.assertFalse(record["archived"])
        self.assertIn(str(live["job_id"]), runner._JOBS)

    async def test_cancel_orphaned_job_returns_resume_or_delete_error(self) -> None:
        orphan = self._create_job(status="running", orphaned=True)
        result = await runner.cancel_job(str(orphan["job_id"]))
        self.assertEqual(result, {
            "ok": False,
            "status": "running",
            "error": "Job is orphaned (previous MCP server exited); delete or resume by thread_id instead",
        })
        self.assertEqual(runner._load_job_record(str(orphan["job_id"]))["status"], "running")

    def test_session_filtering_and_stats_count_job_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "workspace"
            nested = root / "project"
            sibling = Path(temp) / "workspace-copy"
            nested.mkdir(parents=True)
            sibling.mkdir()
            inside = self._create_job(
                cwd=str(nested), title="Needle task", batch_id="batch-x", role="reviewer"
            )
            root_job = self._create_job(cwd=str(root), title="Root task")
            outside = self._create_job(cwd=str(sibling), title="Needle outside")
            filtered = runner.list_jobs(cwd_filter=str(root))
            self.assertEqual(
                {item["job_id"] for item in filtered},
                {inside["job_id"], root_job["job_id"]},
            )
            searched = runner.list_jobs(search="BATCH-X")
            self.assertEqual([item["job_id"] for item in searched], [inside["job_id"]])
            self.assertNotIn(outside["job_id"], {item["job_id"] for item in filtered})

        runner.update_job_metadata(str(inside["job_id"]), pinned=True)
        runner.update_job_metadata(str(root_job["job_id"]), archived=True)
        stats = runner.get_session_stats()
        self.assertEqual(stats["total_count"], 3)
        self.assertEqual(stats["active_count"], 2)
        self.assertEqual(stats["archived_count"], 1)
        self.assertEqual(stats["pinned_count"], 1)
        self.assertEqual(stats["running_count"], 0)
        expected_bytes = sum(path.stat().st_size for path in runner.JOBS_DIR.glob("*.json"))
        expected_bytes += sum(path.stat().st_size for path in runner.JOBS_DIR.glob("*.md"))
        self.assertEqual(stats["total_bytes"], expected_bytes)

    def test_retention_modes_protect_pinned_running_and_respect_age(self) -> None:
        now = runner.time.time()
        jobs = [self._create_job(started_at=now - index * 60) for index in range(7)]
        pinned = self._create_job(started_at=now - 1000, pinned=True)
        running = self._create_job(started_at=now - 2000, status="running")
        keep_policy = {"retention_mode": "keep_all", "retention_keep": 5, "retention_days": 14}
        self.assertEqual(runner.apply_session_retention(keep_policy), {"archived": 0, "deleted": 0})

        archive_policy = {
            "retention_mode": "auto_archive",
            "retention_keep": 5,
            "retention_days": 14,
        }
        self.assertEqual(runner.apply_session_retention(archive_policy), {"archived": 2, "deleted": 0})
        self.assertTrue(runner._JOBS[str(pinned["job_id"])]["pinned"])
        self.assertEqual(runner._JOBS[str(running["job_id"])]["status"], "running")
        self.assertEqual(
            runner.apply_session_retention(
                {"retention_mode": "auto_prune", "retention_keep": 5, "retention_days": 14}
            ),
            {"archived": 0, "deleted": 2},
        )
        self.assertIn(str(pinned["job_id"]), runner._JOBS)
        self.assertIn(str(running["job_id"]), runner._JOBS)
        self.assertEqual(len(jobs), 7)

        for job in jobs:
            runner.delete_job_files(str(job["job_id"]))
        old = self._create_job(started_at=now - 20 * 86400)
        fresh = [self._create_job(started_at=now - index * 60) for index in range(4)]
        age_result = runner.apply_session_retention(archive_policy)
        self.assertTrue(runner._JOBS[str(old["job_id"])]["archived"])
        self.assertEqual(age_result["archived"], 1)
        self.assertTrue(all(not runner._JOBS[str(job["job_id"])]["archived"] for job in fresh))

    def test_session_policy_validation_permissions_and_defaults_separation(self) -> None:
        self.assertEqual(
            runner.load_session_policy(),
            {"retention_mode": "keep_all", "retention_keep": 50, "retention_days": 14},
        )
        runner.DEFAULTS_FILE.write_text('{"policy_mode": "strict"}', encoding="utf-8")
        saved = runner.save_session_policy("auto_archive", 25, 30)
        self.assertEqual(runner.load_session_policy(), saved)
        self.assertEqual(runner.SESSION_POLICY_FILE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(runner.SESSION_POLICY_FILE.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(runner.DEFAULTS_FILE.read_text())["policy_mode"], "strict")
        with self.assertRaises(ValueError):
            runner.save_session_policy("invalid", 1, 500)
        runner.SESSION_POLICY_FILE.write_text('{"retention_keep": 2}', encoding="utf-8")
        self.assertEqual(runner.load_session_policy()["retention_keep"], 50)
        runner.SESSION_POLICY_FILE.write_text('{"retention_mode": []}', encoding="utf-8")
        self.assertEqual(runner.load_session_policy()["retention_mode"], "keep_all")
        result = runner.manage_sessions(
            "set_retention", retention_mode="auto_prune", retention_keep=12, retention_days=7
        )
        self.assertEqual(result["session_policy"]["retention_mode"], "auto_prune")

    def test_bulk_session_actions_skip_running_pinned_and_filter_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "scope"
            root.mkdir()
            inside = self._create_job(cwd=str(root))
            pinned = self._create_job(cwd=str(root), pinned=True)
            running = self._create_job(cwd=str(root), status="running")
            outside = self._create_job(cwd=str(Path(temp) / "outside"))
            archived = runner.manage_sessions("archive_completed", cwd_filter=str(root))
            self.assertEqual(archived["archived"], 1)
            self.assertTrue(runner._JOBS[str(inside["job_id"])]["archived"])
            self.assertFalse(runner._JOBS[str(pinned["job_id"])]["archived"])
            self.assertEqual(runner._JOBS[str(running["job_id"])]["status"], "running")
            self.assertFalse(runner._JOBS[str(outside["job_id"])]["archived"])
            cleared = runner.manage_sessions("clear_archived", cwd_filter=str(root))
            self.assertEqual(cleared["deleted"], 1)
            self.assertNotIn(str(inside["job_id"]), runner._JOBS)
            self._create_job(cwd=str(root), title="Clear completed")
            clear_completed = runner.manage_sessions("clear_completed", cwd_filter=str(root))
            self.assertEqual(clear_completed["deleted"], 1)
            self.assertIn(str(pinned["job_id"]), runner._JOBS)
            self.assertIn(str(running["job_id"]), runner._JOBS)

    async def test_app_manage_sessions_deletes_selected_job_and_selects_next(self) -> None:
        selected = self._create_job(title="Selected")
        remaining = self._create_job(title="Remaining")
        with mock.patch.object(server, "_with_app_metadata", side_effect=lambda payload: payload):
            result = await server.codex_app_manage_sessions("delete", job_id=str(selected["job_id"]))
        self.assertEqual(result.structured_content["selected_job_id"], remaining["job_id"])
        self.assertEqual(result.structured_content["session_action"]["deleted"], 1)
        self.assertIn("session_stats", result.structured_content)

    def test_v22_markdown_truncation_reasoning_command_meta_and_subagent_summary(self) -> None:
        raw_md = "Intro paragraph\n\n```python\nx = 1\ny = 2\n```\nAfter code"
        closed = runner._truncate_markdown("```python\n" + ("a = 1\n" * 40), limit=45)
        self.assertEqual(sum(1 for ln in closed.splitlines() if ln.lstrip().startswith("```")) % 2, 0)
        self.assertTrue(closed.endswith("\n..."))
        self.assertEqual(runner._truncate_markdown(raw_md, limit=200), raw_md)

        norm_reason = runner._normalize_rollout_item(
            {"type": "Reasoning", "summary_text": ["**Step 1**", "**Step 2**"]}
        )
        self.assertEqual(norm_reason, {"type": "reasoning", "text": "**Step 1**\n\n**Step 2**"})

        cmd_event = {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": '/bin/zsh -lc "pytest -q"',
                "aggregated_output": "3 passed",
                "exit_code": 0,
            },
        }
        cmd_meta = runner._extract_command_meta(cmd_event)
        self.assertEqual(cmd_meta, {"command": '/bin/zsh -lc "pytest -q"', "output": "3 passed", "exit_code": 0})

        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp)
            rollout_file = sessions / "rollout-019b1111-2222-3333-4444-555566667777.jsonl"
            lines = [
                {
                    "type": "event_msg",
                    "timestamp": "2026-12-07T00:00:01Z",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "type": "AgentMessage",
                            "content": [{"text": "## Final Result\n\n- Line A\n- Line B"}],
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "timestamp": "2026-12-07T00:00:02Z",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "type": "CommandExecution",
                            "command": "/bin/zsh -lc 'echo ok'",
                            "aggregated_output": "ok",
                            "exit_code": 0,
                        },
                    },
                },
            ]
            rollout_file.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
            steps, summary, _ = runner._rollout_steps("019b1111-2222-3333-4444-555566667777", sessions)
            self.assertIn("\n- Line A\n- Line B", summary)
            self.assertEqual(steps[1]["meta"]["exit_code"], 0)

    def test_monitor_snapshot_groups_conversations_from_all_summaries(self) -> None:
        workspace = runner.JOBS_DIR / "project"
        main = self._create_job(cwd=str(workspace), started_at=100, title="Main")
        main.update(conversation_id="chat-a", root_conversation_id="chat-a")
        live = self._create_job(cwd=str(workspace), started_at=200, status="running", title="Live child")
        live.update(conversation_id="child-a", root_conversation_id="chat-a")
        latest = self._create_job(cwd=str(workspace / "src"), started_at=300, title="Latest child")
        latest.update(conversation_id="child-b", root_conversation_id="chat-a", workspace_root=str(workspace))
        recent = self._create_job(started_at=400, title="Recent chat")
        recent.update(conversation_id="chat-b")
        orphan = self._create_job(started_at=500, status="running")
        orphan.update(root_conversation_id="chat-c")
        archived = self._create_job(started_at=700, archived=True, title="Archived child")
        archived.update(conversation_id="child-c", root_conversation_id="chat-a")
        for job in (main, live, latest, recent, orphan, archived):
            runner._persist_job(job)
        runner._JOBS.pop(str(orphan["job_id"]))
        self._create_job(started_at=600, title="Legacy")

        with (
            mock.patch.object(runner, "_all_job_summaries", wraps=runner._all_job_summaries) as load_summaries,
            mock.patch.object(runner, "_effective_workspace", wraps=runner._effective_workspace) as effective_workspace,
        ):
            snapshot = runner.get_monitor_snapshot(scope="conversation", conversation_id="chat-b", limit=1)
        load_summaries.assert_called_once_with()
        self.assertEqual(effective_workspace.call_count, 7)
        self.assertEqual([job["job_id"] for job in snapshot["jobs"]], [recent["job_id"]])
        conversations = snapshot["conversations"]
        self.assertEqual(
            [item["conversation_key"] for item in conversations],
            ["chat-a", "__unscoped__", "chat-c", "chat-b"],
        )
        self.assertEqual(conversations[0], {
            "conversation_key": "chat-a",
            "conversation_id": "child-b",
            "root_conversation_id": "chat-a",
            "label": "project · Latest child",
            "workspace": str(workspace.resolve()),
            "job_count": 3,
            "live_running_count": 1,
            "latest_started_at": 300,
        })
        self.assertEqual(conversations[1]["label"], "早期未绑定对话")
        self.assertIsNone(conversations[1]["conversation_id"])
        self.assertIsNone(conversations[1]["root_conversation_id"])
        self.assertEqual([item["job_count"] for item in conversations], [3, 1, 1, 1])
        self.assertEqual([item["live_running_count"] for item in conversations], [1, 0, 0, 0])
        self.assertIsNone(conversations[-1]["root_conversation_id"])

    def test_monitor_snapshot_conversations_omit_empty_and_archived_buckets(self) -> None:
        self.assertEqual(runner.get_monitor_snapshot()["conversations"], [])
        self._create_job(archived=True, title="Archived legacy")
        archived = self._create_job(archived=True, title="Archived chat")
        archived.update(conversation_id="archived-chat", root_conversation_id="archived-chat")
        runner._persist_job(archived)
        self.assertEqual(runner.get_monitor_snapshot(include_archived=True)["conversations"], [])
        scoped = self._create_job(title="Active chat")
        scoped.update(conversation_id="active-chat")
        runner._persist_job(scoped)
        snapshot = runner.get_monitor_snapshot(scope="workspace", cwd_filter="/missing-project", include_archived=True)
        self.assertEqual(snapshot["jobs"], [])
        self.assertEqual([item["conversation_key"] for item in snapshot["conversations"]], ["active-chat"])
        self.assertEqual(snapshot["conversations"][0]["job_count"], 1)

    def test_monitor_snapshot_unscoped_filter_preserves_uuid_and_empty_matching(self) -> None:
        root_id = "019b1111-2222-3333-4444-555566667777"
        child_id = "019b1111-2222-3333-4444-888899990000"
        root = self._create_job(title="Root")
        root.update(conversation_id=root_id, root_conversation_id=root_id)
        child = self._create_job(title="Child")
        child.update(conversation_id=child_id, parent_conversation_id=root_id, root_conversation_id=root_id)
        root_only = self._create_job(title="Root only")
        root_only.update(root_conversation_id=root_id)
        legacy = self._create_job(title="Legacy")
        parent_only = self._create_job(title="Parent only")
        parent_only.update(parent_conversation_id="legacy-parent")
        archived_legacy = self._create_job(archived=True, title="Archived legacy")
        for job in (root, child, root_only, parent_only):
            runner._persist_job(job)

        snapshot = runner.get_monitor_snapshot(
            scope="conversation", conversation_id="  __unscoped__  ", root_conversation_id=root_id,
        )
        legacy_ids = {legacy["job_id"], parent_only["job_id"]}
        self.assertEqual({job["job_id"] for job in snapshot["jobs"]}, legacy_ids)
        snapshot = runner.get_monitor_snapshot(
            scope="conversation", conversation_id="__unscoped__", include_archived=True,
        )
        self.assertEqual({job["job_id"] for job in snapshot["jobs"]}, legacy_ids | {archived_legacy["job_id"]})
        for filters in ({"conversation_id": root_id}, {"root_conversation_id": root_id}):
            with self.subTest(filters=filters):
                snapshot = runner.get_monitor_snapshot(scope="conversation", **filters)
                self.assertEqual(
                    {job["job_id"] for job in snapshot["jobs"]},
                    {root["job_id"], child["job_id"], root_only["job_id"]},
                )
        snapshot = runner.get_monitor_snapshot(
            scope="conversation", conversation_id=child_id, root_conversation_id=root_id,
        )
        self.assertEqual([job["job_id"] for job in snapshot["jobs"]], [child["job_id"]])
        self.assertTrue(runner._matches_conversation(root, conversation_id=" ", root_conversation_id=""))
        self.assertTrue(runner._matches_conversation(legacy))
        self.assertFalse(runner._matches_conversation(root, conversation_id=child_id))

    def test_monitor_snapshot_normalizes_host_fields_and_workspace_fallback(self) -> None:
        workspace = str((runner.JOBS_DIR / "host").resolve())
        inside = self._create_job(cwd=workspace)
        outside = self._create_job(cwd=str(runner.JOBS_DIR / "other"))
        snapshot = runner.get_monitor_snapshot(
            scope="all",
            host_conversation_id="  host-conv  ",
            host_root_conversation_id="  host-root  ",
            host_workspace_cwd=f"  {workspace}  ",
        )
        self.assertEqual(snapshot["host_conversation_id"], "host-conv")
        self.assertEqual(snapshot["host_root_conversation_id"], "host-root")
        self.assertEqual(snapshot["host_workspace_cwd"], workspace)
        self.assertEqual(snapshot["scope_workspace_cwd"], workspace)
        self.assertEqual({job["job_id"] for job in snapshot["jobs"]}, {inside["job_id"], outside["job_id"]})
        snapshot = runner.get_monitor_snapshot(host_workspace_cwd=workspace)
        self.assertEqual(snapshot["scope"], "workspace")
        self.assertEqual([job["job_id"] for job in snapshot["jobs"]], [inside["job_id"]])

    async def test_monitor_tools_report_live_host_context_in_every_scope(self) -> None:
        workspace = str((runner.JOBS_DIR / "host").resolve())
        host_job = self._create_job(cwd=workspace)
        host_job.update(conversation_id="host-conv", root_conversation_id="host-root")
        runner._persist_job(host_job)
        other_job = self._create_job(cwd=str(runner.JOBS_DIR / "other"))
        ctx = SimpleNamespace(request_context=SimpleNamespace(meta={
            "antigravity.google/conversation_id": "host-conv",
            "antigravity.google/root_conversation_id": "host-root",
            "antigravity.google/cwd": workspace,
        }))
        with mock.patch.object(server, "_with_app_metadata", side_effect=lambda payload: payload):
            for tool in (server.codex_monitor, server.codex_monitor_snapshot):
                for scope in (None, "all", "workspace", "conversation"):
                    with self.subTest(tool=tool.__name__, scope=scope):
                        snapshot = (await tool(scope=scope, ctx=ctx)).structured_content
                        self.assertEqual(snapshot["host_conversation_id"], "host-conv")
                        self.assertEqual(snapshot["host_root_conversation_id"], "host-root")
                        self.assertEqual(snapshot["host_workspace_cwd"], workspace)
                        self.assertEqual(snapshot["scope_workspace_cwd"], workspace)
                        self.assertEqual(snapshot["scope"], scope or "conversation")
                        expected = {host_job["job_id"], other_job["job_id"]} if scope == "all" else {host_job["job_id"]}
                        self.assertEqual({job["job_id"] for job in snapshot["jobs"]}, expected)

    async def test_monitor_snapshot_initial_scope_and_follow_use_live_workspace_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp) / "host project"
            next_workspace = Path(temp) / "next project"
            workspace.mkdir()
            next_workspace.mkdir()
            self._create_job(cwd=str(runner.JOBS_DIR / "newest-global-workspace"))
            list_roots = mock.AsyncMock(return_value=SimpleNamespace(roots=[SimpleNamespace(uri=workspace.as_uri())]))
            ctx = SimpleNamespace(session=SimpleNamespace(list_roots=list_roots))
            with mock.patch.object(server, "_with_app_metadata", side_effect=lambda payload: payload):
                snapshot = (await server.codex_monitor_snapshot(follow_host=True, ctx=ctx)).structured_content
                self.assertEqual(snapshot["scope"], "workspace")
                self.assertEqual(snapshot["scope_workspace_cwd"], str(workspace.resolve()))
                self.assertEqual(snapshot["host_workspace_cwd"], str(workspace.resolve()))
                self.assertIsNone(snapshot["host_conversation_id"])
                self.assertEqual(snapshot["jobs"], [])
                next_job = self._create_job(cwd=str(next_workspace))
                list_roots.return_value = SimpleNamespace(roots=[SimpleNamespace(uri=next_workspace.as_uri())])
                snapshot = (await server.codex_monitor_snapshot(scope="workspace", follow_host=True, ctx=ctx)).structured_content
                self.assertEqual(snapshot["host_workspace_cwd"], str(next_workspace.resolve()))
                self.assertEqual(snapshot["scope_workspace_cwd"], str(next_workspace.resolve()))
                self.assertEqual(snapshot["selected_job_id"], next_job["job_id"])
                self.assertEqual([job["job_id"] for job in snapshot["jobs"]], [next_job["job_id"]])
            self.assertEqual(list_roots.await_count, 2)

    async def test_monitor_snapshot_follows_host_changes_and_respects_explicit_workspace(self) -> None:
        workspace_a = str((runner.JOBS_DIR / "workspace-a").resolve())
        workspace_b = str((runner.JOBS_DIR / "workspace-b").resolve())
        job_a = self._create_job(cwd=workspace_a)
        job_b = self._create_job(cwd=workspace_b)
        for job, conv in ((job_a, "conv-a"), (job_b, "conv-b")):
            job.update(conversation_id=conv, root_conversation_id=conv)
            runner._persist_job(job)
        ctx = SimpleNamespace(request_context=SimpleNamespace(meta={
            "conversation_id": "conv-a", "root_conversation_id": "conv-a", "cwd": workspace_a,
        }))
        with mock.patch.object(server, "_with_app_metadata", side_effect=lambda payload: payload):
            initial = (await server.codex_monitor_snapshot(follow_host=True, ctx=ctx)).structured_content
            self.assertEqual(initial["scope"], "conversation")
            self.assertEqual(initial["selected_job_id"], job_a["job_id"])
            ctx.request_context.meta = {"conversation_id": "conv-b", "root_conversation_id": "conv-b", "cwd": workspace_b}
            for scope in (None, "conversation", "workspace"):
                with self.subTest(scope=scope):
                    snapshot = (await server.codex_monitor_snapshot(
                        scope=scope, conversation_id="conv-a", root_conversation_id="conv-a", follow_host=True, ctx=ctx,
                    )).structured_content
                    self.assertEqual(snapshot["host_conversation_id"], "conv-b")
                    self.assertEqual(snapshot["host_root_conversation_id"], "conv-b")
                    self.assertEqual(snapshot["host_workspace_cwd"], workspace_b)
                    self.assertEqual(snapshot["scope_conversation_id"], "conv-b")
                    self.assertEqual(snapshot["scope_root_conversation_id"], "conv-b")
                    self.assertEqual(snapshot["scope_workspace_cwd"], workspace_b)
                    self.assertEqual([job["job_id"] for job in snapshot["jobs"]], [job_b["job_id"]])
                    self.assertEqual(snapshot["selected_job_id"], job_b["job_id"])
            explicit = (await server.codex_monitor_snapshot(
                scope="workspace", cwd_filter=workspace_a, follow_host=True, ctx=ctx,
            )).structured_content
            self.assertEqual(explicit["host_workspace_cwd"], workspace_b)
            self.assertEqual(explicit["scope_workspace_cwd"], workspace_a)
            self.assertEqual(explicit["selected_job_id"], job_a["job_id"])

            for tool in (server.codex_monitor, server.codex_monitor_snapshot):
                with self.subTest(explicit_tool=tool.__name__):
                    explicit = (await tool(
                        job_id=str(job_a["job_id"]), scope="conversation", cwd_filter=workspace_a,
                        conversation_id="conv-a", root_conversation_id="conv-a", ctx=ctx,
                    )).structured_content
                    self.assertEqual(explicit["host_conversation_id"], "conv-b")
                    self.assertEqual(explicit["host_workspace_cwd"], workspace_b)
                    self.assertEqual(explicit["scope_conversation_id"], "conv-a")
                    self.assertEqual(explicit["scope_root_conversation_id"], "conv-a")
                    self.assertEqual(explicit["scope_workspace_cwd"], workspace_a)
                    self.assertEqual(explicit["selected_job_id"], job_a["job_id"])
                    self.assertEqual([job["job_id"] for job in explicit["jobs"]], [job_a["job_id"]])
            fallback = (await server.codex_monitor_snapshot(
                conversation_id="conv-a", root_conversation_id="conv-a", cwd_filter=workspace_a, follow_host=True,
            )).structured_content
            self.assertIsNone(fallback["host_conversation_id"])
            self.assertIsNone(fallback["host_workspace_cwd"])
            self.assertEqual(fallback["selected_job_id"], job_a["job_id"])
            empty = (await server.codex_monitor_snapshot(follow_host=True)).structured_content
            self.assertEqual(empty["scope"], "all")
            self.assertEqual(len(empty["jobs"]), 2)

    async def test_v23_conversation_scoping_meta_extraction_and_inheritance(self) -> None:
        job_a = self._create_job(title="Chat A Main", cwd="/tmp")
        job_a["conversation_id"] = "conv-a"
        job_a["root_conversation_id"] = "conv-a"
        job_a["thread_id"] = "thread_conv_a_123"
        runner._persist_job(job_a)

        job_sub = self._create_job(title="Chat A Subagent", cwd="/tmp")
        job_sub["conversation_id"] = "conv-sub-1"
        job_sub["parent_conversation_id"] = "conv-a"
        job_sub["root_conversation_id"] = "conv-a"
        runner._persist_job(job_sub)

        job_b = self._create_job(title="Chat B Other", cwd="/tmp")
        job_b["conversation_id"] = "conv-b"
        job_b["root_conversation_id"] = "conv-b"
        runner._persist_job(job_b)

        fake_ctx = _FakeContext()
        fake_ctx.request_context = type(
            "ReqCtx",
            (),
            {"meta": {"antigravity.google/conversation_id": "conv-a", "antigravity.google/root_conversation_id": "conv-a"}},
        )()

        with mock.patch.object(server, "_with_app_metadata", side_effect=lambda payload: payload):
            mon_a = await server.codex_monitor(ctx=fake_ctx)
        ids_a = {j["job_id"] for j in mon_a.structured_content["jobs"]}
        self.assertEqual(ids_a, {job_a["job_id"], job_sub["job_id"]})
        self.assertEqual(mon_a.structured_content["scope"], "conversation")
        self.assertEqual(mon_a.structured_content["scope_conversation_id"], "conv-a")

        snap_sub = runner.get_monitor_snapshot(
            conversation_id="conv-sub-1",
            root_conversation_id="conv-a",
            scope="conversation",
        )
        self.assertEqual([j["job_id"] for j in snap_sub["jobs"]], [job_sub["job_id"]])

        snap_all = runner.get_monitor_snapshot(scope="all")
        self.assertEqual(len(snap_all["jobs"]), 3)
        self.assertIn(str(Path("/tmp").resolve()), snap_all["workspaces"])

        snap_ws_empty = runner.get_monitor_snapshot(scope="workspace", cwd_filter=None)
        self.assertEqual(snap_ws_empty["jobs"], [])

        class _FakeRoot:
            def __init__(self, uri: str) -> None:
                self.uri = uri

        class _FakeSession:
            async def list_roots(self):
                return type("RootsRes", (), {"roots": [_FakeRoot("file:///tmp")]})()

        fake_ctx.session = _FakeSession()
        with mock.patch.object(server, "_with_app_metadata", side_effect=lambda payload: payload):
            snap_ws_roots = await server.codex_monitor_snapshot(scope="workspace", ctx=fake_ctx)
        self.assertEqual(
            Path(snap_ws_roots.structured_content["scope_workspace_cwd"]).resolve(),
            Path("/tmp").resolve(),
        )
        self.assertEqual(len(snap_ws_roots.structured_content["jobs"]), 3)

        inherited = runner.lookup_thread_conversation("thread_conv_a_123")
        self.assertEqual(inherited["conversation_id"], "conv-a")
        self.assertEqual(inherited["root_conversation_id"], "conv-a")

    def test_v24_native_images_validation_and_worktree_workspace_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo_alpha"
            (repo / ".git" / "worktrees" / "w1").mkdir(parents=True)
            wt_dir = root / ".codex" / "worktrees" / "w1" / "repo_alpha"
            wt_dir.mkdir(parents=True)
            (wt_dir / ".git").write_text(f"gitdir: {repo / '.git' / 'worktrees' / 'w1'}\n", encoding="utf-8")

            img = repo / "shot.png"
            img.write_bytes(b"png")
            bad = repo / "notes.txt"
            bad.write_text("txt", encoding="utf-8")

            validated = server._validate_images(["shot.png", str(img)], repo)
            self.assertEqual(validated, [str(img.resolve())])
            with self.assertRaises(ValueError):
                server._validate_images(["missing.png"], repo)
            with self.assertRaises(ValueError):
                server._validate_images([str(bad)], repo)

            exec_args = server._build_exec_args(repo, "read-only", "high", "gpt-x", False, images=validated)
            self.assertIn(f"--image={img.resolve()}", exec_args)
            self.assertLess(exec_args.index(f"--image={img.resolve()}"), exec_args.index("-"))

            res_args, _ = server._build_resume_command("tid_1", "hi", "read-only", None, None, images=validated)
            self.assertIn(f"--image={img.resolve()}", res_args)
            self.assertLess(res_args.index(f"--image={img.resolve()}"), res_args.index("tid_1"))

            j_main = self._create_job(title="Main repo", cwd=str(repo))
            j_wt = self._create_job(title="Worktree repo", cwd=str(wt_dir))
            pruned_wt = root / ".codex" / "worktrees" / "dead" / "repo_alpha"
            j_pruned = self._create_job(title="Pruned worktree", cwd=str(pruned_wt))
            runner._persist_job(j_main)
            runner._persist_job(j_wt)
            runner._persist_job(j_pruned)

            snap = runner.get_monitor_snapshot(scope="workspace", cwd_filter=str(repo))
            self.assertEqual(len(snap["workspaces"]), 1)
            self.assertEqual(Path(snap["workspaces"][0]).resolve(), repo.resolve())
            self.assertEqual({j["job_id"] for j in snap["jobs"]}, {j_main["job_id"], j_wt["job_id"], j_pruned["job_id"]})

            custom_ws = root / "empty_parent_project"
            custom_ws.mkdir()
            snap_custom = runner.get_monitor_snapshot(scope="workspace", cwd_filter=str(custom_ws))
            self.assertIn(str(custom_ws.resolve()), snap_custom["workspaces"])

    def test_v23_memory_eviction_lru_caps_orphan_flag_and_concurrency_limit(self) -> None:
        now = 1700000000.0
        created_ids: list[str] = []
        with mock.patch.object(runner, "MAX_FINISHED_JOBS_IN_MEMORY", 3):
            for idx in range(6):
                job = self._create_job(title=f"Finished {idx}", started_at=now + idx)
                job["finished_at"] = now + idx + 1
                runner._persist_job(job)
                created_ids.append(str(job["job_id"]))
            running = self._create_job(title="Active Running", status="running", started_at=now + 100)
            runner._persist_job(running)
            runner._evict_finished_jobs_from_memory()

            self.assertIn(str(running["job_id"]), runner._JOBS)
            finished_remaining = [jid for jid in created_ids if jid in runner._JOBS]
            self.assertEqual(finished_remaining, created_ids[-3:])
            reloaded = runner._load_job_record(created_ids[0])
            self.assertIsNotNone(reloaded)
            self.assertEqual(reloaded["title"], "Finished 0")

        orphan_id = "dead00000001"
        orphan_path = runner.JOBS_DIR / f"{orphan_id}.json"
        orphan_rec = {
            "job_id": orphan_id,
            "title": "Orphaned Job",
            "status": "running",
            "started_at": now,
            "cwd": "/tmp",
            "changed_files": [],
            "recent_events": [],
            "full_events": [],
        }
        orphan_path.write_text(json.dumps(orphan_rec), encoding="utf-8")
        snap = runner.get_monitor_snapshot(job_id=orphan_id, scope="all")
        self.assertTrue(snap["selected_job"]["orphaned"])

        err_job: dict[str, list[str]] = {"errors": []}
        for idx in range(runner.MAX_ERRORS + 15):
            runner._append_job_error(err_job, f"err-{idx}")
        self.assertEqual(len(err_job["errors"]), runner.MAX_ERRORS)
        self.assertEqual(err_job["errors"][0], "err-15")

        dummy_task = mock.MagicMock()
        dummy_task.done.return_value = False
        runner._TASKS["busy1"] = dummy_task
        runner._TASKS["busy2"] = dummy_task
        try:
            with mock.patch.dict(runner.os.environ, {"CODEX_WORKER_MAX_CONCURRENT_JOBS": "2"}):
                tmp_dir = tempfile.TemporaryDirectory()
                res = runner.start_codex_background_job(
                    tool="codex_start",
                    args=["exec"],
                    cwd=Path("/tmp"),
                    stdin_text="hi",
                    timeout_sec=0,
                    include_git_status=False,
                    model=None,
                    reasoning_effort=None,
                    provider_name=None,
                    tmp_dir=tmp_dir,
                )
            self.assertFalse(res["ok"])
            self.assertIn("Too many concurrent", res["error"])
        finally:
            runner._TASKS.pop("busy1", None)
            runner._TASKS.pop("busy2", None)


if __name__ == "__main__":
    unittest.main()
