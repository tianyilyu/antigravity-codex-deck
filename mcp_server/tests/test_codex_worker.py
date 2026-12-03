"""Offline unit tests for codex-worker MCP server, runner, and MCP App UI."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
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
        self._orig_jobs_dir = runner.JOBS_DIR
        self._orig_runner_defaults_file = runner.DEFAULTS_FILE
        self._orig_server_defaults_file = server.DEFAULTS_FILE
        runner.JOBS_DIR = Path(self._tmp_jobs.name)
        runner.DEFAULTS_FILE = Path(self._tmp_defaults.name) / "worker_defaults.json"
        server.DEFAULTS_FILE = runner.DEFAULTS_FILE
        runner._JOBS.clear()
        runner._PROCS.clear()
        runner._TASKS.clear()

    def tearDown(self) -> None:
        runner.JOBS_DIR = self._orig_jobs_dir
        runner.DEFAULTS_FILE = self._orig_runner_defaults_file
        server.DEFAULTS_FILE = self._orig_server_defaults_file
        self._tmp_jobs.cleanup()
        self._tmp_defaults.cleanup()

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
            "codex_cancel",
            "codex_list_jobs",
            "codex_reply",
            "codex_review",
            "codex_monitor",
            "codex_monitor_snapshot",
            "codex_app_cancel",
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
        self.assertEqual(tools["codex_app_cancel"].meta["ui"]["visibility"], ["app"])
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
            self.assertEqual([f["path"] for f in files], ["demo.py", "new.txt", "escape_link.txt"])
            self.assertEqual(files[0]["added"], 3)
            self.assertEqual(files[0]["removed"], 1)
            self.assertEqual(files[0]["hunks"][0]["start_line"], 10)
            self.assertIn("+new1", files[0]["patch"])
            self.assertEqual(files[1]["added"], 2)
            self.assertIn("+hello", files[1]["patch"])
            self.assertEqual(files[2]["added"], 0)
            self.assertEqual(files[2]["patch"], "(symlink outside workspace)")
            self.assertNotIn("TOP_SECRET_OUTSIDE_CWD", files[2]["patch"])
            self.assertIn("1 file changed", diff)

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


if __name__ == "__main__":
    unittest.main()
