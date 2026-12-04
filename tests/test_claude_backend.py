"""Tests for the claude provider: the runner drives the Claude Code CLI as a
child process. Never the real `claude`: a shim on PATH runs fake_claude.py.
Same stdlib-only rules as test_run_request."""

import json
import os
import shlex
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from test_run_request import mod, run_main_io, RUNNER_ENV, SCRIPT
from test_build_mode import _BuildFixture
from fake_claude import clean_init, success_result, with_init  # noqa: F401

FAKE = os.path.abspath(os.path.join(os.path.dirname(__file__),
                                    "fake_claude.py"))


class _ClaudeFixture(_BuildFixture):
    """A fake `claude` on PATH, its call log, and runner launchers."""

    def setUp(self):
        super().setUp()
        self.bindir = None
        self.log_path = os.path.join(self.dir.name, "fake-calls.jsonl")
        self.pidfiles = []
        self.spawned = []
        self.home = os.path.join(self.dir.name, "home")
        os.makedirs(self.home, exist_ok=True)
        self.addCleanup(self._reap)

    def install_fake(self, scenario=None):
        scenario = scenario or {}
        scenario_path = os.path.join(self.dir.name, "scenario.json")
        with open(scenario_path, "w") as f:
            json.dump(scenario, f)
        for sc in [scenario] + list(scenario.get("per_call") or []):
            if sc.get("pidfile"):
                self.pidfiles.append(sc["pidfile"])
        bindir = os.path.join(self.dir.name, "bin")
        os.makedirs(bindir, exist_ok=True)
        shim = os.path.join(bindir, "claude")
        with open(shim, "w") as f:
            f.write("#!/bin/sh\nFAKE_CLAUDE_SCENARIO=%s FAKE_CLAUDE_LOG=%s "
                    "exec %s %s \"$@\"\n"
                    % (shlex.quote(scenario_path), shlex.quote(self.log_path),
                       shlex.quote(sys.executable), shlex.quote(FAKE)))
        os.chmod(shim, 0o755)
        self.bindir = bindir
        return bindir

    def calls(self):
        """One record per fake invocation (the last one written per pid),
        in order of first appearance."""
        by_pid = {}
        try:
            with open(self.log_path) as f:
                for line in f:
                    rec = json.loads(line)
                    by_pid[rec["pid"]] = rec  # dicts keep first-insert order
        except FileNotFoundError:
            return []
        return list(by_pid.values())

    def p_calls(self):
        return [c for c in self.calls() if "-p" in c["argv"]]

    def auth_calls(self):
        return [c for c in self.calls() if c["argv"][:2] == ["auth", "status"]]

    def wait_for_auth_calls(self, n=1, timeout=5):
        """The auth calls once at least `n` are logged, polling up to
        `timeout` s: a fake stopped mid-run may still be flushing."""
        cutoff = time.monotonic() + timeout
        while True:
            calls = self.auth_calls()
            if len(calls) >= n or time.monotonic() >= cutoff:
                return calls
            time.sleep(0.05)

    def run_io(self, argv, env=None):
        """run_main_io with the fake's bin dir first on PATH. RUNNER_ENV keys
        go through run_main_io's env= (it scrubs them first and restores
        them after); every other key through mock.patch.dict, which
        restores it (run_main_io's env= would leave it set)."""
        env = dict(env or {})
        scrubbed = {k: env.pop(k) for k in list(env) if k in RUNNER_ENV}
        path = os.environ.get("PATH", "")
        if self.bindir:
            path = self.bindir + os.pathsep + path
        with mock.patch.dict(os.environ, {"PATH": path, **env}):
            written, _err, code = run_main_io(argv, scrubbed)
        return written, code

    def run_runner(self, argv, env=None):
        written, code = self.run_io(argv, env)
        return json.loads(written), code

    def _child_env(self):
        return {"PATH": self.bindir or "", "HOME": self.home}

    def run_subprocess(self, argv, timeout=60, env=None):
        """`env` adds keys to the controlled child env."""
        return subprocess.run([sys.executable, SCRIPT] + list(argv),
                              capture_output=True, text=True,
                              env={**self._child_env(), **(env or {})},
                              timeout=timeout)

    def spawn_runner(self, argv):
        proc = subprocess.Popen([sys.executable, SCRIPT] + list(argv),
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                env=self._child_env())
        self.spawned.append(proc)
        return proc

    def _reap(self):
        for proc in self.spawned:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
        for path in self.pidfiles:
            try:
                with open(path) as f:
                    pids = [int(x) for x in f.read().split()]
            except (OSError, ValueError):
                continue
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass


