"""Offline tests for scripts/reviewer.py, run against tests/fake_codex.py.

Run from the repo root:  python3 -m unittest discover -s tests
No real Codex is called.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REVIEWER = ROOT / "scripts" / "reviewer.py"
FAKE = Path(__file__).resolve().parent / "fake_codex.py"

sys.path.insert(0, str(ROOT / "scripts"))
import reviewer  # noqa: E402


class Env:
    """An isolated XDG config/state, a PATH holding only python3 (+ optionally a fake codex)."""

    def __init__(self, codex_on_path=True):
        self.tmp = Path(tempfile.mkdtemp(prefix="er-test-"))
        self.config_home = self.tmp / "config"
        self.state_home = self.tmp / "state"
        self.pybin = self.tmp / "pybin"
        self.pybin.mkdir()
        os.symlink(sys.executable, self.pybin / "python3")
        self.fakebin = self.tmp / "fakebin"
        self.fakebin.mkdir()
        self.fake = self.fakebin / "codex"
        shutil.copy(FAKE, self.fake)
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.log = self.tmp / "calls.jsonl"
        path_dirs = [str(self.pybin), "/usr/bin", "/bin"]
        if codex_on_path:
            path_dirs.insert(0, str(self.fakebin))
        self.env = {
            "PATH": os.pathsep.join(path_dirs),
            "HOME": str(self.tmp / "home"),
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_STATE_HOME": str(self.state_home),
            "FAKE_CODEX_LOG": str(self.log),
            "FAKE_CODEX_COUNTER": str(self.tmp / "counter"),
            "FAKE_CODEX_PIDFILE": str(self.tmp / "pid"),
        }
        self.project = self.tmp / "project"
        self.project.mkdir()
        (self.project / "app.py").write_text("print('hi')\n")
        self.brief = self.tmp / "brief.md"
        self.brief.write_text("Goal: review app.py.\n")

    @property
    def config_file(self):
        return self.config_home / "external-reviewer" / "config.json"

    def run(self, *args, **extra_env):
        env = dict(self.env)
        env.update({k: v for k, v in extra_env.items() if v is not None})
        return subprocess.run(
            [sys.executable, str(REVIEWER), *args], capture_output=True, text=True, env=env, timeout=120
        )

    def write_config(self, **codex):
        cfg = {
            "version": 1,
            "reviewer": "codex",
            "codex": {"bin": str(self.fake), "model": "gpt-test-luna", "effort": "low", "timeoutSeconds": 60},
            "verified": {"at": "2026-01-01T00:00:00Z", "codexVersion": "fake", "smokeLatencySeconds": 1},
        }
        cfg["codex"].update(codex)
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text(json.dumps(cfg))
        return cfg

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def exec_calls(self):
        return [c for c in self.calls() if c["argv"][:1] == ["exec"]]

    def review(self, *extra, **env):
        return self.run("review", "--brief", str(self.brief), "--cwd", str(self.project), *extra, **env)

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class Base(unittest.TestCase):
    codex_on_path = True

    def setUp(self):
        self.e = Env(codex_on_path=self.codex_on_path)
        self.addCleanup(self.e.cleanup)


class DiscoveryTests(Base):
    def other_fake(self, name):
        d = self.e.tmp / name
        d.mkdir()
        p = d / "codex"
        shutil.copy(FAKE, p)
        p.chmod(0o755)
        return p

    def test_path_fallback(self):
        r = self.e.run("setup", "--probe")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["source"], "PATH")
        self.assertEqual(data["bin"], str(self.e.fake))

    def test_flag_beats_env_beats_config_beats_path(self):
        flag_bin, env_bin, cfg_bin = self.other_fake("flag"), self.other_fake("envdir"), self.other_fake("cfg")
        cfg = {"codex": {"bin": str(cfg_bin)}}
        env_before = os.environ.get("EXTERNAL_REVIEWER_CODEX_BIN")
        try:
            os.environ["EXTERNAL_REVIEWER_CODEX_BIN"] = str(env_bin)
            self.assertEqual(reviewer.resolve_codex(str(flag_bin), cfg), (str(flag_bin), "--bin"))
            self.assertEqual(reviewer.resolve_codex(None, cfg), (str(env_bin), "EXTERNAL_REVIEWER_CODEX_BIN"))
            del os.environ["EXTERNAL_REVIEWER_CODEX_BIN"]
            self.assertEqual(reviewer.resolve_codex(None, cfg), (str(cfg_bin), "config"))
        finally:
            if env_before is None:
                os.environ.pop("EXTERNAL_REVIEWER_CODEX_BIN", None)
            else:
                os.environ["EXTERNAL_REVIEWER_CODEX_BIN"] = env_before

    def test_env_var_used_in_probe(self):
        env_bin = self.other_fake("envdir")
        r = self.e.run("setup", "--probe", EXTERNAL_REVIEWER_CODEX_BIN=str(env_bin))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["source"], "EXTERNAL_REVIEWER_CODEX_BIN")

    def test_bogus_bin_flag_exits_3_and_leaves_config_untouched(self):
        self.e.write_config()
        before = self.e.config_file.read_bytes()
        r = self.e.run("setup", "--model", "gpt-test-luna", "--effort", "low", "--bin", "/nonexistent/codex")
        self.assertEqual(r.returncode, 3)
        self.assertIn("/nonexistent/codex", r.stderr)
        self.assertEqual(self.e.config_file.read_bytes(), before)
        self.assertEqual(self.e.exec_calls(), [])

    def test_bogus_configured_bin_fails_review_with_3(self):
        self.e.write_config(bin="/nonexistent/codex")
        r = self.e.review()
        self.assertEqual(r.returncode, 3)
        self.assertIn("from config", r.stderr)

    def test_bogus_env_bin_exits_3(self):
        r = self.e.run("setup", "--probe", EXTERNAL_REVIEWER_CODEX_BIN="/nope/codex")
        self.assertEqual(r.returncode, 3)


class NoCodexTests(Base):
    codex_on_path = False

    def test_not_on_path_exits_3_with_install_hint(self):
        r = self.e.run("setup", "--probe")
        self.assertEqual(r.returncode, 3)
        self.assertIn("not found on PATH", r.stderr)
        self.assertIn("codex login", r.stderr)


class SetupTests(Base):
    def test_probe_groups_listed_models_by_family(self):
        r = self.e.run("setup", "--probe")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["login"], "Logged in using ChatGPT")
        self.assertEqual(list(data["families"]), ["gpt-test"])
        slugs = [m["slug"] for m in data["families"]["gpt-test"]]
        self.assertEqual(slugs, ["gpt-test-luna", "gpt-test-terra"])  # hidden model excluded
        self.assertEqual(data["families"]["gpt-test"][1]["efforts"][-1], "ultra")

    def test_save_runs_smoke_then_writes_config(self):
        r = self.e.run("setup", "--model", "gpt-test-terra", "--effort", "high", "--timeout", "120")
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = json.loads(self.e.config_file.read_text())
        self.assertEqual(cfg["reviewer"], "codex")
        self.assertEqual(cfg["codex"], {"bin": str(self.e.fake), "model": "gpt-test-terra", "effort": "high", "timeoutSeconds": 120})
        self.assertIn("Smoke test:     passed", r.stdout)
        calls = self.e.exec_calls()
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertIn("--ephemeral", argv)
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertIn("--output-schema", argv)

    def test_default_model_omits_m_flag(self):
        r = self.e.run("setup", "--default-model", "--effort", "medium")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(json.loads(self.e.config_file.read_text())["codex"]["model"])
        self.assertNotIn("-m", self.e.exec_calls()[0]["argv"])

    def test_login_failure_exits_3_before_exec(self):
        r = self.e.run("setup", "--model", "gpt-test-luna", "--effort", "low", FAKE_CODEX_LOGIN="out")
        self.assertEqual(r.returncode, 3)
        self.assertIn("not logged in", r.stderr)
        self.assertIn("login", r.stderr)
        self.assertEqual(self.e.exec_calls(), [])
        self.assertFalse(self.e.config_file.exists())

    def test_unsupported_effort_rejected_before_exec(self):
        r = self.e.run("setup", "--model", "gpt-test-luna", "--effort", "ultra")
        self.assertEqual(r.returncode, 7)
        self.assertIn("not supported by gpt-test-luna", r.stderr)
        self.assertEqual(self.e.exec_calls(), [])
        self.assertFalse(self.e.config_file.exists())

    def test_unknown_model_rejected(self):
        r = self.e.run("setup", "--model", "nope", "--effort", "low")
        self.assertEqual(r.returncode, 7)
        self.assertIn("Unknown Codex model", r.stderr)

    def test_failed_smoke_keeps_working_config(self):
        self.e.write_config()
        before = self.e.config_file.read_bytes()
        r = self.e.run("setup", "--model", "gpt-test-terra", "--effort", "low", FAKE_CODEX_MODE="error")
        self.assertEqual(r.returncode, 6)
        self.assertEqual(self.e.config_file.read_bytes(), before)

    def test_check_reverifies_saved_config(self):
        self.e.write_config()
        r = self.e.run("setup", "--check")
        self.assertEqual(r.returncode, 0, r.stderr)
        for label in ("Codex path:", "Codex version:", "Login:", "Model:", "Effort:", "Smoke test:"):
            self.assertIn(label, r.stdout)
        cfg = json.loads(self.e.config_file.read_text())
        self.assertNotEqual(cfg["verified"]["at"], "2026-01-01T00:00:00Z")

    def test_check_with_other_binary_leaves_config_untouched(self):
        self.e.write_config()
        before = self.e.config_file.read_bytes()
        other = self.e.tmp / "other" / "codex"
        other.parent.mkdir()
        shutil.copy(FAKE, other)
        other.chmod(0o755)
        r = self.e.run("setup", "--check", EXTERNAL_REVIEWER_CODEX_BIN=str(other))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("was not updated", r.stdout)
        self.assertEqual(self.e.config_file.read_bytes(), before)

    def test_check_with_bin_naming_configured_binary_stamps_config(self):
        self.e.write_config()
        r = self.e.run("setup", "--check", "--bin", str(self.e.fake))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("was not updated", r.stdout)
        cfg = json.loads(self.e.config_file.read_text())
        self.assertNotEqual(cfg["verified"]["at"], "2026-01-01T00:00:00Z")

    def test_check_without_config_exits_2(self):
        r = self.e.run("setup", "--check")
        self.assertEqual(r.returncode, 2)
        self.assertIn("/external-reviewer:setup", r.stderr)

    def test_setup_needs_a_mode(self):
        self.assertEqual(self.e.run("setup").returncode, 7)
        self.assertEqual(self.e.run("setup", "--check", "--probe").returncode, 7)


class ReviewTests(Base):
    def setUp(self):
        super().setUp()
        self.e.write_config()

    def result_json(self, stdout):
        line = [l for l in stdout.splitlines() if l.startswith("RESULT_JSON: ")][-1]
        return json.loads(Path(line.split(": ", 1)[1]).read_text())

    def test_accepted(self):
        r = self.e.review(FAKE_CODEX_MODE="accepted")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("## External review: ACCEPTED", r.stdout)
        result = self.result_json(r.stdout)
        self.assertEqual(result["verdict"], "ACCEPTED")
        self.assertEqual(result["meta"]["threadId"], "thread-fresh-0001")
        run_dir = Path(result["meta"]["runDir"])
        for name in ("brief.md", "prompt.md", "events.jsonl", "result.json", "stderr.txt"):
            self.assertTrue((run_dir / name).exists(), name)
        self.assertTrue(str(run_dir).startswith(str(self.e.state_home)))
        self.assertEqual(sorted(p.name for p in self.e.project.iterdir()), ["app.py"])  # nothing written in project

    def test_review_argv_is_read_only_non_ephemeral(self):
        self.e.review()
        call = self.e.exec_calls()[0]
        argv = call["argv"]
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertEqual(argv[argv.index("-C") + 1], str(self.e.project.resolve()))
        self.assertNotIn("--ephemeral", argv)
        self.assertIn("-m", argv)
        self.assertIn("External Reviewer Instructions", call["stdin"])
        self.assertIn("Goal: review app.py.", call["stdin"])

    def test_issues_sorted_by_severity(self):
        r = self.e.review(FAKE_CODEX_MODE="issues")
        self.assertEqual(r.returncode, 0, r.stderr)
        result = self.result_json(r.stdout)
        self.assertEqual(result["verdict"], "ISSUES")
        self.assertEqual([i["severity"] for i in result["issues"]], ["major", "minor"])
        self.assertIn("| major | R1 |", r.stdout)
        self.assertIn("tests not run", r.stdout)

    def test_accepted_with_major_normalised_to_issues(self):
        r = self.e.review(FAKE_CODEX_MODE="accepted_with_major")
        self.assertEqual(r.returncode, 0, r.stderr)
        result = self.result_json(r.stdout)
        self.assertEqual(result["verdict"], "ISSUES")
        self.assertIn("normalised to ISSUES", result["meta"]["normalization"])

    def test_issues_with_only_minor_normalised_to_accepted(self):
        result = self.result_json(self.e.review(FAKE_CODEX_MODE="issues_minor_only").stdout)
        self.assertEqual(result["verdict"], "ACCEPTED")
        self.assertEqual(len(result["issues"]), 1)

    def test_malformed_once_is_retried(self):
        r = self.e.review(FAKE_CODEX_MODE="malformed_once")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.e.exec_calls()), 2)
        self.assertEqual(self.result_json(r.stdout)["meta"]["attempts"], 2)

    def test_malformed_twice_exits_5(self):
        r = self.e.review(FAKE_CODEX_MODE="malformed")
        self.assertEqual(r.returncode, 5)
        self.assertIn("malformed", r.stderr)
        self.assertEqual(len(self.e.exec_calls()), 2)
        self.assertNotIn("ACCEPTED", r.stdout)

    def test_fallback_malformed_twice_mentions_failed_resume(self):
        self.assertEqual(self.e.review().returncode, 0)
        r = self.e.review("--followup", FAKE_CODEX_RESUME_MODE="error", FAKE_CODEX_MODE="malformed")
        self.assertEqual(r.returncode, 5)
        self.assertIn("fresh fallback review", r.stderr)

    def test_empty_output_counts_as_malformed(self):
        r = self.e.review(FAKE_CODEX_MODE="empty")
        self.assertEqual(r.returncode, 5)

    def test_timeout_kills_process_and_exits_4(self):
        start = time.monotonic()
        r = self.e.review("--timeout", "2", FAKE_CODEX_MODE="hang")
        self.assertEqual(r.returncode, 4)
        self.assertLess(time.monotonic() - start, 30)
        self.assertEqual(len(self.e.exec_calls()), 1)  # no retry on timeout
        pid = int((self.e.tmp / "pid").read_text())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_auth_error_exits_3_without_retry(self):
        r = self.e.review(FAKE_CODEX_MODE="auth_error")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(len(self.e.exec_calls()), 1)

    def test_quota_error_exits_6(self):
        r = self.e.review(FAKE_CODEX_MODE="quota_error")
        self.assertEqual(r.returncode, 6)
        self.assertIn("quota or rate limit", r.stderr)
        self.assertEqual(len(self.e.exec_calls()), 1)

    def test_other_error_exits_6_with_stderr_tail(self):
        r = self.e.review(FAKE_CODEX_MODE="error")
        self.assertEqual(r.returncode, 6)
        self.assertIn("something unexpected exploded", r.stderr)

    def test_login_failure_exits_3(self):
        r = self.e.review(FAKE_CODEX_LOGIN="out")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.e.exec_calls(), [])

    def test_not_configured_exits_2(self):
        self.e.config_file.unlink()
        r = self.e.review()
        self.assertEqual(r.returncode, 2)
        self.assertIn("/external-reviewer:setup", r.stderr)

    def test_invalid_config_exits_2(self):
        self.e.config_file.write_text('{"version": 1, "reviewer": "other"}')
        self.assertEqual(self.e.review().returncode, 2)

    def test_unsupported_effort_override_rejected_before_exec(self):
        r = self.e.review("--effort", "xhigh")
        self.assertEqual(r.returncode, 7)
        self.assertEqual(self.e.exec_calls(), [])

    def test_missing_or_empty_brief_exits_7(self):
        r = self.e.run("review", "--brief", str(self.e.tmp / "missing.md"), "--cwd", str(self.e.project))
        self.assertEqual(r.returncode, 7)
        self.e.brief.write_text("  \n")
        self.assertEqual(self.e.review().returncode, 7)

    def test_bad_arguments_exit_7(self):
        self.assertEqual(self.e.run("review", "--cwd", str(self.e.project)).returncode, 7)
        self.assertEqual(self.e.run("bogus").returncode, 7)

    def test_followup_resumes_last_thread(self):
        self.assertEqual(self.e.review().returncode, 0)
        r = self.e.review("--followup", FAKE_CODEX_MODE="issues")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.e.exec_calls()
        argv = calls[1]["argv"]
        self.assertEqual(argv[:2], ["exec", "resume"])
        self.assertEqual(argv[-2:], ["thread-fresh-0001", "-"])
        self.assertIn('sandbox_mode="read-only"', argv)
        self.assertEqual(calls[1]["cwd"], str(self.e.project.resolve()))
        self.assertIn("Follow-up review", calls[1]["stdin"])
        result = self.result_json(r.stdout)
        self.assertTrue(result["meta"]["followup"])
        self.assertEqual(result["meta"]["threadId"], "thread-fresh-0001")

    def test_followup_falls_back_to_fresh_when_resume_fails(self):
        self.assertEqual(self.e.review().returncode, 0)
        r = self.e.review("--followup", FAKE_CODEX_RESUME_MODE="error")
        self.assertEqual(r.returncode, 0, r.stderr)
        argvs = [c["argv"] for c in self.e.exec_calls()]
        self.assertEqual(argvs[1][1], "resume")
        self.assertNotEqual(argvs[2][1], "resume")
        self.assertIn("External Reviewer Instructions", self.e.exec_calls()[2]["stdin"])  # full instructions again
        result = self.result_json(r.stdout)
        self.assertFalse(result["meta"]["followup"])
        self.assertEqual(result["meta"]["resumeFailedThreadId"], "thread-fresh-0001")
        self.assertIn("ran a fresh review instead", r.stdout)

    def test_transient_resume_and_fresh_failure_keeps_saved_thread(self):
        self.assertEqual(self.e.review().returncode, 0)
        thread_files = list((self.e.state_home / "external-reviewer" / "threads").glob("*.json"))
        before = thread_files[0].read_text()
        r = self.e.review("--followup", FAKE_CODEX_MODE="error")
        self.assertEqual(r.returncode, 6)
        self.assertEqual(len(self.e.exec_calls()), 3)  # first review, failed resume, failed fresh
        self.assertEqual(thread_files[0].read_text(), before)

    def test_non_fatal_error_event_still_gets_malformed_retry(self):
        r = self.e.review(FAKE_CODEX_MODE="error_event_malformed")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.e.exec_calls()), 2)

    def test_followup_quota_error_is_not_retried_fresh(self):
        self.assertEqual(self.e.review().returncode, 0)
        r = self.e.review("--followup", FAKE_CODEX_RESUME_MODE="quota_error")
        self.assertEqual(r.returncode, 6)
        self.assertEqual(len(self.e.exec_calls()), 2)

    def test_fallback_timeout_mentions_failed_resume(self):
        self.assertEqual(self.e.review().returncode, 0)
        r = self.e.review("--followup", "--timeout", "2", FAKE_CODEX_RESUME_MODE="error", FAKE_CODEX_MODE="hang")
        self.assertEqual(r.returncode, 4)
        self.assertIn("fresh fallback review", r.stderr)
        self._kill_pid_quietly(int((self.e.tmp / "pid").read_text()))

    def test_failed_turn_with_exit_0_is_classified_not_retried(self):
        r = self.e.review(FAKE_CODEX_MODE="turn_failed_quota")
        self.assertEqual(r.returncode, 6)
        self.assertIn("quota or rate limit", r.stderr)
        self.assertEqual(len(self.e.exec_calls()), 1)

    @staticmethod
    def _kill_quietly(proc):
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=10)

    @staticmethod
    def _kill_pid_quietly(pid):
        try:
            os.kill(pid, 9)
        except (ProcessLookupError, PermissionError):
            pass

    def test_sigterm_kills_codex_child(self):
        env = dict(self.e.env, FAKE_CODEX_MODE="hang")
        proc = subprocess.Popen(
            [sys.executable, str(REVIEWER), "review", "--brief", str(self.e.brief), "--cwd", str(self.e.project)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(self._kill_quietly, proc)
        pidfile = self.e.tmp / "pid"
        deadline = time.monotonic() + 20
        # Wait for content, not just existence: the fake creates the file before writing the pid.
        while not (pidfile.exists() and pidfile.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(pidfile.exists() and pidfile.read_text().strip(), "fake codex never started")
        child = int(pidfile.read_text())
        self.addCleanup(self._kill_pid_quietly, child)  # don't leak the 600s sleeper if an assert fails
        proc.terminate()
        proc.communicate(timeout=30)
        self.assertNotEqual(proc.returncode, 0)
        time.sleep(0.3)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_non_utf8_brief_exits_7(self):
        self.e.brief.write_bytes(b"\xff\xfe broken")
        r = self.e.review()
        self.assertEqual(r.returncode, 7)
        self.assertNotIn("Traceback", r.stderr)

    def test_ascii_stdout_does_not_crash_review(self):
        r = self.e.review(PYTHONIOENCODING="ascii")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_non_utf8_config_exits_2(self):
        self.e.config_file.write_bytes(b"\xff\xfe")
        r = self.e.review()
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_same_second_run_dirs_do_not_collide(self):
        old = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(self.e.state_home)
        try:
            dirs = {reviewer.new_run_dir("proj-1234") for _ in range(5)}
        finally:
            if old is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old
        self.assertEqual(len(dirs), 5)

    def test_followup_without_previous_thread_runs_fresh(self):
        r = self.e.review("--followup")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotEqual(self.e.exec_calls()[0]["argv"][1], "resume")
        self.assertIn("no previous thread", r.stdout)


class UnitTests(unittest.TestCase):
    def setUp(self):
        self.schema = reviewer.load_schema()

    def valid(self):
        return {
            "verdict": "ISSUES",
            "summary": "s",
            "issues": [dict(id="R1", severity="major", title="t", location=None, evidence="e", recommendation="r")],
            "unverified": [],
        }

    def test_schema_accepts_valid(self):
        self.assertEqual(reviewer.validate_schema(self.valid(), self.schema), [])

    def test_schema_rejects_bad_severity_extra_and_missing(self):
        v = self.valid()
        v["issues"][0]["severity"] = "blocker"
        v["extra"] = 1
        del v["unverified"]
        errors = reviewer.validate_schema(v, self.schema)
        self.assertTrue(any("blocker" in e for e in errors))
        self.assertTrue(any("unexpected property 'extra'" in e for e in errors))
        self.assertTrue(any("missing required 'unverified'" in e for e in errors))

    def test_schema_is_strict_mode_compatible(self):
        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "object":
                    self.assertIs(node.get("additionalProperties"), False)
                    self.assertEqual(sorted(node.get("required", [])), sorted(node.get("properties", {})))
                for v in node.values():
                    walk(v)

        walk(self.schema)

    def classify(self, rc, stderr="", errors=(), fatal=()):
        ev = {"errors": list(errors) + list(fatal), "fatal_errors": list(fatal), "turn_failed": bool(fatal)}
        return reviewer.classify_failure(rc, stderr, ev)

    def test_incidental_401_429_are_not_auth_or_quota(self):
        err = self.classify(1, "Traceback: parse error at line 401, column 429")
        self.assertEqual(err.code, reviewer.EXIT_CODEX_ERROR)
        self.assertFalse(err.quota)

    def test_anchored_status_codes_are_recognised(self):
        self.assertEqual(self.classify(1, "ERROR: unexpected status 401 from backend").code, reviewer.EXIT_CODEX_UNAVAILABLE)
        self.assertTrue(self.classify(1, "ERROR: HTTP 429 returned").quota)
        self.assertEqual(self.classify(1, "ERROR: 401 Unauthorized").code, reviewer.EXIT_CODEX_UNAVAILABLE)
        self.assertTrue(self.classify(1, "You've hit your usage limit.").quota)

    def test_earlier_non_fatal_error_events_are_ignored(self):
        err = self.classify(1, "ERROR: stream disconnected",
                            errors=["Reconnecting... rate limit exceeded (429)", "stream disconnected"])
        self.assertEqual(err.code, reviewer.EXIT_CODEX_ERROR)
        self.assertFalse(err.quota)

    def test_exit_0_uses_only_the_failed_turn_message(self):
        err = self.classify(0, "", errors=["Reconnecting... rate limit exceeded"], fatal=["context window exceeded"])
        self.assertFalse(err.quota)
        self.assertIn("failed turn", err.message)
        self.assertTrue(self.classify(0, "", fatal=["You've hit your usage limit"]).quota)

    def test_last_reconnect_notice_is_not_decisive(self):
        err = self.classify(1, "Reconnecting... 2/5 (rate limit exceeded)\nERROR: panic in worker",
                            errors=["Reconnecting... 2/5 (rate limit exceeded, status 429)"])
        self.assertEqual(err.code, reviewer.EXIT_CODEX_ERROR)
        self.assertFalse(err.quota)

    def test_terminal_rate_limit_is_still_quota(self):
        err = self.classify(1, "", errors=["Reconnecting... 5/5", "exceeded retry limit, last status: 429 Too Many Requests"])
        self.assertTrue(err.quota)
        self.assertTrue(self.classify(1, "Reconnecting... 1/5\nERROR: You've hit your usage limit.").quota)
        # Reconnect notices that are the only evidence still count.
        self.assertTrue(self.classify(1, "", errors=["Reconnecting... 5/5 (rate limit exceeded)"]).quota)
        self.assertTrue(self.classify(1, "Reconnecting... 5/5 (too many requests)").quota)

    def test_rate_limit_reconnect_counts_when_only_banners_remain(self):
        err = self.classify(1, "codex: using model gpt-x\nReconnecting... 5/5 (rate limit exceeded)")
        self.assertTrue(err.quota)
        err = self.classify(1, "WARN: config deprecated", errors=["Reconnecting... 5/5 (status 429)"])
        self.assertTrue(err.quota)

    def test_recovered_rate_limit_before_the_real_error_is_not_quota(self):
        self.assertFalse(self.classify(1, "Reconnecting... 1/5 (rate limit exceeded)\nNo session found with id abc").quota)
        self.assertFalse(self.classify(1, "", errors=["Reconnecting... 1/5 (rate limit exceeded)", "Session abc not found"]).quota)
        self.assertFalse(self.classify(1, "Reconnecting... 1/5 (rate limit exceeded)\nthread 'main' panicked at x.rs:1").quota)

    def test_terminal_rate_limit_reconnect_after_a_warning_is_quota(self):
        err = self.classify(1, "WARN: failed to load MCP server foo\nReconnecting... 5/5 (rate limit exceeded)")
        self.assertTrue(err.quota)
        self.assertIn("rate limit exceeded", err.message)

    def test_underscored_error_codes_are_quota(self):
        self.assertTrue(self.classify(1, 'ERROR: {"code": "rate_limit_exceeded"}').quota)
        self.assertTrue(self.classify(1, 'ERROR: {"type": "usage_limit_reached"}').quota)
        self.assertTrue(self.classify(1, "ERROR: rate limit hit").quota)
        self.assertTrue(self.classify(1, "ERROR: quota exhausted").quota)

    def test_failed_turn_message_is_not_repeated(self):
        err = self.classify(1, "", fatal=["context window exceeded"])
        self.assertEqual(err.message.count("context window exceeded"), 1)

    def test_run_tolerates_non_utf8_output(self):
        proc = reviewer._run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff ok\\n')"])
        self.assertIn("ok", proc.stdout)

    def test_non_utf8_output_file_is_malformed_not_a_crash(self):
        out = Path(tempfile.mkdtemp(prefix="er-test-")) / "out.json"
        self.addCleanup(shutil.rmtree, out.parent, True)
        out.write_bytes(b'{"verdict": "\xff"}')
        data, err = reviewer.read_output(out, self.schema)
        self.assertIsNone(data)
        self.assertIn("UTF-8", err)

    def test_unrunnable_binary_is_codex_unavailable(self):
        d = Path(tempfile.mkdtemp(prefix="er-test-"))
        self.addCleanup(shutil.rmtree, d, True)
        bogus = d / "codex"
        bogus.write_text("not a program\n")
        bogus.chmod(0o755)
        with self.assertRaises(reviewer.ReviewerError) as ctx:
            reviewer._run([str(bogus), "--version"])
        self.assertEqual(ctx.exception.code, reviewer.EXIT_CODEX_UNAVAILABLE)

    def test_model_family(self):
        self.assertEqual(reviewer.model_family("gpt-6-luna"), "gpt-6")
        self.assertEqual(reviewer.model_family("gpt-5.6-terra"), "gpt-5.6")
        self.assertEqual(reviewer.model_family("o3"), "o3")
        self.assertEqual(reviewer.model_family("o4-mini"), "o4")
        self.assertEqual(reviewer.model_family("gpt-4o"), reviewer.model_family("gpt-4o-mini"))
        self.assertEqual(reviewer.model_family("gpt-test-luna"), "gpt-test")

    def test_exit_code_constants(self):
        self.assertEqual(
            [reviewer.EXIT_OK, reviewer.EXIT_NOT_CONFIGURED, reviewer.EXIT_CODEX_UNAVAILABLE, reviewer.EXIT_TIMEOUT,
             reviewer.EXIT_MALFORMED, reviewer.EXIT_CODEX_ERROR, reviewer.EXIT_INVALID_INPUT],
            [0, 2, 3, 4, 5, 6, 7],
        )


if __name__ == "__main__":
    unittest.main()
