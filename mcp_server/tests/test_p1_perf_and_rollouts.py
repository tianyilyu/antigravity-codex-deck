from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

MCP_DIR = Path(__file__).resolve().parents[1]
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import rollouts  # noqa: E402
import runner  # noqa: E402
import server  # noqa: E402


class _PolicyRejectProcess:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self.stdin = None
        self.stdout = self._Stdout(self)
        self.stderr = self._Stderr()

    class _Stdout:
        def __init__(self, parent: _PolicyRejectProcess) -> None:
            self._parent = parent

        async def readline(self) -> bytes:
            if self._parent._lines:
                return self._parent._lines.pop(0)
            await asyncio.sleep(5)
            return b""

    class _Stderr:
        async def read(self, _n: int = -1) -> bytes:
            return b""

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class Phase2BackendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.orig_jobs_dir = runner.JOBS_DIR
        self.orig_sessions_dir = runner.CODEX_SESSIONS_DIR
        self.orig_defaults = server.DEFAULTS_FILE
        self.orig_cc_db = server.CC_SWITCH_DB
        runner.JOBS_DIR = self.root / "worker_jobs"
        runner.JOBS_DIR.mkdir(parents=True, exist_ok=True)
        runner.CODEX_SESSIONS_DIR = self.root / "sessions"
        runner.CODEX_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        server.DEFAULTS_FILE = self.root / "worker_defaults.json"
        server.CC_SWITCH_DB = self.root / "cc-switch.db"
        runner._JOBS.clear()
        runner._PROCS.clear()
        runner._TASKS.clear()
        runner._SUMMARY_CACHE.clear()
        runner._ROLLOUT_THREAD_CACHE.clear()
        runner._ROLLOUT_STEPS_CACHE.clear()

    def tearDown(self) -> None:
        runner.JOBS_DIR = self.orig_jobs_dir
        runner.CODEX_SESSIONS_DIR = self.orig_sessions_dir
        server.DEFAULTS_FILE = self.orig_defaults
        server.CC_SWITCH_DB = self.orig_cc_db
        runner._JOBS.clear()
        runner._PROCS.clear()
        runner._TASKS.clear()
        runner._SUMMARY_CACHE.clear()
        runner._ROLLOUT_THREAD_CACHE.clear()
        runner._ROLLOUT_STEPS_CACHE.clear()
        self.tmp.cleanup()

    def test_rollout_snapshot_shares_path_index_and_respects_turn_boundary(self) -> None:
        workspace = self.root / "ws"
        workspace.mkdir()
        root_tid = "01a26e3c-dee9-7fd0-8670-d7f53d1e07dc"
        child_tid = "01a26e3c-dee9-7fd0-8670-d7f53d1e07dd"
        root_rollout = runner.CODEX_SESSIONS_DIR / f"rollout-{root_tid}.jsonl"
        child_rollout = runner.CODEX_SESSIONS_DIR / f"rollout-{child_tid}.jsonl"

        root_rollout.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "item_completed",
                                "item": {
                                    "type": "FileChange",
                                    "changes": {
                                        "turn1.txt": {"type": "add", "content": "hello\n"},
                                    },
                                },
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "item_completed",
                                "item": {
                                    "type": "SubAgentActivity",
                                    "agent_thread_id": child_tid,
                                    "task_name": "child-helper",
                                    "status": "completed",
                                },
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        child_rollout.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "type": "FileChange",
                            "changes": {
                                "child.txt": {"type": "add", "content": "sub\n"},
                            },
                        },
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        job = runner._new_job_record("codex_start", workspace, None, None, None, title="Turn 1")
        job["thread_id"] = root_tid
        job["status"] = "completed"
        job["finished_at"] = time.time()
        runner._persist_job(job)

        with mock.patch.object(
            rollouts, "find_rollout_paths", wraps=rollouts.find_rollout_paths
        ) as find_spy:
            snap = runner.get_monitor_snapshot(job_id=job["job_id"], scope="all")
        self.assertLessEqual(find_spy.call_count, 2)
        paths_before = {cf["path"] for cf in snap["selected_job"]["changed_files"]}
        self.assertEqual(paths_before, {"turn1.txt", "child.txt"})

        # Mark finalized turn boundary, append turn 2 change, and confirm turn 1 stays frozen.
        job["changed_files"] = snap["selected_job"]["changed_files"]
        job["rollout_enriched"] = True
        runner._persist_job(job)
        with root_rollout.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "item": {
                                "type": "FileChange",
                                "changes": {
                                    "turn2.txt": {"type": "add", "content": "later\n"},
                                },
                            },
                        },
                    }
                )
                + "\n"
            )
        snap_after = runner.get_monitor_snapshot(job_id=job["job_id"], scope="all")
        paths_after = {cf["path"] for cf in snap_after["selected_job"]["changed_files"]}
        self.assertEqual(paths_after, {"turn1.txt", "child.txt"})

    def test_summary_cache_avoids_eviction_cascade_above_cap(self) -> None:
        base_ts = time.time() - 100
        with mock.patch.object(runner, "MAX_SUMMARY_CACHE_ENTRIES", 5):
            for idx in range(6):
                jid = f"aaaa0000000{idx}"
                path = runner.JOBS_DIR / f"{jid}.json"
                rec = {
                    "job_id": jid,
                    "title": f"Job {idx}",
                    "status": "completed",
                    "started_at": base_ts + idx,
                    "cwd": str(self.root),
                    "changed_files": [],
                    "recent_events": [],
                }
                path.write_text(json.dumps(rec), encoding="utf-8")
                os.utime(path, (base_ts + idx, base_ts + idx))

            first = runner._all_job_summaries()
            self.assertEqual(len(first), 6)
            self.assertEqual(len(runner._SUMMARY_CACHE), 5)

            with mock.patch.object(runner.json, "loads", wraps=runner.json.loads) as loads_spy:
                second = runner._all_job_summaries()
            self.assertEqual(len(second), 6)
            # Only the 1 uncached oldest overflow record should be parsed on unchanged rescan.
            self.assertEqual(loads_spy.call_count, 1)

    async def test_git_z_parsing_handles_spaces_and_unicode_filenames(self) -> None:
        repo = self.root / "git_repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)

        spaced = repo / "two words.md"
        unicode_file = repo / "说明 文档.md"
        spaced.write_text("line1\n", encoding="utf-8")
        unicode_file.write_text("初版\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

        spaced.write_text("line1\nline2\nline3\n", encoding="utf-8")
        unicode_file.write_text("初版\n新增一行\n", encoding="utf-8")

        status_text, changed, _ = await runner._collect_git_details(repo)
        self.assertIsNotNone(status_text)
        by_path = {item["path"]: item for item in changed}
        self.assertIn("two words.md", by_path)
        self.assertEqual(by_path["two words.md"]["added"], 2)
        self.assertIn("+line2", by_path["two words.md"]["patch"])
        self.assertIn("说明 文档.md", by_path)
        self.assertEqual(by_path["说明 文档.md"]["added"], 1)
        self.assertIn("+新增一行", by_path["说明 文档.md"]["patch"])

    def test_malformed_defaults_and_cc_switch_rows_are_isolated(self) -> None:
        server.DEFAULTS_FILE.write_text(
            json.dumps({"policy_mode": ["strict"], "model": 123, "reasoning_effort": "high"}),
            encoding="utf-8",
        )
        loaded = server.load_defaults()
        self.assertEqual(loaded["policy_mode"], "auto")
        self.assertIsNone(loaded["model"])
        self.assertEqual(loaded["reasoning_effort"], "high")

        conn = sqlite3.connect(server.CC_SWITCH_DB)
        try:
            conn.execute(
                "CREATE TABLE providers (id TEXT, name TEXT, app_type TEXT, is_current INTEGER, sort_index INTEGER, settings_config TEXT)"
            )
            conn.execute(
                "INSERT INTO providers VALUES (?, ?, 'codex', 1, 0, ?)",
                ("bad-1", "Broken JSON", "{not valid json"),
            )
            conn.execute(
                "INSERT INTO providers VALUES (?, ?, 'codex', 0, 1, ?)",
                ("bad-2", "Broken TOML", json.dumps({"config": "model = [unterminated"})),
            )
            conn.execute(
                "INSERT INTO providers VALUES (?, ?, 'codex', 0, 2, ?)",
                ("good-1", "Healthy", json.dumps({"config": 'model = "gpt-6.1-sol"\n'})),
            )
            conn.commit()
        finally:
            conn.close()

        providers = server._read_cc_switch_providers()
        self.assertEqual([p["name"] for p in providers], ["Healthy"])

    async def test_403_policy_rejection_aborts_retries_fail_fast(self) -> None:
        fake_proc = _PolicyRejectProcess(
            [
                (
                    json.dumps(
                        {
                            "type": "error",
                            "message": "Reconnecting... 1/5 (unexpected status 403 Forbidden: headless codex exec disabled)",
                        }
                    )
                    + "\n"
                ).encode("utf-8"),
            ]
        )
        fake_bin = self.root / "fake_codex"
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        with (
            mock.patch.object(runner, "CODEX_BIN", str(fake_bin)),
            mock.patch.object(runner.asyncio, "create_subprocess_exec", return_value=fake_proc),
        ):
            res = await runner.execute_codex_job(
                tool="codex_run",
                args=["exec"],
                cwd=self.root,
                stdin_text=None,
                timeout_sec=30,
                include_git_status=False,
                model="gpt-6.3-astra",
                reasoning_effort="max",
                provider_name=None,
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "failed")
        self.assertTrue(fake_proc.terminated)
        self.assertTrue(any("aborted retries immediately" in err for err in res.get("errors") or []))


if __name__ == "__main__":
    unittest.main()
