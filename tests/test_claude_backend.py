"""Tests for the claude provider: the runner drives the Claude Code CLI as a
child process. Never the real `claude`: a shim on PATH runs fake_claude.py.
Same stdlib-only rules as test_run_request."""

import json
import os
import shlex
import signal
import subprocess
import sys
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

    def run_subprocess(self, argv, timeout=60):
        return subprocess.run([sys.executable, SCRIPT] + list(argv),
                              capture_output=True, text=True,
                              env=self._child_env(), timeout=timeout)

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


if __name__ == "__main__":
    unittest.main()