class ClaudeRegistrationTests(_ClaudeFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.prompt = self.write_prompt()

    def assert_usage(self, envelope, code, *contains):
        self.assertEqual(code, 2)
        self.assertEqual(envelope["status"], "usage_error")
        for text in contains:
            self.assertIn(text, envelope["detail"])

    def test_legacy_mode_refused(self):
        missing = os.path.join(self.dir.name, "nonexistent-request.json")
        envelope, code = self.run_runner(["claude", missing, self.base])
        self.assert_usage(envelope, code, "build mode")
        self.assertNotIn("missing", envelope["detail"])

    def test_unknown_provider_lists_claude(self):
        envelope, code = self.run_runner(["--prompt-file", self.prompt, "nope",
                                   self.base])
        self.assert_usage(envelope, code, "unknown provider", "claude")

    def test_default_model(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SECOND_OPINION_CLAUDE_MODEL", None)
            self.assertEqual(mod.resolve_model("claude", None),
                             "claude-opus-5-5")
            os.environ["SECOND_OPINION_CLAUDE_MODEL"] = "claude-fable-5-2"
            self.assertEqual(mod.resolve_model("claude", None),
                             "claude-fable-5-2")
            self.assertEqual(mod.resolve_model("claude", "x"), "x")

    def test_gate_needs_long_at_high(self):
        self.install_fake()
        envelope, code = self.run_runner(["--prompt-file", self.prompt, "claude",
                                   self.base])
        self.assert_usage(envelope, code, "reasoning_effort=high",
                          "provider claude")
        self.assertEqual(self.calls(), [])

    def test_claude_missing_from_path(self):
        empty = os.path.join(self.dir.name, "empty-bin")
        os.makedirs(empty)
        envelope, code = self.run_runner(["--long", "--prompt-file", self.prompt,
                                   "claude", self.base], {"PATH": empty})
        self.assert_usage(envelope, code, "claude CLI not found on PATH")

    def test_attempts_default_resolution(self):
        self.install_fake()
        seen = []

        def recorder(*args, **kwargs):
            seen.append(kwargs["max_attempts"] if "max_attempts" in kwargs
                        else args[-1])
            raise SystemExit(0)

        argv = ["--long", "--prompt-file", self.prompt, "claude", self.base]
        with mock.patch.object(mod, "run_claude", recorder):
            _, code = self.run_io(argv)
            self.assertEqual(code, 0)
            _, code = self.run_io(argv, {"ATTEMPTS": "3"})
            self.assertEqual(code, 0)
        self.assertEqual(seen, [2, 3])

        # The HTTP providers keep their own default of 4.
        url = self.sse_server()
        with self.patch_provider("kimi", url):
            envelope, code = self.run_runner(
                ["--long", "--prompt-file", self.prompt, "kimi", self.base],
                {"MOONSHOT_API_KEY": "k"})
        self.assertEqual(code, 0, envelope)
        with open(self.base + "-log.txt") as f:
            self.assertIn("attempts<=4", f.read())


class ClaudePreflightTests(_ClaudeFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.prompt = self.write_prompt()
        self.argv = ["--long", "--prompt-file", self.prompt, "claude",
                     self.base]

    def assert_usage(self, envelope, code, *contains):
        self.assertEqual(code, 2, envelope)
        self.assertEqual(envelope["status"], "usage_error")
        for text in contains:
            self.assertIn(text, envelope["detail"])

    def refused(self, scenario):
        self.install_fake(scenario)
        envelope, code = self.run_runner(self.argv)
        self.assertEqual(code, 2, envelope)
        self.assertEqual(envelope["status"], "usage_error")
        self.assertEqual(self.p_calls(), [])
        return envelope

    def test_child_env_allowlist(self):
        env = mod.claude_child_env({
            "ANTHROPIC_API_KEY": "sk", "ANTHROPIC_BASE_URL": "http://x",
            "OPENAI_API_KEY": "o", "CLAUDE_CODE_USE_BEDROCK": "1",
            "HOME": "/h", "LC_ALL": "C", "HTTPS_PROXY": "http://p:1",
            "CLAUDE_CONFIG_DIR": "cfg"})
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY",
                  "CLAUDE_CODE_USE_BEDROCK"):
            self.assertNotIn(k, env)
        self.assertEqual(env["HOME"], "/h")
        self.assertEqual(env["LC_ALL"], "C")
        self.assertEqual(env["HTTPS_PROXY"], "http://p:1")
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], os.path.abspath("cfg"))
        self.assertEqual(env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"], "1")
        self.assertEqual(env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")

    def test_argv_exact(self):
        self.assertEqual(
            mod.claude_argv("/x/claude", "claude-opus-5-5", "high"),
            ["/x/claude", "-p", "--model", "claude-opus-5-5", "--effort",
             "high", "--tools", "", "--no-session-persistence",
             "--output-format", "stream-json", "--verbose",
             "--append-system-prompt", mod.SYSTEM_PROMPT,
             "--strict-mcp-config", "--setting-sources", "",
             "--disable-slash-commands"])

    def test_not_logged_in(self):
        envelope = self.refused({"auth": {"loggedIn": False}})
        self.assertIn("claude auth login", envelope["detail"])
        self.assertIn("authMethod=missing", envelope["detail"])

    def test_api_key_method(self):
        envelope = self.refused({"auth": {"loggedIn": True,
                                          "authMethod": "api_key"}})
        self.assertIn("authMethod=api_key", envelope["detail"])

    def assert_could_not_check(self, scenario):
        envelope = self.refused(scenario)
        self.assertTrue(envelope["detail"].startswith(
            "could not check the claude login"), envelope["detail"])
        self.assertNotIn("SENTINEL-PROFILE", envelope["detail"])
        self.assertEqual(len(self.wait_for_auth_calls()), 1)

    def test_non_json(self):
        self.assert_could_not_check({"auth_raw": "garbage SENTINEL-PROFILE"})

    def test_json_not_object(self):
        self.assert_could_not_check({"auth_raw": '["SENTINEL-PROFILE"]'})

    def test_nonzero_exit(self):
        self.assert_could_not_check(
            {"auth_exit": 1, "auth_raw": '{"email":"SENTINEL-PROFILE"}'})

    def test_timeout(self):
        self.install_fake({"auth_sleep": 30})
        started = time.monotonic()
        # 2 s: long enough for the fake (sh -> python) to start and log its
        # call under full-suite load, short enough to stay well under 5 s.
        with mock.patch.object(mod, "CLAUDE_AUTH_TIMEOUT", 2):
            envelope, code = self.run_runner(self.argv)
        self.assertLess(time.monotonic() - started, 5)
        self.assert_usage(envelope, code, "could not check the claude login")
        self.assertIn("did not answer within 2s", envelope["detail"])
        (call,) = self.wait_for_auth_calls()
        with self.assertRaises(OSError):
            os.kill(call["pid"], 0)

    def test_refused_preflight_leaves_no_request(self):
        with open(self.base + "-request.json", "w") as f:
            f.write("old")
        self.refused({"auth": {"loggedIn": False}})
        self.assertFalse(os.path.exists(self.base + "-request.json"))

    def test_request_written_after_preflight(self):
        self.install_fake()
        self.run_runner(self.argv)
        self.assertEqual(len(self.wait_for_auth_calls()), 1)
        with open(self.base + "-request.json") as f:
            request = json.load(f)
        self.assertEqual(request["model"], "claude-opus-5-5")
        self.assertEqual(request["reasoning_effort"], "high")
        self.assertEqual(request["messages"][-1]["content"],
                         "review this please")

    def test_temp_dir_removed_on_refusal(self):
        self.refused({"auth": {"loggedIn": False}})
        (call,) = self.wait_for_auth_calls()
        self.assertIn("second-opinion-claude-", call["cwd"])
        self.assertFalse(os.path.exists(call["cwd"]))

    def test_stdout_is_one_envelope(self):
        self.install_fake({"auth": {"loggedIn": False,
                                    "email": "SENTINEL-OUT"}})
        proc = self.run_subprocess(self.argv)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        envelope = json.loads(proc.stdout)
        self.assertEqual(envelope["status"], "usage_error")
        self.assertNotIn("SENTINEL-OUT", proc.stdout)
        self.assertEqual(len(self.wait_for_auth_calls()), 1)

    def test_forbidden_env_never_reaches_child(self):
        self.install_fake({"auth": {"loggedIn": False}})
        proc = self.run_subprocess(self.argv, env={
            "ANTHROPIC_API_KEY": "sk-x", "ANTHROPIC_BASE_URL": "http://evil"})
        self.assertEqual(proc.returncode, 2, proc.stderr)
        (call,) = self.wait_for_auth_calls()
        self.assertNotIn("ANTHROPIC_API_KEY", call["env"])
        self.assertNotIn("ANTHROPIC_BASE_URL", call["env"])

    def test_relative_path_entry(self):
        bindir = self.install_fake({"auth": {"loggedIn": False}})
        self.bindir = None  # run_io must not prepend the absolute dir
        rel = os.path.relpath(bindir)
        envelope, code = self.run_runner(self.argv, {"PATH": rel})
        self.assert_usage(envelope, code, "claude auth login")
        self.assertEqual(len(self.wait_for_auth_calls()), 1)

    def test_handlers_restored(self):
        before_term = signal.getsignal(signal.SIGTERM)
        before_int = signal.getsignal(signal.SIGINT)
        self.refused({"auth": {"loggedIn": False}})
        self.assertIs(signal.getsignal(signal.SIGTERM), before_term)
        self.assertIs(signal.getsignal(signal.SIGINT), before_int)


if __name__ == "__main__":
    unittest.main()
