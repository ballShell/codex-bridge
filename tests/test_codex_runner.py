from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import codex_runner  # noqa: E402
from codex_runner import (  # noqa: E402
    CodexRunnerError,
    CodexTaskManager,
    check_auth_state,
    check_status,
    inspect_git_repo,
    parse_jsonl_output,
    resolve_codex_bin,
    validate_cwd,
    validate_sandbox,
)

FAKE_CODEX = str(REPO_ROOT / "tests" / "fake_codex.py")


class TestRunnerFoundation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validate_cwd_rejects_missing_dir(self) -> None:
        with self.assertRaises(CodexRunnerError):
            validate_cwd("/path/that/does/not/exist/codex-bridge-xyz")

    def test_validate_cwd_rejects_file_path(self) -> None:
        file_path = self.tmpdir / "not_a_dir.txt"
        file_path.write_text("hello", encoding="utf-8")
        with self.assertRaises(CodexRunnerError):
            validate_cwd(str(file_path))

    def test_validate_sandbox_blocks_danger_by_default(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_BRIDGE_ALLOW_DANGER_SANDBOX", None)
            self.assertEqual(validate_sandbox("workspace-write"), "workspace-write")
            self.assertEqual(validate_sandbox("read-only"), "read-only")
            with self.assertRaises(CodexRunnerError):
                validate_sandbox("danger-full-access")

    def test_validate_sandbox_allows_danger_with_opt_in(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_BRIDGE_ALLOW_DANGER_SANDBOX": "1"}):
            self.assertEqual(validate_sandbox("danger-full-access"), "danger-full-access")

    def test_validate_sandbox_rejects_unknown_mode(self) -> None:
        with self.assertRaises(CodexRunnerError):
            validate_sandbox("arbitrary-mode")

    def test_resolve_codex_bin_uses_codex_bin_override(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_BIN": FAKE_CODEX}, clear=False):
            self.assertEqual(resolve_codex_bin(), FAKE_CODEX)
        with mock.patch.dict(os.environ, {"CODEX_BIN": "/nonexistent/codex-xyz"}, clear=False):
            self.assertIsNone(resolve_codex_bin())

    def test_windows_codex_discovery_parses_npm_cmd_shim(self) -> None:
        shim_dir = self.tmpdir / "npm bin"
        shim_dir.mkdir()
        entry = shim_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        entry.parent.mkdir(parents=True)
        entry.write_text("process.exit(0)\n", encoding="utf-8")
        shim = shim_dir / "codex.cmd"
        shim.write_text('@ECHO OFF\r\n"%_prog%" "%~dp0\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n', encoding="utf-8")
        env = {"CODEX_BIN": str(shim), "PATH": str(shim_dir) + os.pathsep + os.environ.get("PATH", "")}
        with mock.patch.object(codex_runner, "_is_windows", return_value=True):
            command = codex_runner.resolve_codex_command(env)
        self.assertIsNotNone(command)
        self.assertTrue(command[0].lower().endswith("node"))
        self.assertEqual(Path(command[1]), entry)

    def test_pid_liveness_uses_windows_process_query(self) -> None:
        with mock.patch.object(codex_runner, "_is_windows", return_value=True), mock.patch("ctypes.WinDLL", create=True) as win_dll:
            kernel = win_dll.return_value
            kernel.OpenProcess.return_value = 7
            kernel.GetExitCodeProcess.return_value = 1
            kernel.GetExitCodeProcess.side_effect = lambda handle, code: setattr(code._obj, "value", 259) or 1
            self.assertTrue(codex_runner._is_pid_alive(1234))
            kernel.CloseHandle.assert_called_once_with(7)

    def test_windows_terminate_process_group_uses_taskkill_with_fallback(self) -> None:
        # 1. Job Object takes priority and terminates the full process tree cleanly
        job_proc = mock.MagicMock()
        job_proc.pid = 4320
        job_proc._codex_win_job = 99
        with (
            mock.patch.object(codex_runner, "_is_windows", return_value=True),
            mock.patch("ctypes.WinDLL", create=True) as win_dll,
            mock.patch.object(codex_runner.subprocess, "run") as run_mock,
        ):
            kernel = win_dll.return_value
            kernel.TerminateJobObject.return_value = 1
            self.assertTrue(codex_runner._terminate_process_group(job_proc, grace_seconds=0.5))
            kernel.TerminateJobObject.assert_called_once_with(99, 1)
            kernel.CloseHandle.assert_called_once_with(99)
            run_mock.assert_not_called()

        # 2. Without a Job Object, taskkill /PID <pid> /T /F terminates the tree
        fake_proc = mock.MagicMock()
        fake_proc.pid = 4321
        fake_proc._codex_win_job = None
        fake_proc.poll.return_value = None
        with (
            mock.patch.object(codex_runner, "_is_windows", return_value=True),
            mock.patch.object(codex_runner.subprocess, "run", return_value=mock.MagicMock(returncode=0)) as run_mock,
        ):
            self.assertTrue(codex_runner._terminate_process_group(fake_proc, grace_seconds=0.5))
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args.args[0], ["taskkill", "/PID", "4321", "/T", "/F"])

        # 3. If both Job Object and taskkill fail, kill root best-effort and return False (tree unconfirmed)
        with (
            mock.patch.object(codex_runner, "_is_windows", return_value=True),
            mock.patch.object(codex_runner.subprocess, "run", side_effect=OSError("taskkill missing")),
        ):
            self.assertFalse(codex_runner._terminate_process_group(fake_proc, grace_seconds=0.2))
            fake_proc.kill.assert_called_once()

    def test_check_status_detects_custom_provider_without_oauth_login(self) -> None:
        codex_home = self.tmpdir / "codex_home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            '# custom setup\nmodel_provider = "custom"\nmodel = "gpt-6"\n\n[model_providers.custom]\nenv_key = "CUSTOM_KEY"\n',
            encoding="utf-8",
        )
        env = {
            "CODEX_BIN": FAKE_CODEX,
            "CODEX_HOME": str(codex_home),
            "FAKE_CODEX_LOGIN_STATUS": "Not logged in",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("OPENAI_API_KEY", None)
            res = check_status(cwd=str(self.tmpdir))

        self.assertTrue(res["binary_found"])
        self.assertFalse(res["oauth_logged_in"])
        self.assertTrue(res["custom_provider_configured"])
        self.assertEqual(res["model_provider"], "custom")
        self.assertTrue(res["auth_ready"])
        self.assertFalse(res["git"]["is_git_repo"])
        self.assertNotIn("sk-", json.dumps(res))

    def test_check_auth_state_never_leaks_api_key(self) -> None:
        codex_home = self.tmpdir / "empty_codex_home"
        codex_home.mkdir()
        secret = "sk-test-secret-do-not-leak-12345"
        env = {
            "CODEX_HOME": str(codex_home),
            "OPENAI_API_KEY": secret,
            "FAKE_CODEX_LOGIN_STATUS": "Not logged in",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            auth = check_auth_state(FAKE_CODEX)

        self.assertTrue(auth["api_key_env_set"])
        self.assertTrue(auth["auth_ready"])
        self.assertFalse(auth["oauth_logged_in"])
        self.assertNotIn(secret, json.dumps(auth))
        self.assertNotIn("sk-", json.dumps(auth))

    def test_inspect_git_repo_reports_branch_and_dirty_state(self) -> None:
        repo = self.tmpdir / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
        (repo / "tracked.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "tracked.txt"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        clean_info = inspect_git_repo(repo)
        self.assertTrue(clean_info["is_git_repo"])
        self.assertEqual(clean_info["branch"], "main")
        self.assertFalse(clean_info["dirty"])
        self.assertEqual(clean_info["dirty_count"], 0)

        (repo / "tracked.txt").write_text("v2\n", encoding="utf-8")
        dirty_info = inspect_git_repo(repo)
        self.assertTrue(dirty_info["dirty"])
        self.assertEqual(dirty_info["dirty_count"], 1)

    def test_parse_jsonl_output_ignores_malformed_lines(self) -> None:
        raw = (
            '{"type":"thread.started","thread_id":"thr_123"}\n'
            "NOT_JSON\n"
            '{"type":"item.completed","item":{"type":"agent_message","text":"Plan ready"}}\n'
            '{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}\n'
        )
        parsed = parse_jsonl_output(raw)
        self.assertEqual(parsed["session_id"], "thr_123")
        self.assertEqual(parsed["usage"]["output_tokens"], 5)
        self.assertEqual(parsed["agent_text"], "Plan ready")
        self.assertEqual(parsed["events_count"], 3)

    def test_check_status_when_binary_missing_and_unauthenticated(self) -> None:
        codex_home = self.tmpdir / "empty_home"
        codex_home.mkdir()
        env = {
            "CODEX_BIN": "/nonexistent/codex-bin",
            "CODEX_HOME": str(codex_home),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("OPENAI_API_KEY", None)
            res = check_status(cwd=str(self.tmpdir))

        self.assertFalse(res["binary_found"])
        self.assertIsNone(res["version"])
        self.assertFalse(res["auth_ready"])
        self.assertIsNotNone(res["remediation"])

    def test_parse_jsonl_output_extracts_errors_and_content_blocks(self) -> None:
        raw = (
            '{"type":"thread.started","thread_id":"thr_456"}\n'
            '{"type":"item.completed","item":{"type":"agent_message","content":[{"text":"Line 1"},{"text":"Line 2"}]}}\n'
            '{"type":"turn.failed","error":{"message":"sandbox denied"}}\n'
        )
        parsed = parse_jsonl_output(raw)
        self.assertEqual(parsed["session_id"], "thr_456")
        self.assertEqual(parsed["agent_text"], "Line 1\nLine 2")
        self.assertEqual(parsed["errors"], ["sandbox denied"])

    def test_fake_codex_executable_directly(self) -> None:
        proc = subprocess.run([FAKE_CODEX, "--version"], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("codex-cli", proc.stdout)


class TestCodexTaskManager(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.data_dir = self.tmpdir / "plugin_data"
        self.args_file = self.tmpdir / "fake_codex_args.jsonl"
        self.manager = CodexTaskManager(data_dir=self.data_dir)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "CODEX_BIN": FAKE_CODEX,
                "FAKE_CODEX_ARGS_FILE": str(self.args_file),
            },
            clear=False,
        )
        self._env_patch.start()
        for key in (
            "CODEX_BRIDGE_ALLOW_DANGER_SANDBOX",
            "FAKE_CODEX_FAIL_MODE",
            "FAKE_CODEX_SLEEP",
            "FAKE_CODEX_WRITE_FILE",
            "FAKE_CODEX_WRITE_CONTENT",
            "FAKE_CODEX_EMPTY_OUTPUT",
            "FAKE_CODEX_SESSION_ID",
        ):
            os.environ.pop(key, None)

    def tearDown(self) -> None:
        try:
            if hasattr(self.manager, "shutdown"):
                self.manager.shutdown(terminate_running=True)
        finally:
            self._env_patch.stop()
            self._tmp.cleanup()

    def _init_git_repo(self, name: str = "repo") -> Path:
        repo = self.tmpdir / name
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
        (repo / "tracked.txt").write_text("initial\n", encoding="utf-8")
        subprocess.run(["git", "add", "tracked.txt"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
        return repo

    def _read_invocations(self) -> list[dict]:
        if not self.args_file.exists():
            return []
        lines = self.args_file.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def _flag_value(self, argv: list[str], *flags: str) -> str | None:
        for idx, token in enumerate(argv[:-1]):
            if token in flags:
                return argv[idx + 1]
        return None

    def test_run_plan_enforces_readonly_and_captures_session_id(self) -> None:
        plain_dir = self.tmpdir / "plain_project"
        plain_dir.mkdir()

        res = self.manager.run_plan(
            prompt="Design the API module",
            cwd=str(plain_dir),
            model="gpt-5.4",
            reasoning_effort="high",
            images=["diagram.png"],
        )

        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["sandbox"], "read-only")
        self.assertEqual(res["session_id"], "thr_fake_001")
        self.assertIn("Design the API module", res["summary"])
        self.assertEqual(res["usage"], {"input_tokens": 120, "output_tokens": 45})
        self.assertIsNone(res["error"])

        invocations = self._read_invocations()
        self.assertEqual(len(invocations), 1)
        argv = invocations[0]["argv"]
        self.assertEqual(argv[0], "exec")
        self.assertIn("--json", argv)
        self.assertIn("--skip-git-repo-check", argv)
        self.assertNotIn("--ephemeral", argv)
        self.assertEqual(self._flag_value(argv, "-s", "--sandbox"), "read-only")
        self.assertEqual(self._flag_value(argv, "-C", "--cd"), str(plain_dir.resolve()))
        self.assertIsNotNone(self._flag_value(argv, "-o", "--output-last-message"))
        self.assertEqual(self._flag_value(argv, "-m", "--model"), "gpt-5.4")
        self.assertEqual(self._flag_value(argv, "-i", "--image"), "diagram.png")
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertEqual(argv[-2], "--")
        self.assertTrue(argv[-1].startswith("Design the API module"))
        self.assertIn("[Execution Time Budget — Soft Constraint]", argv[-1])

        repo = self._init_git_repo("git_plan_repo")
        res_git = self.manager.run_plan(prompt="Inspect repo", cwd=str(repo))
        self.assertEqual(res_git["status"], "completed")
        git_argv = self._read_invocations()[1]["argv"]
        self.assertNotIn("--skip-git-repo-check", git_argv)

    def test_run_exec_fresh_and_git_diff_delta(self) -> None:
        repo = self._init_git_repo("diff_repo")
        (repo / "pre.txt").write_text("dirty before run\n", encoding="utf-8")

        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_WRITE_FILE": "new.txt",
                "FAKE_CODEX_WRITE_CONTENT": "line 1\nline 2\n",
            },
        ):
            res = self.manager.run_exec(
                prompt="Create new.txt",
                cwd=str(repo),
            )

        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["sandbox"], "workspace-write")
        self.assertEqual(res["session_id"], "thr_fake_001")
        self.assertEqual(res["changed_files"], ["new.txt"])
        self.assertNotIn("pre.txt", res["changed_files"])
        self.assertEqual(res["pre_existing_dirty_files"], ["pre.txt"])
        self.assertTrue(res["diff_stat"])
        self.assertIn("new.txt", res["diff_stat"])
        self.assertNotIn("pre.txt", res["diff_stat"])

    def test_run_exec_tracks_tracked_modifications_without_blaming_preexisting(self) -> None:
        repo = self._init_git_repo("tracked_diff_repo")
        (repo / "pre.txt").write_text("preexisting untracked\n", encoding="utf-8")

        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_WRITE_FILE": "tracked.txt",
                "FAKE_CODEX_WRITE_CONTENT": "initial\nadded line\n",
            },
        ):
            res = self.manager.run_exec(prompt="Update tracked.txt", cwd=str(repo))

        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["changed_files"], ["tracked.txt"])
        self.assertEqual(res["pre_existing_dirty_files"], ["pre.txt"])
        self.assertIn("tracked.txt", res["diff_stat"])
        self.assertNotIn("pre.txt", res["diff_stat"])

    def test_run_exec_detects_further_modification_to_preexisting_dirty_file(self) -> None:
        repo = self._init_git_repo("reedit_repo")
        (repo / "pre.txt").write_text("before\n", encoding="utf-8")

        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_WRITE_FILE": "pre.txt",
                "FAKE_CODEX_WRITE_CONTENT": "modified during run\n",
            },
        ):
            res = self.manager.run_exec(prompt="Edit pre.txt", cwd=str(repo))

        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["changed_files"], ["pre.txt"])
        self.assertEqual(res["pre_existing_dirty_files"], [])

    def test_run_exec_resume_passes_sandbox_via_config_and_handles_failure(self) -> None:
        repo = self._init_git_repo("resume_repo")

        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_WRITE_FILE": "resumed.txt",
                "FAKE_CODEX_WRITE_CONTENT": "implemented\n",
            },
        ):
            res = self.manager.run_exec(
                prompt="Implement approved plan",
                cwd=str(repo),
                session_id="thr_plan_789",
            )

        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["session_id"], "thr_plan_789")
        self.assertFalse(res["resume_failed"])
        self.assertEqual(res["changed_files"], ["resumed.txt"])

        invocations = self._read_invocations()
        self.assertEqual(len(invocations), 1)
        argv = invocations[0]["argv"]
        self.assertEqual(argv[:3], ["exec", "resume", "thr_plan_789"])
        self.assertEqual(invocations[0]["cwd"], str(repo.resolve()))
        self.assertNotIn("-s", argv)
        self.assertNotIn("--sandbox", argv)
        self.assertNotIn("-C", argv)
        self.assertNotIn("--cd", argv)
        self.assertIn('sandbox_mode="workspace-write"', argv)

        with mock.patch.dict(os.environ, {"FAKE_CODEX_FAIL_MODE": "resume"}):
            failed = self.manager.run_exec(
                prompt="Continue plan",
                cwd=str(repo),
                session_id="thr_missing",
            )

        self.assertEqual(failed["status"], "failed")
        self.assertTrue(failed["resume_failed"])
        self.assertTrue(failed["error"])
        self.assertTrue(failed["hint"])
        self.assertIn("fresh", failed["hint"].lower())

    def test_run_exec_wait_timeout_transitions_to_poll_and_completes(self) -> None:
        repo = self._init_git_repo("poll_repo")

        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_SLEEP": "0.6",
                "FAKE_CODEX_WRITE_FILE": "async_out.txt",
            },
        ):
            initial = self.manager.run_exec(
                prompt="Long background job",
                cwd=str(repo),
                wait_seconds=0,
            )

        self.assertEqual(initial["status"], "running")
        task_id = initial["task_id"]
        self.assertTrue(task_id)
        task_file = self.data_dir / "tasks" / f"{task_id}.json"
        self.assertTrue(task_file.is_file())
        persisted_start = json.loads(task_file.read_text(encoding="utf-8"))
        self.assertEqual(persisted_start["status"], "running")

        time.sleep(0.15)
        mid = self.manager.poll_task(task_id, wait_seconds=0)
        self.assertIn(mid["status"], ("running", "completed"))
        if mid["status"] == "running":
            self.assertGreaterEqual(mid["progress_events"], 1)

        final = self.manager.poll_task(task_id, wait_seconds=5)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["task_id"], task_id)
        self.assertEqual(final["changed_files"], ["async_out.txt"])

        persisted_end = json.loads(task_file.read_text(encoding="utf-8"))
        self.assertEqual(persisted_end["status"], "completed")

        # Test explicit async_mode=True as well
        with mock.patch.dict(os.environ, {"FAKE_CODEX_SLEEP": "0.2"}):
            async_res = self.manager.run_exec(
                prompt="Async job",
                cwd=str(repo),
                async_mode=True,
                wait_seconds=30,
            )
            self.assertEqual(async_res["status"], "running")
            done = self.manager.poll_task(async_res["task_id"], wait_seconds=5)
            self.assertEqual(done["status"], "completed")

    def test_run_review_avoids_mutually_exclusive_prompt_with_target(self) -> None:
        repo = self._init_git_repo("review_repo")

        res_uncommitted = self.manager.run_review(cwd=str(repo), mode="uncommitted")
        self.assertEqual(res_uncommitted["status"], "completed")
        self.assertFalse(res_uncommitted["routed_via_exec"])

        res_target_prompt = self.manager.run_review(
            cwd=str(repo),
            mode="uncommitted",
            prompt="focus on auth",
        )
        self.assertEqual(res_target_prompt["status"], "completed")
        self.assertTrue(res_target_prompt["routed_via_exec"])
        self.assertIn("focus on auth", res_target_prompt["summary"])

        res_custom = self.manager.run_review(
            cwd=str(repo),
            mode="custom",
            prompt="audit error handling",
        )
        self.assertEqual(res_custom["status"], "completed")
        self.assertFalse(res_custom["routed_via_exec"])

        res_base = self.manager.run_review(
            cwd=str(repo),
            mode="base",
            base_branch="main",
            model="gpt-5.4",
        )
        self.assertEqual(res_base["status"], "completed")
        self.assertFalse(res_base["routed_via_exec"])

        res_commit = self.manager.run_review(
            cwd=str(repo),
            mode="commit",
            commit_sha="HEAD",
            title="Initial commit",
        )
        self.assertEqual(res_commit["status"], "completed")
        self.assertFalse(res_commit["routed_via_exec"])

        invocations = self._read_invocations()
        self.assertEqual(len(invocations), 5)

        argv_uncommitted = invocations[0]["argv"]
        self.assertEqual(argv_uncommitted[:2], ["exec", "review"])
        self.assertEqual(invocations[0]["cwd"], str(repo.resolve()))
        self.assertIn("--json", argv_uncommitted)
        self.assertIn("--uncommitted", argv_uncommitted)
        self.assertEqual(self._flag_value(argv_uncommitted, "-c"), 'sandbox_mode="read-only"')
        self.assertNotIn("-s", argv_uncommitted)
        self.assertNotIn("-C", argv_uncommitted)

        argv_fallback = invocations[1]["argv"]
        self.assertEqual(argv_fallback[0], "exec")
        self.assertNotEqual(argv_fallback[1], "review")
        self.assertEqual(self._flag_value(argv_fallback, "-s", "--sandbox"), "read-only")
        self.assertEqual(self._flag_value(argv_fallback, "-C", "--cd"), str(repo.resolve()))
        self.assertIn("focus on auth", argv_fallback[-1])
        self.assertIn("uncommitted", argv_fallback[-1].lower())

        argv_custom = invocations[2]["argv"]
        self.assertEqual(argv_custom[:2], ["exec", "review"])
        self.assertEqual(self._flag_value(argv_custom, "-c"), 'sandbox_mode="read-only"')
        self.assertTrue(argv_custom[-1].startswith("audit error handling"))
        self.assertIn("[Execution Time Budget — Soft Constraint]", argv_custom[-1])
        self.assertNotIn("--uncommitted", argv_custom)
        self.assertNotIn("--base", argv_custom)
        self.assertNotIn("--commit", argv_custom)

        argv_base = invocations[3]["argv"]
        self.assertEqual(argv_base[:2], ["exec", "review"])
        self.assertEqual(self._flag_value(argv_base, "-c"), 'sandbox_mode="read-only"')
        self.assertEqual(self._flag_value(argv_base, "--base"), "main")
        self.assertEqual(self._flag_value(argv_base, "-m", "--model"), "gpt-5.4")

        argv_commit = invocations[4]["argv"]
        self.assertEqual(argv_commit[:2], ["exec", "review"])
        self.assertEqual(self._flag_value(argv_commit, "-c"), 'sandbox_mode="read-only"')
        self.assertEqual(self._flag_value(argv_commit, "--commit"), "HEAD")
        self.assertEqual(self._flag_value(argv_commit, "--title"), "Initial commit")

    def test_run_exec_rejects_danger_sandbox_and_empty_output_falls_back(self) -> None:
        repo = self._init_git_repo("guard_repo")
        with self.assertRaises(CodexRunnerError):
            self.manager.run_exec(
                prompt="Run unsafe",
                cwd=str(repo),
                sandbox="danger-full-access",
            )
        with self.assertRaises(CodexRunnerError):
            self.manager.run_exec(
                prompt="Resume unsafe",
                cwd=str(repo),
                session_id="thr_123",
                sandbox="danger-full-access",
            )

        with mock.patch.dict(os.environ, {"FAKE_CODEX_EMPTY_OUTPUT": "1"}):
            res = self.manager.run_exec(prompt="Fallback text test", cwd=str(repo))
        self.assertEqual(res["status"], "completed")
        self.assertIn("Fallback text test", res["summary"])

    def test_run_review_validation_and_poll_persistence(self) -> None:
        repo = self._init_git_repo("val_repo")
        with self.assertRaises(CodexRunnerError):
            self.manager.run_review(cwd=str(repo), mode="base")
        with self.assertRaises(CodexRunnerError):
            self.manager.run_review(cwd=str(repo), mode="commit")
        with self.assertRaises(CodexRunnerError):
            self.manager.run_review(cwd=str(repo), mode="custom")
        with self.assertRaises(CodexRunnerError):
            self.manager.run_review(cwd=str(repo), mode="invalid")
        with self.assertRaises(CodexRunnerError):
            self.manager.run_review(cwd=str(repo), base_branch="main", commit_sha="HEAD")

        res = self.manager.run_plan(prompt="Check persistence", cwd=str(repo))
        new_manager = CodexTaskManager(data_dir=self.data_dir)
        polled = new_manager.poll_task(res["task_id"])
        self.assertEqual(polled["status"], "completed")
        self.assertEqual(polled["session_id"], res["session_id"])

        with self.assertRaises(CodexRunnerError):
            new_manager.poll_task("task_does_not_exist")
        with self.assertRaises(CodexRunnerError):
            new_manager.poll_task("../escape")

    def test_run_review_base_and_commit_with_prompt_route_via_exec(self) -> None:
        repo = self._init_git_repo("review_fallback_repo")
        res_base = self.manager.run_review(
            cwd=str(repo),
            mode="base",
            base_branch="main",
            prompt="check migrations",
        )
        self.assertEqual(res_base["status"], "completed")
        self.assertTrue(res_base["routed_via_exec"])
        self.assertEqual(res_base["review_mode"], "base")

        res_commit = self.manager.run_review(
            cwd=str(repo),
            mode="commit",
            commit_sha="HEAD",
            title="Hotfix",
            prompt="verify edge cases",
        )
        self.assertEqual(res_commit["status"], "completed")
        self.assertTrue(res_commit["routed_via_exec"])
        self.assertEqual(res_commit["review_mode"], "commit")

        invocations = self._read_invocations()
        self.assertEqual(len(invocations), 2)
        for inv, needle_a, needle_b in (
            (invocations[0]["argv"], "main", "check migrations"),
            (invocations[1]["argv"], "HEAD", "verify edge cases"),
        ):
            self.assertEqual(inv[0], "exec")
            self.assertNotEqual(inv[1], "review")
            self.assertEqual(self._flag_value(inv, "-s", "--sandbox"), "read-only")
            self.assertIn(needle_a, inv[-1])
            self.assertIn(needle_b, inv[-1])

    def test_run_exec_readonly_omits_diff_and_handles_missing_bin_and_failure(self) -> None:
        repo = self._init_git_repo("ro_fail_repo")
        with mock.patch.dict(os.environ, {"FAKE_CODEX_WRITE_FILE": "should_not_write.txt"}):
            ro_res = self.manager.run_exec(
                prompt="Inspect safely",
                cwd=str(repo),
                sandbox="read-only",
            )
        self.assertEqual(ro_res["status"], "completed")
        self.assertEqual(ro_res["sandbox"], "read-only")
        self.assertEqual(ro_res["changed_files"], [])
        self.assertIsNone(ro_res["diff_stat"])
        self.assertFalse((repo / "should_not_write.txt").exists())

        with mock.patch.dict(os.environ, {"FAKE_CODEX_FAIL_MODE": "exec"}):
            fail_res = self.manager.run_exec(prompt="Trigger fail", cwd=str(repo))
        self.assertEqual(fail_res["status"], "failed")
        self.assertFalse(fail_res["resume_failed"])
        self.assertIn("codex exec failed", fail_res["error"])

        with mock.patch.dict(os.environ, {"CODEX_BIN": "/nonexistent/codex-missing"}):
            with self.assertRaises(CodexRunnerError):
                self.manager.run_plan(prompt="No binary", cwd=str(repo))

    def test_poll_task_marks_orphaned_running_pid_as_failed(self) -> None:
        orphan_id = "task_orphan123"
        orphan_path = self.data_dir / "tasks" / f"{orphan_id}.json"
        orphan_path.parent.mkdir(parents=True, exist_ok=True)
        orphan_path.write_text(
            json.dumps(
                {
                    "status": "running",
                    "task_id": orphan_id,
                    "pid": 99999999,
                    "owner_pid": 99999998,
                }
            ),
            encoding="utf-8",
        )
        res = self.manager.poll_task(orphan_id, wait_seconds=0)
        self.assertEqual(res["status"], "failed")
        self.assertIn("no longer running", res["error"])

    def test_run_exec_from_git_subdirectory_tracks_dirty_reedits_and_diff_stat(self) -> None:
        repo = self._init_git_repo("subdir_repo")
        pkg_dir = repo / "pkg"
        sub_dir = pkg_dir / "sub"
        sub_dir.mkdir(parents=True)
        (pkg_dir / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        (pkg_dir / "clean.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "pkg/mod.py", "pkg/clean.py"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add pkg"], cwd=repo, check=True, capture_output=True)

        # Pre-existing dirty files: one untracked in subdir, one tracked in pkg, one untouched at root
        (sub_dir / "dirty_untracked.txt").write_text("before\n", encoding="utf-8")
        (pkg_dir / "mod.py").write_text("def f():\n    return 2\n", encoding="utf-8")
        (repo / "untouched.txt").write_text("keep\n", encoding="utf-8")

        # 1) Re-edit pre-existing dirty untracked file inside subdir + create a new untracked file
        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_WRITE_FILE": "dirty_untracked.txt",
                "FAKE_CODEX_WRITE_CONTENT": "after line 1\nafter line 2\n",
            },
        ):
            res_reedit = self.manager.run_exec(
                prompt="Re-edit dirty_untracked.txt from subdir",
                cwd=str(sub_dir),
            )

        self.assertEqual(res_reedit["status"], "completed")
        self.assertEqual(res_reedit["changed_files"], ["pkg/sub/dirty_untracked.txt"])
        self.assertEqual(
            res_reedit["pre_existing_dirty_files"],
            ["pkg/mod.py", "untouched.txt"],
        )
        self.assertIsNotNone(res_reedit["diff_stat"])
        self.assertIn("pkg/sub/dirty_untracked.txt | 2 + (untracked)", res_reedit["diff_stat"])

        # 2) Modify a clean tracked file via subdir relative path and verify tracked git diff --stat works
        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_WRITE_FILE": "../clean.py",
                "FAKE_CODEX_WRITE_CONTENT": "VALUE = 2\nEXTRA = 3\n",
            },
        ):
            res_tracked = self.manager.run_exec(
                prompt="Modify ../clean.py from subdir",
                cwd=str(sub_dir),
            )

        self.assertEqual(res_tracked["status"], "completed")
        self.assertEqual(res_tracked["changed_files"], ["pkg/clean.py"])
        self.assertIsNotNone(res_tracked["diff_stat"])
        self.assertIn("pkg/clean.py", res_tracked["diff_stat"])
        self.assertNotIn("pkg/mod.py", res_tracked["diff_stat"])

    def test_poll_task_cross_instance_during_finalization_and_orphan_cases(self) -> None:
        repo = self._init_git_repo("cross_poll_repo")
        entered_finalizing = threading.Event()
        release_finalizing = threading.Event()
        orig_compute_delta = codex_runner._compute_git_delta

        def gated_compute_delta(cwd_arg: Path, baseline_arg: dict | None):
            entered_finalizing.set()
            release_finalizing.wait(timeout=5.0)
            return orig_compute_delta(cwd_arg, baseline_arg)

        with mock.patch.object(codex_runner, "_compute_git_delta", side_effect=gated_compute_delta):
            try:
                initial = self.manager.run_exec(
                    prompt="Finalize slowly",
                    cwd=str(repo),
                    wait_seconds=0,
                )
                task_id = initial["task_id"]
                self.assertEqual(initial["status"], "running")

                task_file = self.data_dir / "tasks" / f"{task_id}.json"
                persisted_initial = json.loads(task_file.read_text(encoding="utf-8"))
                self.assertEqual(persisted_initial["owner_pid"], os.getpid())

                self.assertTrue(entered_finalizing.wait(timeout=5.0))
                other_manager = CodexTaskManager(data_dir=self.data_dir)
                mid = other_manager.poll_task(task_id, wait_seconds=0)
                self.assertEqual(mid["status"], "running")
                persisted_mid = json.loads(task_file.read_text(encoding="utf-8"))
                self.assertEqual(persisted_mid["status"], "running")
            finally:
                release_finalizing.set()

            done = other_manager.poll_task(task_id, wait_seconds=5)
            self.assertEqual(done["status"], "completed")

        # Dead owner_pid but live pid should remain running
        live_pid_id = "task_livepid123"
        live_pid_path = self.data_dir / "tasks" / f"{live_pid_id}.json"
        live_pid_path.write_text(
            json.dumps(
                {
                    "status": "running",
                    "task_id": live_pid_id,
                    "pid": os.getpid(),
                    "owner_pid": 99999998,
                }
            ),
            encoding="utf-8",
        )
        still_running = other_manager.poll_task(live_pid_id, wait_seconds=0)
        self.assertEqual(still_running["status"], "running")

    def test_no_resource_warnings_during_task_execution(self) -> None:
        repo = self._init_git_repo("warn_repo")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            res = self.manager.run_exec(prompt="Clean pipes", cwd=str(repo))
            self.assertEqual(res["status"], "completed")
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

    def test_multiple_images_do_not_swallow_prompt_in_exec_or_resume(self) -> None:
        repo = self._init_git_repo("images_repo")
        images = ["img1.png", "img2.png"]
        prompt = "Explain this diagram"

        plan_res = self.manager.run_plan(prompt=prompt, cwd=str(repo), images=images)
        self.assertEqual(plan_res["status"], "completed")
        self.assertIn(prompt, plan_res["summary"])

        exec_res = self.manager.run_exec(prompt=prompt, cwd=str(repo), images=images)
        self.assertEqual(exec_res["status"], "completed")
        self.assertIn(prompt, exec_res["summary"])

        resume_res = self.manager.run_exec(
            prompt=prompt,
            cwd=str(repo),
            session_id="thr_img_resume",
            images=images,
        )
        self.assertEqual(resume_res["status"], "completed")
        self.assertIn(prompt, resume_res["summary"])

        invocations = self._read_invocations()
        self.assertEqual(len(invocations), 3)
        for idx, inv in enumerate(invocations):
            argv = inv["argv"]
            if idx == 2:
                self.assertEqual(argv[:3], ["exec", "resume", "thr_img_resume"])
            else:
                self.assertEqual(argv[0], "exec")
                self.assertNotEqual(argv[1], "resume")
            sep_idx = argv.index("--")
            self.assertEqual(len(argv[sep_idx + 1 :]), 1)
            self.assertTrue(argv[sep_idx + 1].startswith(prompt))
            self.assertIn("[Execution Time Budget — Soft Constraint]", argv[sep_idx + 1])
            self.assertLess(argv.index("img1.png"), sep_idx)
            self.assertLess(argv.index("img2.png"), sep_idx)

    def test_collect_task_clears_raw_stream_buffers_after_completion(self) -> None:
        repo = self._init_git_repo("buffer_repo")

        ok_res = self.manager.run_exec(prompt="Buffer release ok", cwd=str(repo))
        self.assertEqual(ok_res["status"], "completed")
        ok_task = self.manager._tasks[ok_res["task_id"]]
        self.assertEqual(ok_task.stdout_lines, [])
        self.assertEqual(ok_task.stderr_lines, [])

        with mock.patch.dict(os.environ, {"FAKE_CODEX_FAIL_MODE": "exec"}):
            fail_res = self.manager.run_exec(prompt="Buffer release fail", cwd=str(repo))
        self.assertEqual(fail_res["status"], "failed")
        fail_task = self.manager._tasks[fail_res["task_id"]]
        self.assertEqual(fail_task.stdout_lines, [])
        self.assertEqual(fail_task.stderr_lines, [])

    def test_read_codex_config_defaults_and_normalize_usage(self) -> None:
        codex_home = self.tmpdir / "cfg_home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol" # top comment\n'
            'model_reasoning_effort = "xhigh"\n'
            'model_provider = "custom"\n'
            '[profiles.fast]\n'
            'model = "gpt-5-mini"\n',
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}, clear=False):
            defaults = codex_runner.read_codex_config_defaults()
        self.assertEqual(
            defaults,
            {
                "model": "gpt-6.2-sol",
                "model_reasoning_effort": "xhigh",
                "model_provider": "custom",
            },
        )

        self.assertIsNone(codex_runner.normalize_usage(None))
        self.assertIsNone(codex_runner.normalize_usage({"foo": "bar"}))
        self.assertEqual(
            codex_runner.normalize_usage({"input_tokens": 120, "output_tokens": 45}),
            {
                "input_tokens": 120,
                "cached_input_tokens": 0,
                "output_tokens": 45,
                "reasoning_output_tokens": 0,
                "total_tokens": 165,
            },
        )

    def test_dashboard_snapshot_multi_worker_cli_dedup_and_clear_history(self) -> None:
        repo = self._init_git_repo("dash_repo")
        codex_home = self.tmpdir / "dash_codex_home"
        sessions_dir = codex_home / "sessions" / "2026" / "11" / "22"
        sessions_dir.mkdir(parents=True)
        (codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "high"\nmodel_provider = "custom"\n',
            encoding="utf-8",
        )

        # CLI rollout that matches bridge task thr_bridge_dedup (should hydrate without duplicating)
        matched_rollout = sessions_dir / "rollout-matched.jsonl"
        matched_rollout.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session_meta",
                            "payload": {"id": "thr_bridge_dedup", "cwd": str(repo), "timestamp": "2026-11-22T01:00:00Z"},
                        }
                    ),
                    json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "high"}}),
                    json.dumps(
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": {
                                    "total_token_usage": {
                                        "input_tokens": 500,
                                        "cached_input_tokens": 200,
                                        "output_tokens": 80,
                                        "reasoning_output_tokens": 20,
                                        "total_tokens": 580,
                                    }
                                },
                            },
                        }
                    ),
                    json.dumps({"type": "event_msg", "payload": {"type": "task_complete"}}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Standalone CLI rollout (active recent file)
        cli_only_rollout = sessions_dir / "rollout-cli-only.jsonl"
        cli_only_rollout.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session_meta",
                            "payload": {"id": "thr_cli_only", "cwd": str(repo), "timestamp": "2026-11-22T01:05:00Z"},
                        }
                    ),
                    json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol", "effort": "medium"}}),
                    json.dumps(
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": {
                                    "total_token_usage": {
                                        "input_tokens": 1000,
                                        "cached_input_tokens": 400,
                                        "output_tokens": 100,
                                        "reasoning_output_tokens": 10,
                                        "total_tokens": 1100,
                                    }
                                },
                            },
                        }
                    ),
                    json.dumps({"type": "response_item", "payload": {"type": "local_shell_call"}}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}, clear=False):
            done_res = self.manager.run_exec(
                prompt="Finish first task",
                cwd=str(repo),
                model="gpt-6.2-sol",
                reasoning_effort="high",
            )
            self.assertEqual(done_res["status"], "completed")
            self.assertEqual(done_res["model"], "gpt-6.2-sol")
            self.assertEqual(done_res["reasoning_effort"], "high")
            self.assertEqual(done_res["activity"], "completed")
            self.assertEqual(done_res["prompt_preview"], "Finish first task")

            with mock.patch.dict(
                os.environ,
                {
                    "FAKE_CODEX_SESSION_ID": "thr_bridge_dedup",
                    "FAKE_CODEX_SLEEP": "1.2",
                },
                clear=False,
            ):
                running_res = self.manager.run_exec(
                    prompt="Background worker two",
                    cwd=str(repo),
                    model="gpt-5.4",
                    reasoning_effort="xhigh",
                    async_mode=True,
                )
            self.assertEqual(running_res["status"], "running")
            self.assertEqual(running_res["model"], "gpt-5.4")
            self.assertEqual(running_res["reasoning_effort"], "xhigh")

            # Wait briefly so thread.started emits thr_bridge_dedup on the running task
            deadline = time.monotonic() + 2.0
            default_snap: dict[str, Any] = {}
            while time.monotonic() < deadline:
                default_snap = self.manager.get_dashboard_snapshot()
                running_bridge = [
                    w for w in default_snap["workers"] if w["worker_id"] == running_res["task_id"]
                ]
                if running_bridge and running_bridge[0].get("session_id") == "thr_bridge_dedup":
                    break
                time.sleep(0.05)

            # Default snapshot only returns Antigravity bridge tasks (no standalone CLI sessions)
            default_ids = [w["worker_id"] for w in default_snap["workers"]]
            self.assertIn(done_res["task_id"], default_ids)
            self.assertIn(running_res["task_id"], default_ids)
            self.assertNotIn("cli:thr_cli_only", default_ids)
            self.assertNotIn("cli:thr_bridge_dedup", default_ids)
            self.assertEqual(default_snap["stats"]["cli_count"], 0)
            self.assertEqual(default_snap["stats"]["bridge_count"], 2)
            self.assertEqual(default_snap["stats"]["total_workers"], 2)

            # Explicit include_cli_sessions=True includes standalone CLI sessions and deduplicates matched ones
            snap = self.manager.get_dashboard_snapshot(include_cli_sessions=True, limit=50)
            worker_ids = [w["worker_id"] for w in snap["workers"]]
            self.assertIn(done_res["task_id"], worker_ids)
            self.assertIn(running_res["task_id"], worker_ids)
            self.assertIn("cli:thr_cli_only", worker_ids)
            self.assertNotIn("cli:thr_bridge_dedup", worker_ids)
            self.assertEqual(snap["stats"]["cli_count"], 1)
            self.assertEqual(snap["stats"]["total_workers"], 3)
            self.assertGreaterEqual(snap["stats"]["running_count"], 1)
            models_seen = {entry["model"] for entry in snap["stats"]["by_model"]}
            self.assertEqual(models_seen, {"gpt-6.2-sol", "gpt-5.4", "gpt-6.1-sol"})

            # Clear finished bridge history while running task stays alive
            cleared = self.manager.clear_finished_tasks()
            self.assertEqual(cleared, 1)
            after_clear = self.manager.get_dashboard_snapshot()
            after_ids = [w["worker_id"] for w in after_clear["workers"]]
            self.assertNotIn(done_res["task_id"], after_ids)
            self.assertIn(running_res["task_id"], after_ids)

            final_poll = self.manager.poll_task(running_res["task_id"], wait_seconds=5)
            self.assertEqual(final_poll["status"], "completed")

    def test_hook_correlation_and_per_conversation_isolation(self) -> None:
        import codex_hook  # noqa: E402

        repo = self._init_git_repo("conv_repo")
        conv_a = "11111111-1111-1111-1111-111111111111"
        conv_b = "22222222-2222-2222-2222-222222222222"

        # 1. Direct MCP tool hook payload -> always allows with no overwrite and writes pending entry
        direct_event = {
            "conversationId": conv_a,
            "toolCall": {
                "name": "mcp_codex-bridge_codex_codex_run",
                "args": {
                    "prompt": "Refactor auth module",
                    "cwd": str(repo),
                },
            },
        }
        res_direct = codex_hook.process_hook_input(json.dumps(direct_event), data_dir=self.manager.data_dir)
        self.assertEqual(res_direct, {"decision": "allow"})

        # 2. call_mcp_tool wrapper payload with stringified Arguments JSON -> also recorded
        wrapper_event = {
            "conversationId": conv_b,
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "codex-bridge_codex",
                    "ToolName": "codex_plan",
                    "Arguments": json.dumps({"prompt": "Plan billing API", "cwd": str(repo)}),
                },
            },
        }
        res_wrapper = codex_hook.process_hook_input(json.dumps(wrapper_event), data_dir=self.manager.data_dir)
        self.assertEqual(res_wrapper, {"decision": "allow"})

        # 3. Unrelated tool and malformed JSON fail open safely
        self.assertEqual(
            codex_hook.process_hook_input(
                json.dumps({"conversationId": conv_a, "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}),
                data_dir=self.manager.data_dir,
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            codex_hook.process_hook_input("{bad json", data_dir=self.manager.data_dir),
            {"decision": "allow"},
        )

        # Claim matching pending entries into run_exec and run_plan
        run_a = self.manager.run_exec(prompt="Refactor auth module", cwd=str(repo))
        plan_b = self.manager.run_plan(prompt="Plan billing API", cwd=str(repo))
        explicit_a = self.manager.run_exec(
            prompt="Explicit conv task",
            cwd=str(repo),
            conversation_id=conv_a,
        )
        self.assertEqual(run_a["conversation_id"], conv_a)
        self.assertEqual(plan_b["conversation_id"], conv_b)
        self.assertEqual(explicit_a["conversation_id"], conv_a)

        snap_a = self.manager.get_dashboard_snapshot(conversation_id=conv_a)
        self.assertEqual(snap_a["stats"]["total_workers"], 2)
        self.assertEqual({w["task_id"] for w in snap_a["workers"]}, {run_a["task_id"], explicit_a["task_id"]})

        snap_b = self.manager.get_dashboard_snapshot(conversation_id=conv_b)
        self.assertEqual(snap_b["stats"]["total_workers"], 1)
        self.assertEqual(snap_b["workers"][0]["task_id"], plan_b["task_id"])

        cleared_a = self.manager.clear_finished_tasks(conversation_id=conv_a)
        self.assertEqual(cleared_a, 2)
        self.assertEqual(self.manager.get_dashboard_snapshot(conversation_id=conv_a)["stats"]["total_workers"], 0)
        self.assertEqual(self.manager.get_dashboard_snapshot(conversation_id=conv_b)["stats"]["total_workers"], 1)

    def test_running_poll_exposes_idle_ms_and_last_event_at(self) -> None:
        repo = self._init_git_repo("idle_repo")
        with mock.patch.dict(os.environ, {"FAKE_CODEX_SLEEP": "1.2"}, clear=False):
            handle = self.manager.run_exec(
                prompt="Slow task for idle_ms check",
                cwd=str(repo),
                async_mode=True,
            )
            self.assertEqual(handle["status"], "running")
            self.assertEqual(handle["idle_ms"], 0)
            self.assertIsInstance(handle["last_event_at"], float)
            launch_event_at = handle["last_event_at"]

            # Wait past the 800ms throttle window so an early event emitted inside
            # the window is flushed to disk by the deferred timer during silence.
            time.sleep(0.95)
            polled = self.manager.poll_task(handle["task_id"], wait_seconds=0)
            self.assertEqual(polled["status"], "running")
            self.assertGreaterEqual(polled["progress_events"], 1)
            self.assertGreater(polled["last_event_at"], launch_event_at)
            self.assertGreaterEqual(polled["idle_ms"], 100)

            # Cross-process poll reads the deferred-flushed disk state and computes live timings
            other_mgr = CodexTaskManager(data_dir=self.manager.data_dir)
            cross_polled = other_mgr.poll_task(handle["task_id"], wait_seconds=0)
            self.assertEqual(cross_polled["status"], "running")
            self.assertGreaterEqual(cross_polled["progress_events"], 1)
            self.assertGreater(cross_polled["last_event_at"], launch_event_at)
            self.assertGreaterEqual(cross_polled["elapsed_ms"], 800)
            self.assertGreaterEqual(cross_polled["idle_ms"], 100)

            done = self.manager.poll_task(handle["task_id"], wait_seconds=5)
            self.assertEqual(done["status"], "completed")

    def test_soft_time_budget_prompt_injection_and_clean_preview(self) -> None:
        repo = self._init_git_repo("budget_prompt_repo")
        args_file = Path(self._tmp.name) / "budget_args.jsonl"
        with mock.patch.dict(os.environ, {"FAKE_CODEX_ARGS_FILE": str(args_file)}, clear=False):
            plan_res = self.manager.run_plan(
                prompt="Plan bounded cache refactor",
                cwd=str(repo),
                max_duration_seconds=300,
                max_idle_seconds=150,
            )
            native_review = self.manager.run_review(
                cwd=str(repo),
                mode="uncommitted",
                reasoning_effort="low",
                max_duration_seconds=180,
            )
            prompt_review = self.manager.run_review(
                cwd=str(repo),
                mode="uncommitted",
                prompt="Focus on thread safety",
                reasoning_effort="medium",
                max_duration_seconds=200,
            )

        self.assertEqual(plan_res["status"], "completed")
        self.assertEqual(plan_res["timed_out"], False)
        self.assertIsNone(plan_res["timeout_reason"])
        self.assertEqual(plan_res["max_duration_seconds"], 300)
        self.assertEqual(plan_res["max_idle_seconds"], 150)
        self.assertEqual(plan_res["soft_budget_seconds"], 240)
        self.assertTrue(plan_res["soft_budget_injected"])
        self.assertEqual(plan_res["prompt_preview"], "Plan bounded cache refactor")

        self.assertEqual(native_review["status"], "completed")
        self.assertFalse(native_review["soft_budget_injected"])
        self.assertEqual(native_review["reasoning_effort"], "low")

        self.assertEqual(prompt_review["status"], "completed")
        self.assertTrue(prompt_review["soft_budget_injected"])
        self.assertEqual(prompt_review["reasoning_effort"], "medium")

        invocations = [json.loads(line) for line in args_file.read_text(encoding="utf-8").splitlines()]
        plan_prompt = invocations[0]["argv"][-1]
        self.assertIn("[Execution Time Budget — Soft Constraint]", plan_prompt)
        self.assertIn("Hard time limit: 300s", plan_prompt)
        self.assertIn("within ~240s", plan_prompt)
        self.assertIn("Idle stall limit: 150s", plan_prompt)
        self.assertIn('model_reasoning_effort="low"', invocations[1]["argv"])
        self.assertIn("[Execution Time Budget — Soft Constraint]", invocations[2]["argv"][-1])

    def test_hard_max_duration_watchdog_terminates_and_preserves_session(self) -> None:
        repo = self._init_git_repo("hard_timeout_repo")
        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_SLEEP": "10",
                "FAKE_CODEX_SESSION_ID": "thr_timeout_preserve",
            },
            clear=False,
        ):
            res = self.manager.run_exec(
                prompt="Run long task",
                cwd=str(repo),
                session_id="thr_timeout_preserve",
                wait_seconds=10,
                max_duration_seconds=1,
            )

        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["activity"], "timed_out")
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timeout_reason"], "max_duration")
        self.assertEqual(res["session_id"], "thr_timeout_preserve")
        self.assertFalse(res["resume_failed"])
        self.assertIn("hard duration limit", (res["error"] or "").lower())
        self.assertIn("max_duration_seconds", res["hint"] or "")

    def test_hard_max_idle_watchdog_terminates_stalled_task(self) -> None:
        repo = self._init_git_repo("idle_timeout_repo")
        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_SLEEP": "10",
                "FAKE_CODEX_SESSION_ID": "thr_idle_stall",
            },
            clear=False,
        ):
            res = self.manager.run_plan(
                prompt="Stalled plan task",
                cwd=str(repo),
                wait_seconds=10,
                max_duration_seconds=30,
                max_idle_seconds=1,
            )

        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["activity"], "timed_out")
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timeout_reason"], "max_idle")
        self.assertEqual(res["session_id"], "thr_idle_stall")
        self.assertIn("idle stall limit", (res["error"] or "").lower())

    def test_duration_constraint_validation_and_clamping(self) -> None:
        repo = self._init_git_repo("validate_duration_repo")
        with self.assertRaises(CodexRunnerError):
            self.manager.run_plan(prompt="Bad max", cwd=str(repo), max_duration_seconds=0)
        with self.assertRaises(CodexRunnerError):
            self.manager.run_plan(prompt="Bad max", cwd=str(repo), max_duration_seconds=9999)
        with self.assertRaises(CodexRunnerError):
            self.manager.run_plan(prompt="Bad idle", cwd=str(repo), max_idle_seconds=0)

        # max_idle_seconds > max_duration_seconds clamps cleanly to max_duration_seconds
        clamped = self.manager.run_plan(
            prompt="Clamped idle",
            cwd=str(repo),
            max_duration_seconds=60,
            max_idle_seconds=120,
        )
        self.assertEqual(clamped["status"], "completed")
        self.assertEqual(clamped["max_duration_seconds"], 60)
        self.assertEqual(clamped["max_idle_seconds"], 60)

    def test_watchdog_kills_descendant_holding_pipe_open(self) -> None:
        repo = self._init_git_repo("pipe_holder_repo")
        pid_file = Path(self._tmp.name) / "descendant.pid"
        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_SPAWN_PIPE_HOLDER": "1",
                "FAKE_CODEX_DESCENDANT_PID_FILE": str(pid_file),
                "FAKE_CODEX_SLEEP": "10",
            },
            clear=False,
        ):
            res = self.manager.run_plan(
                prompt="Spawn pipe-holding descendant",
                cwd=str(repo),
                wait_seconds=10,
                max_duration_seconds=1,
            )

        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["activity"], "timed_out")
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timeout_reason"], "max_duration")
        self.assertTrue(pid_file.is_file())
        desc_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # Descendant that ignored SIGTERM must have been terminated via process-group SIGKILL
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and codex_runner._is_pid_alive(desc_pid):
            time.sleep(0.05)
        self.assertFalse(codex_runner._is_pid_alive(desc_pid))

    def test_sigterm_exit_zero_still_classified_as_timed_out(self) -> None:
        repo = self._init_git_repo("sigterm_zero_repo")
        with mock.patch.dict(
            os.environ,
            {
                "FAKE_CODEX_TRAP_SIGTERM_EXIT_ZERO": "1",
                "FAKE_CODEX_SLEEP": "10",
            },
            clear=False,
        ):
            res = self.manager.run_plan(
                prompt="Trap SIGTERM and exit 0",
                cwd=str(repo),
                wait_seconds=10,
                max_duration_seconds=1,
            )

        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["activity"], "timed_out")
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["timeout_reason"], "max_duration")
        self.assertEqual(res["returncode"], 0)

    def test_plugin_isolated_default_model_overrides_codex_config_without_mutating_it(self) -> None:
        repo = self._init_git_repo("isolated_model_repo")
        codex_home = self.tmpdir / "isolated_codex_home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            'model_provider = "custom"\nmodel = "gpt-6-astra"\nmodel_reasoning_effort = "high"\n',
            encoding="utf-8",
        )
        (self.manager.data_dir / "settings.json").write_text(
            json.dumps({"default_model": "gpt-6.2-sol"}),
            encoding="utf-8",
        )
        args_file = self.tmpdir / "captured_args.jsonl"

        def _last_argv() -> list[str]:
            lines = [ln for ln in args_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            return json.loads(lines[-1])["argv"]

        with mock.patch.dict(
            os.environ,
            {
                "CODEX_HOME": str(codex_home),
                "FAKE_CODEX_ARGS_FILE": str(args_file),
            },
            clear=False,
        ):
            status = check_status(cwd=str(repo), data_dir=self.manager.data_dir)
            self.assertEqual(status["default_model"], "gpt-6.2-sol")
            self.assertEqual(status["codex_default_model"], "gpt-6-astra")
            self.assertEqual(status["plugin_default_model"], "gpt-6.2-sol")
            self.assertEqual(status["default_model_source"], "plugin")

            plan_res = self.manager.run_plan(prompt="Check isolated model", cwd=str(repo))
            self.assertEqual(plan_res["status"], "completed")
            self.assertEqual(plan_res["model"], "gpt-6.2-sol")
            captured = _last_argv()
            self.assertIn("-m", captured)
            self.assertEqual(captured[captured.index("-m") + 1], "gpt-6.2-sol")

            # Explicit per-call model still overrides plugin default
            exec_res = self.manager.run_exec(
                prompt="Explicit model wins",
                cwd=str(repo),
                model="gpt-6.1-sol",
            )
            self.assertEqual(exec_res["status"], "completed")
            self.assertEqual(exec_res["model"], "gpt-6.1-sol")
            captured_exec = _last_argv()
            self.assertEqual(captured_exec[captured_exec.index("-m") + 1], "gpt-6.1-sol")

            # Review also inherits plugin default
            rev_res = self.manager.run_review(cwd=str(repo), mode="uncommitted")
            self.assertEqual(rev_res["status"], "completed")
            self.assertEqual(rev_res["model"], "gpt-6.2-sol")
            captured_rev = _last_argv()
            self.assertEqual(captured_rev[captured_rev.index("-m") + 1], "gpt-6.2-sol")

            # Clearing plugin default falls back to ~/.codex/config.toml without -m
            (self.manager.data_dir / "settings.json").write_text(
                json.dumps({"default_model": None}),
                encoding="utf-8",
            )
            fallback_res = self.manager.run_plan(prompt="Fallback to Codex default", cwd=str(repo))
            self.assertEqual(fallback_res["status"], "completed")
            self.assertEqual(fallback_res["model"], "gpt-6-astra")
            captured_fb = _last_argv()
            self.assertNotIn("-m", captured_fb)


class TestWindowsCompatibilityHelpers(unittest.TestCase):
    def test_windows_subprocess_kwargs_sets_devnull_and_creationflags(self) -> None:
        with mock.patch.object(codex_runner, "_is_windows", return_value=True), mock.patch.object(
            codex_runner.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True
        ):
            kwargs = codex_runner._windows_subprocess_kwargs()
            self.assertEqual(kwargs["stdin"], codex_runner.subprocess.DEVNULL)
            self.assertEqual(kwargs["creationflags"], 0x08000000)

        with mock.patch.object(codex_runner, "_is_windows", return_value=False):
            kwargs = codex_runner._windows_subprocess_kwargs()
            self.assertEqual(kwargs, {"stdin": codex_runner.subprocess.DEVNULL})

    def test_read_codex_cli_path_from_config_prefers_configured_cli_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_home = root / "codex_home"
            codex_home.mkdir()
            cli_exe = root / "desktop" / "codex.exe"
            cli_exe.parent.mkdir()
            cli_exe.write_text("", encoding="utf-8")

            # Double-quoted TOML path with escaped backslashes
            escaped = str(cli_exe).replace("\\", "\\\\")
            (codex_home / "config.toml").write_text(
                f'CODEX_CLI_PATH = "{escaped}"\n',
                encoding="utf-8",
            )
            resolved = codex_runner._read_codex_cli_path_from_config({"CODEX_HOME": str(codex_home)})
            self.assertEqual(resolved, cli_exe)

            with mock.patch.object(codex_runner, "_is_windows", return_value=True):
                candidates = codex_runner._candidate_paths(
                    {"CODEX_HOME": str(codex_home), "PATH": str(root / "other")}
                )
                self.assertGreaterEqual(len(candidates), 1)
                self.assertEqual(candidates[0], cli_exe)


if __name__ == "__main__":
    unittest.main()
