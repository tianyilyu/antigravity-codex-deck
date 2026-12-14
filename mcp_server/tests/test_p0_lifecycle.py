"""Offline regressions for session scope, job lifecycle and monitor controls."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest import mock

from test_codex_worker import _FakeProcess

import runner
import server


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.multiple(
            runner, JOBS_DIR=self.root / "jobs", CODEX_SESSIONS_DIR=self.root / "sessions",
            SESSION_POLICY_FILE=self.root / "policy.json", CODEX_BIN=sys.executable,
            _JOBS={}, _PROCS={}, _TASKS={}, _SUMMARY_CACHE=OrderedDict(),
        ))
        self.enterContext(mock.patch.object(server, "DEFAULTS_FILE", self.root / "defaults.json"))
        self.enterContext(mock.patch.object(server, "_with_app_metadata", side_effect=lambda snap: snap))
        self.options = dict(
            tool="codex_run", args=["-c", "pass"], cwd=self.root, stdin_text=None, timeout_sec=0,
            include_git_status=False, model=None, reasoning_effort=None, provider_name=None,
        )

    def job(self, *, cwd=None, status="completed", **fields):
        job = runner._new_job_record("codex_start", cwd or self.root, None, None, None)
        job.update(status=status, **fields)
        runner._persist_job(job)
        return job["job_id"]

    async def test_bulk_actions_intersect_scope_search_and_workspace_beyond_page_limit(self):
        for action in ("archive_completed", "clear_archived", "clear_completed"):
            with self.subTest(action=action):
                workspace = self.root / action
                archived = action == "clear_archived"
                fields = dict(conversation_id="child", root_conversation_id="root", title="Needle", archived=archived)
                targets = {self.job(cwd=workspace / str(i), **fields) for i in range(2)}
                protected = [self.job(cwd=workspace, **(fields | change)) for change in (
                    {"conversation_id": "sibling"}, {"title": "other"}, {"archived": not archived},
                    {"pinned": True}, {"status": "running"},
                )]
                protected.append(self.job(cwd=self.root / "outside", **fields))
                filters = dict(scope="conversation", conversation_id=" child ", root_conversation_id=" root ",
                               cwd_filter=str(workspace), search="NEEDLE", include_archived=True)
                jobs = runner.get_monitor_snapshot(**filters)["jobs"]
                eligible = {j["job_id"] for j in jobs if j["archived"] == archived and not j["pinned"]
                            and j["status"] != "running"}
                self.assertEqual(eligible, targets)
                result = await server.codex_app_manage_sessions(action, limit=1, **filters)
                snap = result.structured_content
                self.assertLessEqual(len(snap["jobs"]), 1)
                self.assertEqual(snap["scope_conversation_id"], "child")
                self.assertEqual(snap["scope_root_conversation_id"], "root")
                self.assertEqual(snap["session_action"]["archived" if action == "archive_completed" else "deleted"], 2)
                for jid in targets:
                    if action == "archive_completed":
                        self.assertTrue(runner._load_job_record(jid)["archived"])
                    else:
                        self.assertIsNone(runner._load_job_record(jid))
                for jid in protected:
                    self.assertEqual(runner._load_job_record(jid)["archived"], not archived if jid == protected[2] else archived)

    def test_bulk_root_legacy_and_missing_scopes(self):
        child = self.job(conversation_id="child", root_conversation_id="root")
        legacy = self.job()
        other = self.job(conversation_id="other")
        for scope in ("workspace", "conversation"):
            self.assertEqual(runner.manage_sessions("clear_completed", scope=scope)["deleted"], 0)
        result = runner.manage_sessions("archive_completed", scope="conversation", root_conversation_id="root")
        self.assertEqual(result["archived"], 1)
        self.assertTrue(runner._JOBS[child]["archived"])
        result = runner.manage_sessions("clear_completed", conversation_id="__unscoped__")
        self.assertEqual(result["deleted"], 1)
        self.assertNotIn(legacy, runner._JOBS)
        self.assertIn(other, runner._JOBS)

    def test_bulk_matches_worktree_aliases_and_canonical_workspace(self):
        repo = self.root / "repo"
        checkout = self.root / ".codex" / "worktrees" / "current" / "repo"
        checkout.mkdir(parents=True)
        (checkout / ".git").write_text(f"gitdir: {repo}/.git/worktrees/current\n")
        self.job(cwd=repo)
        self.job(cwd=checkout)
        self.job(cwd=checkout.parent.parent / "pruned" / "repo")
        outside = self.job(cwd=self.root / "outside")
        filters = dict(scope="workspace", cwd_filter=str(checkout))
        self.assertEqual(len(runner.list_jobs(**filters)), 3)
        self.assertEqual(runner.manage_sessions("clear_completed", **filters)["deleted"], 3)
        self.assertEqual(list(runner._JOBS), [outside])

    async def test_git_and_rollout_finish_before_publication_and_waiters(self):
        entered, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def git(cwd):
            entered.set()
            await release.wait()
            return " M a", [{"path": "a", "status": "M"}], "patch"

        def rollout(job, **kwargs):
            seen.append((job["status"], job["finished_at"]))
            job["changed_files"][0]["added"] = 3

        with (
            mock.patch("asyncio.create_subprocess_exec", return_value=_FakeProcess([])),
            mock.patch.object(runner, "_collect_git_details", side_effect=git),
            mock.patch.object(runner, "_enrich_changed_files_from_rollout", side_effect=rollout),
        ):
            handle = runner.start_codex_background_job(**(self.options | {"include_git_status": True}))
            jid = handle["job_id"]
            await asyncio.wait_for(entered.wait(), 1)
            status = runner.get_job_status(jid)
            self.assertEqual(status["status"], "running")
            self.assertIsNone(status["finished_at"])
            self.assertIsNone(status["exit_code"])
            self.assertEqual(json.loads(Path(handle["log_file"]).read_text())["status"], "running")
            with self.assertRaisesRegex(ValueError, "running"):
                runner.delete_job_files(jid)
            self.assertEqual(runner.manage_sessions("clear_completed")["deleted"], 0)
            waiters = [asyncio.create_task(coro) for coro in (
                runner.wait_for_job(jid), runner.wait_for_jobs([jid]), runner.wait_for_jobs([jid], "all"),
            )]
            await asyncio.sleep(0)
            self.assertFalse(any(w.done() for w in waiters))
            release.set()
            single, first, all_jobs = await asyncio.wait_for(asyncio.gather(*waiters), 1)
        self.assertEqual(seen, [("running", None)])
        for result in (single, first["jobs"][0], all_jobs["jobs"][0]):
            self.assertEqual(result["status"], "completed")
            self.assertIsNotNone(result["finished_at"])
            self.assertEqual(result["changed_files"][0]["added"], 3)
        self.assertEqual(json.loads(Path(handle["log_file"]).read_text())["diff_preview"], "patch")
        self.assertTrue(runner.delete_job_files(jid))
        await asyncio.sleep(0)
        self.assertFalse(Path(handle["log_file"]).exists())

    async def test_terminal_record_with_active_owner_is_protected_until_done(self):
        jid = self.job(status="cancelled", started_at=1)
        ready = self.job(pinned=True)
        release = asyncio.Event()
        task = runner._TASKS[jid] = asyncio.create_task(release.wait())
        waiters = [asyncio.create_task(coro) for coro in (
            runner.wait_for_job(jid), runner.wait_for_jobs([jid]), runner.wait_for_jobs([jid], "all"),
        )]
        await asyncio.sleep(0)
        self.assertFalse(any(w.done() for w in waiters))
        barrier = await runner.wait_for_jobs([ready, jid])
        self.assertEqual(barrier["completed_job_ids"], [ready])
        self.assertEqual(barrier["running_job_ids"], [jid])
        for owner in ("task", "process"):
            with self.subTest(owner=owner):
                self.assertTrue(runner._is_live_running_record(runner._JOBS[jid]))
                with self.assertRaisesRegex(ValueError, "running"):
                    runner.delete_job_files(jid)
                self.assertEqual(runner.manage_sessions("archive_completed")["archived"], 0)
                self.assertEqual(runner.manage_sessions("clear_completed")["deleted"], 0)
                self.assertEqual(runner.apply_session_retention({"retention_mode": "auto_prune"})["deleted"], 0)
            if owner == "task":
                release.set()
                await asyncio.gather(task, *waiters)
                runner._PROCS[jid] = _FakeProcess([])
        runner._PROCS.pop(jid)
        self.assertTrue(runner.delete_job_files(jid))

    async def test_cancel_during_finalization_keeps_cancelled_status(self):
        entered = asyncio.Event()

        async def git(cwd):
            entered.set()
            await asyncio.Event().wait()

        with (
            mock.patch("asyncio.create_subprocess_exec", return_value=_FakeProcess([])),
            mock.patch.object(runner, "_collect_git_details", side_effect=git),
        ):
            handle = runner.start_codex_background_job(**(self.options | {"include_git_status": True}))
            await asyncio.wait_for(entered.wait(), 1)
            result = await runner.cancel_job(handle["job_id"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(json.loads(Path(handle["log_file"]).read_text())["status"], "cancelled")
        self.assertFalse(runner._PROCS or runner._TASKS)

    async def test_cancel_before_launch_cleans_provider_and_never_spawns(self):
        tmp = mock.Mock()
        with mock.patch("asyncio.create_subprocess_exec") as launch:
            handle = runner.start_codex_background_job(**self.options, tmp_dir=tmp)
            result = await runner.cancel_job(handle["job_id"])
        launch.assert_not_awaited()
        tmp.cleanup.assert_called_once()
        self.assertTrue(result["ok"])
        self.assertEqual(json.loads(Path(handle["log_file"]).read_text())["status"], "cancelled")

    def test_mode_directives_preserve_the_callers_format_and_scope_the_edit_contract(self):
        for mode in ("edit", "readonly", "review"):
            with self.subTest(mode=mode):
                prompt, note = server._build_prompt_with_directive("  Return JSON only.  ", mode=mode)
                self.assertEqual(prompt, f"{note}\n\nReturn JSON only.")
                for term in ("concise", "factual", "contrastive filler", "apologies", "praise", "reproduced",
                             "inferred", "unverified", "minimal", "idiomatic", "speculative wrappers",
                             "error handling", "failure boundaries", "caller", "output format"):
                    self.assertIn(term, note)
                for term in ("modified file paths", "summary of changes", "verification command exit status"):
                    self.assertEqual(term in note, mode == "edit")
                self.assertEqual(note == server.ANTI_HEDGING_DIRECTIVE, mode == "edit")

    async def test_run_start_and_resumes_send_the_recorded_directive(self):
        with (
            mock.patch.object(server, "execute_codex_job", return_value={}) as run,
            mock.patch.object(server, "start_codex_background_job", return_value={}) as start,
        ):
            for tool, launch, resume in (
                (server.codex_run, run, False), (server.codex_start, start, False),
                (server.codex_reply, run, True), (server.codex_reply_start, start, True),
            ):
                for sandbox in ("workspace-write", "read-only"):
                    with self.subTest(tool=tool.__name__, sandbox=sandbox):
                        extra = {"thread_id": "thread_12345"} if resume else {}
                        await tool(prompt="  Report findings  ", cwd=str(self.root), sandbox=sandbox, **extra)
                        kwargs = launch.call_args.kwargs
                        tag = "FOLLOW-UP" if resume else "TASK"
                        note = kwargs["directive_note"]
                        self.assertEqual(kwargs["stdin_text"], f"{note}\n\n[{tag}]\nReport findings")
                        self.assertEqual("modified file paths" in note, sandbox == "workspace-write")
                        self.assertIn(f'sandbox_mode="{sandbox}"', kwargs["args"])

    async def test_review_uses_read_only_and_only_records_actual_stdin(self):
        with mock.patch.object(server, "execute_codex_job", return_value={}) as run:
            for options in ({}, {"base_branch": "main"}, {"commit": "abc123"}, {"prompt": "check the diff"}):
                with self.subTest(options=options):
                    await server.codex_review(cwd=str(self.root), **options)
                    kwargs = run.call_args.kwargs
                    self.assertEqual(kwargs["sandbox"], "read-only")
                    self.assertIn('sandbox_mode="read-only"', kwargs["args"])
                    self.assertFalse(kwargs["include_git_status"])
                    note = kwargs["directive_note"]
                    if "prompt" in options:
                        self.assertIn("unverified", note)
                        self.assertNotIn("modified file paths", note)
                        self.assertEqual(kwargs["stdin_text"], f"{note}\n\n[REVIEW FOCUS]\ncheck the diff")
                    else:
                        self.assertEqual(note, "")
                        self.assertIsNone(kwargs["stdin_text"])
        rec = runner._new_job_record("codex_review", self.root, None, None, None)
        self.assertEqual(json.loads(Path(rec["log_file"]).read_text())["sandbox"], "read-only")

    async def test_legacy_review_continuations_cannot_escalate_sandbox(self):
        for index, sandbox in enumerate((None, "workspace-write", "read-only")):
            with self.subTest(sandbox=sandbox):
                thread_id = f"thread_review_{index}"
                jid = self.job(tool="codex_review", thread_id=thread_id, conversation_id="original")
                prior = runner._JOBS.pop(jid)
                if sandbox is None:
                    prior.pop("sandbox")
                else:
                    prior["sandbox"] = sandbox
                runner._persist_job(prior)
                self.assertEqual(runner.get_job_status(jid)["sandbox"], "read-only")
                with (
                    mock.patch.object(runner, "get_job_status", return_value=prior),
                    mock.patch.object(server, "codex_reply_start", return_value='{"ok":true}') as reply,
                ):
                    await server._steer_job_impl(jid, "continue")
                    self.assertEqual(reply.await_args.kwargs["sandbox"], "read-only")
                with (
                    mock.patch.object(server, "execute_codex_job", return_value={}) as run,
                    mock.patch.object(server, "start_codex_background_job", return_value={}) as start,
                ):
                    await server.codex_reply(thread_id, "continue", str(self.root))
                    await server.codex_reply_start(thread_id, "continue", str(self.root), conversation_id="new")
                    for launch in (run, start):
                        kwargs = launch.call_args.kwargs
                        self.assertEqual(kwargs["sandbox"], "read-only")
                        self.assertIn('sandbox_mode="read-only"', kwargs["args"])
                        self.assertNotIn("modified file paths", kwargs["stdin_text"])

    async def test_steer_rejects_unknown_and_threadless_jobs_before_cancellation(self):
        with mock.patch.object(runner, "cancel_job") as cancel, mock.patch.object(server, "codex_reply_start") as reply:
            for jid in ("f" * 12, self.job(status="running"), self.job(status="running", thread_id="  ")):
                result = await server.codex_app_steer(jid, "continue")
                self.assertTrue(result.is_error)
                self.assertRegex(result.structured_content["error"], "Unknown job_id|thread_id")
            cancel.assert_not_awaited()
            reply.assert_not_awaited()

    async def test_steer_reports_failed_cancellation_and_launch_errors(self):
        jid = self.job(status="running", thread_id="thread_12345")
        with (
            mock.patch.object(runner, "cancel_job", return_value={"ok": False, "error": "cannot cancel"}),
            mock.patch.object(server, "codex_reply_start") as reply,
        ):
            failure = await server.codex_app_steer(jid, "continue")
            self.assertTrue(failure.is_error)
            self.assertIn("cannot cancel", failure.content[0].text)
            reply.assert_not_awaited()
        for outcome in ({"ok": False, "error": "at capacity"}, {"ok": False, "job_id": jid}, {"ok": True}):
            with mock.patch.object(server, "_steer_job_impl", return_value=outcome):
                result = await server.codex_app_steer(jid, "continue")
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content["error"], result.content[0].text)
                self.assertIn(outcome.get("error", "Steering failed"), result.content[0].text)

    async def test_app_cancel_reports_unknown_orphan_finished_and_live_outcomes(self):
        orphan = self.job(status="running")
        runner._JOBS.pop(orphan)
        for jid, status, ok in (("0" * 12, None, False), (orphan, "running", False),
                                (self.job(), "completed", True), (self.job(status="running"), "cancelled", True)):
            with self.subTest(status=status):
                result = await server.codex_app_cancel(jid)
                outcome = result.structured_content["cancel_result"]
                self.assertEqual(result.is_error, not ok)
                self.assertEqual(outcome["ok"], ok)
                self.assertEqual(outcome.get("status"), status)
                self.assertEqual(result.content[0].text, status if ok else outcome["error"])

    async def test_deadline_covers_each_blocking_pipe_and_process_wait(self):
        for stage in ("stdin", "stdout", "stderr", "wait"):
            with self.subTest(stage=stage):
                proc = _FakeProcess([], hang=stage != "stderr")
                proc.stderr = asyncio.StreamReader()
                if stage == "stdin":
                    proc.stdin.drain = asyncio.Event().wait
                if stage == "stdout":
                    proc.stdout = asyncio.StreamReader()
                before = asyncio.all_tasks()
                with mock.patch("asyncio.create_subprocess_exec", return_value=proc):
                    options = self.options | {"timeout_sec": 0.03, "stdin_text": "prompt"}
                    result = await asyncio.wait_for(runner.execute_codex_job(**options), timeout=1)
                self.assertEqual(result["status"], "timed_out")
                self.assertIn("timed out", result["errors"][-1])
                self.assertTrue(proc.stdin.closed)
                self.assertIsNotNone(proc.returncode)
                if stage != "stderr":
                    self.assertTrue(proc.terminated)
                self.assertFalse(runner._PROCS)
                self.assertFalse(asyncio.all_tasks() - before)

    async def test_deadline_is_shared_across_drain_and_stdout(self):
        proc = _FakeProcess([], line_delay=0.08)
        proc.stdin.drain = lambda: asyncio.sleep(0.08)
        with mock.patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await runner.execute_codex_job(**(self.options | {"timeout_sec": 0.12, "stdin_text": "prompt"}))
        self.assertEqual(result["status"], "timed_out")
        self.assertTrue(proc.killed)

    async def test_termination_grace_and_escalation_reap_process(self):
        for stubborn in (False, True):
            with self.subTest(stubborn=stubborn):
                proc = _FakeProcess([], hang=True)
                proc.terminate = mock.Mock(wraps=None if stubborn else proc.terminate)
                proc.wait = mock.AsyncMock(wraps=proc.wait)
                await asyncio.wait_for(runner._terminate_process(proc, runner.time.monotonic() + 0.05), 1)
                proc.terminate.assert_called_once()
                self.assertEqual(proc.killed, stubborn)
                self.assertEqual(proc.returncode, -9 if stubborn else -15)
                self.assertEqual(proc.wait.await_count, 2 if stubborn else 1)

    async def test_stream_failure_and_cancellation_leave_no_reader_task(self):
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                proc = _FakeProcess([], hang=True)
                started, stopped = asyncio.Event(), asyncio.Event()

                async def read(size):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()

                async def fail():
                    await started.wait()
                    raise BrokenPipeError("stream failure")

                proc.stderr.read = read
                if not cancel:
                    proc.stdout.readline = fail
                with mock.patch("asyncio.create_subprocess_exec", return_value=proc):
                    task = asyncio.create_task(runner.execute_codex_job(**self.options))
                    await asyncio.wait_for(started.wait(), 1)
                    if cancel:
                        task.cancel()
                    with self.assertRaises(asyncio.CancelledError if cancel else BrokenPipeError):
                        await asyncio.wait_for(task, 1)
                self.assertTrue(stopped.is_set())
                self.assertTrue(proc.terminated)
                self.assertFalse(runner._PROCS)

    async def test_stderr_retains_only_bounded_tail_and_drains_large_real_output(self):
        stream = asyncio.StreamReader()
        stream.feed_data(b"old" + b"a" * 100000 + b"end")
        stream.feed_eof()
        tail = await runner._read_stderr(stream)
        self.assertEqual(tail, "a" * (65536 - 3) + "end")
        code = "import sys; sys.stderr.write('x' * 500000 + 'last-line'); sys.exit(7)"
        result = await asyncio.wait_for(runner.execute_codex_job(**(self.options | {"args": ["-c", code]})), 5)
        self.assertEqual(result["exit_code"], 7)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["stderr_tail"], "x" * 1491 + "last-line")

    async def test_initial_json_failure_never_registers_or_starts_job(self):
        with (
            mock.patch.object(runner, "_atomic_write", side_effect=OSError("no space")),
            mock.patch("asyncio.create_subprocess_exec") as spawn,
        ):
            with self.assertRaisesRegex(OSError, "no space"):
                await runner.execute_codex_job(**self.options)
            with self.assertRaisesRegex(OSError, "no space"):
                runner.start_codex_background_job(**self.options)
            spawn.assert_not_awaited()
        self.assertFalse(runner._JOBS or runner._SUMMARY_CACHE or runner._TASKS or runner._PROCS)
        self.assertEqual(runner.list_jobs(), [])

    async def test_final_markdown_failure_keeps_json_cache_and_warning(self):
        write = runner._atomic_write
        exported = []

        def fail_export(path, text):
            if path.suffix == ".md" and "completed" in text:
                exported.append(runner._SUMMARY_CACHE[path.stem][2]["status"])
                raise OSError("markdown write denied")
            write(path, text)

        with (
            mock.patch.object(runner, "_atomic_write", side_effect=fail_export),
            mock.patch("asyncio.create_subprocess_exec", return_value=_FakeProcess([])),
        ):
            result = await runner.execute_codex_job(**self.options)
        self.assertEqual(exported, ["completed"])
        self.assertTrue(result["ok"])
        self.assertIn("markdown write denied", result["errors"][0])
        saved = json.loads(Path(result["log_file"]).read_text())
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["errors"], result["errors"])
        self.assertEqual(runner._SUMMARY_CACHE[result["job_id"]][2]["status"], "completed")

    async def test_secondary_failures_preserve_exit_status_and_persist_diagnostics(self):
        for rc in (0, 5):
            with (
                self.subTest(rc=rc),
                mock.patch("asyncio.create_subprocess_exec", return_value=_FakeProcess([], returncode=rc)),
                mock.patch.object(runner, "_collect_git_details", side_effect=OSError("git missing")),
                mock.patch.object(runner, "_enrich_changed_files_from_rollout", side_effect=ValueError("bad rollout")),
                mock.patch.object(runner, "apply_session_retention", side_effect=RuntimeError("policy error")),
                mock.patch.object(runner, "_render_markdown_log", side_effect=ValueError("bad markdown")),
            ):
                handle = runner.start_codex_background_job(**(self.options | {"include_git_status": True}))
                result = await runner.wait_for_job(handle["job_id"])
                self.assertEqual(result["status"], "completed" if rc == 0 else "failed")
                self.assertEqual(result["exit_code"], rc)
                saved = json.loads(Path(handle["log_file"]).read_text())
                self.assertEqual(saved["status"], result["status"])
                self.assertEqual(saved["errors"], result["errors"])
                for message in ("git missing", "bad rollout", "policy error", "bad markdown"):
                    self.assertEqual(sum(message in warning for warning in result["errors"]), 1)
