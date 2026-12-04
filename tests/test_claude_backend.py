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
        self.spawned = []
        self.home = os.path.join(self.dir.name, "home")
        os.makedirs(self.home, exist_ok=True)
        self.addCleanup(self._reap)

    def install_fake(self, scenario=None):
        scenario = scenario or {}
        scenario_path = os.path.join(self.dir.name, "scenario.json")
        with open(scenario_path, "w") as f:
            json.dump(scenario, f)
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
        """`env` adds keys to the controlled child env. On timeout the whole
        process group goes (the runner and any fake it started), then
        TimeoutExpired propagates."""
        proc = self.spawn_runner(argv, env, text=True)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._killpg(proc)
            proc.communicate()
            raise
        return subprocess.CompletedProcess(proc.args, proc.returncode,
                                           out, err)

    def spawn_runner(self, argv, env=None, text=False):
        """The runner as a session leader, so _reap can kill its whole group:
        the fakes it starts inherit the group."""
        proc = subprocess.Popen([sys.executable, SCRIPT] + list(argv),
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=text,
                                env={**self._child_env(), **(env or {})},
                                start_new_session=True)
        self.spawned.append(proc)
        return proc

    @staticmethod
    def _killpg(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _reap(self):
        # Only subprocess runners: an in-process run's fakes share the test
        # process's group (killpg there would kill the test runner), and the
        # runner's own finally stops them.
        # A runner that has already exited stopped its own fakes; killing
        # its group then could hit a reused process-group id.
        for proc in self.spawned:
            if proc.poll() is None:
                self._killpg(proc)
            proc.communicate()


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

    def test_child_env_absolute_config_dir_unchanged(self):
        for value in ("/a/b/", "//a//b", "/a/./b/../c"):
            env = mod.claude_child_env({"CLAUDE_CONFIG_DIR": value})
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], value)
        self.assertNotIn("CLAUDE_CONFIG_DIR",
                         mod.claude_child_env({"CLAUDE_CONFIG_DIR": ""}))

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

    def test_third_party_api_provider_refused(self):
        envelope = self.refused({"auth": {"loggedIn": True,
                                          "authMethod": "claude.ai",
                                          "apiProvider": "bedrock"}})
        self.assertIn("apiProvider=bedrock", envelope["detail"])
        self.assertIn("Nothing was sent.", envelope["detail"])
        envelope = self.refused({"auth": {"loggedIn": True,
                                          "authMethod": "claude.ai",
                                          "apiProvider": ["x" * 200]}})
        self.assertIn("apiProvider=[\"xxx", envelope["detail"])
        self.assertLess(len(envelope["detail"]), 300)

    def test_first_party_api_provider_accepted(self):
        self.install_fake({"auth": {"loggedIn": True,
                                    "authMethod": "claude.ai",
                                    "apiProvider": "firstParty"}})
        envelope, code = self.run_runner(self.argv)
        self.assertEqual(code, 0, envelope)
        self.assertEqual(len(self.p_calls()), 1)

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

    def test_signed_out_nonzero_exit_gives_login_hint(self):
        # The real CLI signed out: exit 1, JSON with loggedIn false.
        envelope = self.refused({"auth_exit": 1, "auth_raw":
                                 '{"loggedIn": false, "email": "SENTINEL"}'})
        self.assertIn("claude auth login", envelope["detail"])
        self.assertIn("Nothing was sent.", envelope["detail"])
        self.assertNotIn("could not check", envelope["detail"])
        self.assertNotIn("SENTINEL", envelope["detail"])
        self.assertEqual(len(self.wait_for_auth_calls()), 1)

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

    def test_refused_preflight_clears_stale_outputs(self):
        for suffix in mod.CLAUDE_STALE:
            with open(self.base + suffix, "w") as f:
                f.write("OLD")
        self.refused({"auth": {"loggedIn": False}})
        for suffix in mod.CLAUDE_STALE:
            self.assertFalse(os.path.exists(self.base + suffix), suffix)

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


def error_result(status, text="API Error: something"):
    return {"type": "result", "subtype": "success", "is_error": True,
            "api_error_status": status, "stop_reason": "stop_sequence",
            "result": text, "usage": {}, "total_cost_usd": 0}


class _ClaudeRunFixture(_ClaudeFixture):
    """Run helpers shared by the outcome, isolation and cancel tests (no
    test methods here, so subclasses collect none twice)."""

    def setUp(self):
        super().setUp()
        self.prompt = self.write_prompt()
        self.argv = ["--long", "--prompt-file", self.prompt, "claude",
                     self.base]

    def run_claude(self, scenario, env=None, argv=None, retry=False):
        self.install_fake(scenario)
        if retry:
            with mock.patch.object(mod, "claude_backoff",
                                   lambda *a, **k: True):
                return self.run_runner(argv or self.argv, env)
        return self.run_runner(argv or self.argv, env)

    def read(self, suffix):
        with open(self.base + suffix) as f:
            return f.read()

    def assert_failed(self, envelope, code, error_class, attempts):
        self.assertEqual(code, 1, envelope)
        self.assertEqual(envelope["status"], "failed")
        self.assertEqual(envelope["provider"], "claude")
        self.assertEqual(envelope["error_class"], error_class, envelope)
        self.assertEqual(envelope["attempts"], attempts, envelope)

    def assert_pids_gone(self, pidfile):
        pids = [c["pid"] for c in self.p_calls()]
        try:
            with open(pidfile) as f:
                pids += [int(x) for x in f.read().split()]
        except OSError:
            pass
        for pid in pids:
            with self.assertRaises(OSError):
                os.kill(pid, 0)


class ClaudeOutcomeTests(_ClaudeRunFixture, unittest.TestCase):
    # --- success -----------------------------------------------------------

    def test_success(self):
        result = success_result()
        argv = ["--long", "--model", "claude-fable-5-2", "--prompt-file",
                self.prompt, "claude", self.base]
        envelope, code = self.run_claude(
            {"lines": [clean_init(model="claude-fable-5-2-x"), result]},
            argv=argv)
        self.assertEqual(code, 0, envelope)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["provider"], "claude")
        self.assertEqual(envelope["model"], "claude-fable-5-2")
        self.assertEqual(envelope["effective_model"], "claude-fable-5-2-x")
        self.assertIsNone(envelope["http_status"])
        self.assertEqual(envelope["attempts"], 1)
        self.assertEqual(envelope["usage"], result["usage"])
        self.assertEqual(envelope["cost_usd_equivalent"],
                         result["total_cost_usd"])
        self.assertTrue(envelope["raw_path"].endswith("-raw.jsonl"))
        self.assertEqual(envelope["finish_reason"], "end_turn")
        self.assertEqual(self.read("-text.md"), "the review")
        self.assertEqual(envelope["chars"], 10)
        (call,) = self.p_calls()
        self.assertFalse(os.path.exists(call["cwd"]))
        with open(self.prompt, "rb") as f:
            self.assertEqual(call["stdin_len"], len(f.read()))
        self.assertFalse(os.path.exists(self.base + "-pid.txt"))

    def test_no_redaction_and_no_leak(self):
        address = "a.person@contoso.com"
        self.write_prompt("mail %s about it" % address)
        url = self.json_server()
        with self.patch_provider("kimi", url):
            envelope, code = self.run_runner(
                ["--long", "--no-stream", "--prompt-file", self.prompt,
                 "kimi", self.base], {"MOONSHOT_API_KEY": "k"})
        self.assertEqual(code, 0, envelope)
        self.assertIn("redactions", envelope)
        envelope, code = self.run_claude({"lines": with_init(
            success_result())})
        self.assertEqual(code, 0, envelope)
        self.assertNotIn("redactions", envelope)
        self.assertIn(address, self.read("-request.json"))

    def test_prompt_snapshot_survives_prompt_change(self):
        with open(self.prompt, "rb") as f:
            size = len(f.read())

        def backoff_and_delete(attempt, logline, deadline_ts, latch):
            os.remove(self.prompt)
            return True

        self.install_fake({"per_call": [
            {"lines": [clean_init(), error_result(500)]},
            {"lines": with_init(success_result())}]})
        with mock.patch.object(mod, "claude_backoff", backoff_and_delete):
            envelope, code = self.run_runner(self.argv)
        self.assertEqual(code, 0, envelope)
        self.assertEqual(envelope["attempts"], 2)
        self.assertEqual([c["stdin_len"] for c in self.p_calls()],
                         [size, size])

    def test_prompt_named_like_an_output(self):
        # The stale cleanup removes <base>-raw.jsonl before the spawn; the
        # child still gets the prompt, and the capture is its own file.
        prompt = self.base + "-raw.jsonl"
        with open(prompt, "w") as f:
            f.write("review this please")
        argv = ["--long", "--prompt-file", prompt, "claude", self.base]
        envelope, code = self.run_claude(
            {"lines": with_init(success_result())}, argv=argv)
        self.assertEqual(code, 0, envelope)
        (call,) = self.p_calls()
        self.assertEqual(call["stdin_len"], len("review this please"))

    def test_text_written_as_utf8_under_ascii_locale(self):
        text = "Gr\u00fc\u00dfe \u2014 \u2713 \U0001F600"
        self.install_fake({"lines": with_init(success_result(text))})
        proc = self.run_subprocess(self.argv, env={
            "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0",
            "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": ""})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        envelope = json.loads(proc.stdout)
        self.assertEqual(envelope["status"], "completed")
        with open(self.base + "-envelope.json") as f:
            self.assertEqual(json.load(f)["status"], "completed")
        with open(self.base + "-text.md", encoding="utf-8") as f:
            self.assertEqual(f.read(), text)

    def test_non_finite_numbers_dropped(self):
        result = ('{"type": "result", "subtype": "success", '
                  '"is_error": false, "stop_reason": "end_turn", '
                  '"result": "ok", "usage": {"input_tokens": NaN, '
                  '"output_tokens": 3, "cache": {"x": Infinity, "y": 1}, '
                  '"list": [1, -Infinity]}, "total_cost_usd": 1e999}')
        envelope, code = self.run_claude({"lines": [clean_init(), result]})
        self.assertEqual(code, 0, envelope)

        def no_constants(name):
            raise ValueError("non-finite constant %s in the envelope" % name)

        with open(self.base + "-envelope.json") as f:
            on_disk = json.loads(f.read(), parse_constant=no_constants)
        self.assertEqual(on_disk["usage"], {"output_tokens": 3,
                                            "cache": {"y": 1}, "list": [1]})
        self.assertIsNone(on_disk["cost_usd_equivalent"])

    def test_forbidden_env_never_reaches_child_p(self):
        self.install_fake()
        proc = self.run_subprocess(self.argv, env={
            "ANTHROPIC_API_KEY": "sk-x", "ANTHROPIC_BASE_URL": "http://evil",
            "OPENAI_API_KEY": "o"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (call,) = self.p_calls()
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
                  "OPENAI_API_KEY"):
            self.assertNotIn(k, call["env"])
        self.assertEqual(call["env"]["CLAUDE_CODE_DISABLE_CLAUDE_MDS"], "1")

    def test_thinking_progress_lines_tolerated(self):
        progress = [{"type": "system", "subtype": "thinking_tokens",
                     "tokens": i} for i in range(50)]
        envelope, code = self.run_claude(
            {"lines": with_init(*progress, success_result())})
        self.assertEqual(code, 0, envelope)
        self.assertEqual(envelope["status"], "completed")

    def test_partial_on_max_tokens(self):
        result = dict(success_result("cut off"), stop_reason="max_tokens")
        envelope, code = self.run_claude({"lines": with_init(result)})
        self.assertEqual(code, 3, envelope)
        self.assertEqual(envelope["status"], "partial")
        self.assertEqual(envelope["detail"], mod.cap_detail("max_tokens"))
        self.assertEqual(self.read("-text.md"), "cut off")

        result = dict(success_result(""), stop_reason="max_tokens")
        envelope, code = self.run_claude({"lines": with_init(result)})
        self.assert_failed(envelope, code, "output_cap", 1)

    def test_empty_retried_then_failed(self):
        envelope, code = self.run_claude(
            {"lines": with_init(success_result(""))}, retry=True)
        self.assert_failed(envelope, code, "empty", 2)
        self.assertEqual(len(self.p_calls()), 2)
        self.assertFalse(os.path.exists(self.base + "-text.md"))

    def assert_final_status(self, status, error_class):
        envelope, code = self.run_claude(
            {"lines": [clean_init(), error_result(status, "API Error %d: x"
                                                  % status)]}, retry=True)
        self.assert_failed(envelope, code, error_class, 1)
        self.assertEqual(envelope["http_status"], status)
        self.assertTrue(envelope["detail"].startswith("API Error %d: x"
                                                      % status), envelope)
        self.assertEqual(len(self.p_calls()), 1)
        return envelope

    def test_404_final(self):
        self.assert_final_status(404, "not_found")

    def test_422_final(self):
        self.assert_final_status(422, "bad_response")

    def test_429_never_retried(self):
        self.assert_final_status(429, "rate_limit")

    def test_429_without_message_stays_rate_limit(self):
        result = error_result(429)
        del result["result"]
        envelope, code = self.run_claude({"lines": [clean_init(), result]},
                                         retry=True)
        self.assert_failed(envelope, code, "rate_limit", 1)
        self.assertEqual(envelope["http_status"], 429)
        self.assertEqual(envelope["detail"], "HTTP 429 (no message)")
        self.assertEqual(len(self.p_calls()), 1)

    def test_500_retried(self):
        envelope, code = self.run_claude({"per_call": [
            {"lines": [clean_init(), error_result(500)]},
            {"lines": with_init(success_result())}]}, retry=True)
        self.assertEqual(code, 0, envelope)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["attempts"], 2)

    def test_malformed_result(self):
        bad = success_result()
        del bad["is_error"]
        for result in (bad, dict(success_result(), result=5)):
            envelope, code = self.run_claude(
                {"lines": with_init(result)},
                env={"ATTEMPTS": "1"})
            self.assert_failed(envelope, code, "bad_response", 1)
            self.assertEqual(envelope["detail"], "malformed result event")

    def test_no_result_event(self):
        envelope, code = self.run_claude(
            {"lines": [clean_init()], "exit": 1, "stderr": "boom"},
            retry=True)
        self.assert_failed(envelope, code, "bad_response", 2)
        self.assertTrue(envelope["detail"].endswith("boom"), envelope)
        self.assertTrue(envelope["raw_path"].endswith("-raw.jsonl"))

    def test_nonzero_exit_with_success_result(self):
        envelope, code = self.run_claude(
            {"lines": with_init(success_result()), "exit": 1})
        self.assertEqual(code, 0, envelope)
        self.assertEqual(envelope["status"], "completed")
        self.assertIn("exit code 1", self.read("-log.txt"))

    def test_launch_error(self):
        self.install_fake()
        real = subprocess.Popen

        def popen(argv, *args, **kwargs):
            if "-p" in argv:
                raise OSError(8, "Exec format error")
            return real(argv, *args, **kwargs)

        with mock.patch.object(mod.subprocess, "Popen", popen):
            envelope, code = self.run_runner(self.argv)
        self.assert_failed(envelope, code, "launch", 1)
        self.assertEqual(self.p_calls(), [])

    # --- cutoffs -------------------------------------------------------------

    def test_cutoff_max_time(self):
        pidfile = os.path.join(self.dir.name, "fake.pid")
        started = time.monotonic()
        envelope, code = self.run_claude(
            {"sleep": 30, "pidfile": pidfile}, env={"MAX_TIME": "1"})
        self.assertLess(time.monotonic() - started, 10)
        self.assert_failed(envelope, code, "timeout_budget", 1)
        self.assertIn("MAX_TIME=1s", envelope["detail"])
        self.assert_pids_gone(pidfile)

    def test_cutoff_deadline(self):
        pidfile = os.path.join(self.dir.name, "fake.pid")
        started = time.monotonic()
        envelope, code = self.run_claude(
            {"sleep": 30, "pidfile": pidfile},
            env={"MAX_TIME": "60", "DEADLINE": "4"})
        self.assertLess(time.monotonic() - started, 12)
        self.assert_failed(envelope, code, "timeout_budget", 1)
        self.assertIn("DEADLINE=4s", envelope["detail"])
        self.assert_pids_gone(pidfile)

    def test_result_written_but_alive_at_cutoff(self):
        envelope, code = self.run_claude(
            {"lines": with_init(success_result()), "sleep": 30},
            env={"MAX_TIME": "3"})
        self.assert_failed(envelope, code, "timeout_budget", 1)
        self.assertFalse(os.path.exists(self.base + "-text.md"))
        # The child was stopped at the cutoff, so whatever the capture holds
        # was written before it: the result event was there and lost anyway.
        events = [json.loads(line) for line in
                  self.read("-raw.jsonl").splitlines()]
        self.assertIn("result", [e.get("type") for e in events])

    def test_deadline_after_failed_attempt_keeps_class(self):
        def backoff_past_deadline(attempt, logline, deadline_ts, latch):
            time.sleep(max(0, deadline_ts - time.monotonic()) + 0.05)
            return True

        self.install_fake({"lines": with_init(success_result(""))})
        with mock.patch.object(mod, "claude_backoff", backoff_past_deadline):
            envelope, code = self.run_runner(self.argv, {"DEADLINE": "5"})
        self.assert_failed(envelope, code, "empty", 1)
        self.assertIn("claude returned an empty result", envelope["detail"])
        self.assertIn("DEADLINE=5s exhausted after 1 attempt(s)",
                      envelope["detail"])
        self.assertEqual(len(self.p_calls()), 1)

    def test_deadline_too_short_for_backoff(self):
        envelope, code = self.run_claude(
            {"lines": with_init(success_result(""))}, env={"DEADLINE": "10"})
        self.assert_failed(envelope, code, "empty", 1)
        self.assertEqual(len(self.p_calls()), 1)
        self.assertIn("no room", self.read("-log.txt"))

    def test_no_spawn_after_cutoff(self):
        real = mod.claude_argv

        def slow_argv(*args):
            time.sleep(1.3)  # past DEADLINE=1 between the loop's check and
            return real(*args)  # the spawn

        self.install_fake()
        with mock.patch.object(mod, "claude_argv", slow_argv):
            envelope, code = self.run_runner(self.argv, {"DEADLINE": "1"})
        self.assert_failed(envelope, code, "timeout_budget", 0)
        self.assertIn("DEADLINE=1s exhausted", envelope["detail"])
        self.assertEqual(self.p_calls(), [])
        self.assertIn("cutoff passed before the spawn", self.read("-log.txt"))

    def test_attempts_env_wins(self):
        envelope, code = self.run_claude(
            {"lines": with_init(success_result(""))}, env={"ATTEMPTS": "1"},
            retry=True)
        self.assert_failed(envelope, code, "empty", 1)
        self.assertEqual(len(self.p_calls()), 1)

    def test_large_prompt_no_deadlock(self):
        self.write_prompt("x" * (2 * 1024 * 1024))
        self.install_fake({"lines": with_init(success_result()),
                           "write_before_read": 20000})
        # A deadlock ends at MAX_TIME (one attempt) as timeout_budget; the
        # outer timeout covers the preflight's 20 s, MAX_TIME and the grace.
        proc = self.run_subprocess(self.argv, timeout=60, env={
            "MAX_TIME": "15", "ATTEMPTS": "1"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "completed")
        (call,) = self.p_calls()
        self.assertEqual(call["stdin_len"], 2 * 1024 * 1024)

    # --- stale outputs and flags --------------------------------------------

    def test_stale_cross_transport(self):
        for suffix in mod.CLAUDE_STALE:
            with open(self.base + suffix, "w") as f:
                f.write("OLD")
        envelope, code = self.run_claude(
            {"lines": [clean_init()], "exit": 1}, env={"ATTEMPTS": "1"})
        self.assert_failed(envelope, code, "bad_response", 1)
        self.assertFalse(os.path.exists(self.base + "-text.md"))
        for suffix in mod.CLAUDE_STALE:
            if os.path.exists(self.base + suffix):
                self.assertNotIn("OLD", self.read(suffix), suffix)

        url = self.sse_server()
        with self.patch_provider("kimi", url):
            envelope, code = self.run_runner(
                ["--long", "--prompt-file", self.prompt, "kimi", self.base],
                {"MOONSHOT_API_KEY": "k"})
        self.assertEqual(code, 0, envelope)
        self.assertFalse(os.path.exists(self.base + "-raw.jsonl"))
        self.assertFalse(os.path.exists(self.base + "-stderr.txt"))

        for suffix in ("-raw.json", "-text.md"):
            with open(self.base + suffix, "w") as f:
                f.write("OLD")
        envelope, code = self.run_claude(
            {"lines": with_init(success_result("new review"))})
        self.assertEqual(code, 0, envelope)
        self.assertFalse(os.path.exists(self.base + "-raw.json"))
        self.assertEqual(self.read("-text.md"), "new review")

    def test_no_stream_accepted(self):
        envelope, code = self.run_claude(
            {"lines": with_init(success_result())},
            argv=["--no-stream"] + self.argv)
        self.assertEqual(code, 0, envelope)
        log = self.read("-log.txt")
        self.assertIn("--no-stream", log)
        self.assertIn("max_time=", log)
        self.assertNotIn("idle_timeout", log)

    def test_pid_file_removed_on_failure(self):
        self.assert_final_status(404, "not_found")
        self.assertFalse(os.path.exists(self.base + "-pid.txt"))

    def test_pid_file_written_during_run(self):
        self.install_fake({"lines": with_init(success_result()),
                           "sleep": 3})
        proc = self.spawn_runner(self.argv)
        pid_path = self.base + "-pid.txt"
        cutoff = time.monotonic() + 10
        pid = None
        while pid is None and time.monotonic() < cutoff:
            try:
                with open(pid_path) as f:
                    pid = int(f.read())
            except (OSError, ValueError):  # not there, or not yet written
                time.sleep(0.05)
        self.assertEqual(pid, proc.pid)
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, err)
        self.assertFalse(os.path.exists(pid_path))


def leaky_init(**changes):
    init = clean_init()
    init.update(changes)
    return init


class ClaudeIsolationTests(_ClaudeRunFixture, unittest.TestCase):
    def check(self, event):
        raw = event if isinstance(event, bytes) else json.dumps(event).encode()
        return mod.check_init(raw)

    def test_check_init_clean(self):
        self.assertEqual(self.check(clean_init()), (True, []))

    def test_check_init_each_leak(self):
        plugins = clean_init()["plugins"]
        plugins[2]["source"] = "foo@market"
        cases = [("tools", {"tools": ["Bash"]}),
                 ("mcp_servers", {"mcp_servers": [{"name": "x"}]}),
                 ("skills", {"skills": ["s"]}),
                 ("slash_commands", {"slash_commands": ["/x"]}),
                 ("plugins", {"plugins": plugins}),
                 ("apiKeySource", {"apiKeySource": "ANTHROPIC_API_KEY"}),
                 ("tools", {"tools": "Bash"}),
                 ("plugins", {"plugins": [5]}),
                 ("output_style", {"output_style": "Explanatory"}),
                 ("output_style", {"output_style": None}),
                 ("served_by_anthropic", {"served_by_anthropic": False})]
        for field, changes in cases:
            is_init, offenses = self.check(leaky_init(**changes))
            self.assertTrue(is_init, changes)
            self.assertEqual(len(offenses), 1, (changes, offenses))
            self.assertTrue(offenses[0].startswith(field), offenses)
        init = clean_init()
        del init["apiKeySource"]
        self.assertEqual(self.check(init), (True, ["apiKeySource=missing"]))
        # output_style is optional too; only a present non-default offends.
        init = clean_init()
        del init["output_style"]
        self.assertEqual(self.check(init), (True, []))
        # served_by_anthropic is optional; only an explicit false offends.
        for value in (True, None, "yes"):
            self.assertEqual(
                self.check(leaky_init(served_by_anthropic=value)), (True, []))
        _, offenses = self.check(leaky_init(tools=["T%d" % i
                                                   for i in range(500)]))
        self.assertLess(len(offenses[0]), 300)

    def test_check_init_deep_nesting_never_raises(self):
        # Whether loads accepts this nesting depends on the Python version;
        # either outcome is fine as long as nothing raises.
        deep = "[" * 120000 + "]" * 120000
        for field in ("tools", "apiKeySource"):
            init = json.dumps(leaky_init(**{field: "DEEP"}))
            raw = init.replace('"DEEP"', deep).encode()
            out = mod.check_init(raw)
            self.assertIsInstance(out, tuple)
            self.assertEqual(len(out), 2)
            self.assertIsInstance(out[0], bool)

    def test_check_init_unprintable_value(self):
        raw = json.dumps(leaky_init(tools=["Bash"])).encode()
        with mock.patch.object(mod.json, "dumps", side_effect=ValueError):
            is_init, offenses = mod.check_init(raw)
        self.assertTrue(is_init)
        self.assertEqual(offenses, ["tools=<unprintable>"])

    def test_check_init_not_init(self):
        self.assertEqual(self.check(success_result()), (False, []))
        for raw in (b"\xff\xfe garbage", b"[1]", b"", b"[" * 100000):
            self.assertEqual(self.check(raw), (False, []), raw[:10])

    def test_leaky_init_fast_exit(self):
        envelope, code = self.run_claude(
            {"lines": [leaky_init(tools=["Bash"]), success_result()]},
            retry=True)
        self.assert_failed(envelope, code, "isolation", 1)
        self.assertIn("tools", envelope["detail"])
        self.assertTrue(envelope["detail"].startswith(
            "child context not minimized: "), envelope)
        self.assertFalse(os.path.exists(self.base + "-text.md"))
        self.assertEqual(len(self.p_calls()), 1)

    def test_leaky_init_then_404(self):
        envelope, code = self.run_claude(
            {"lines": [leaky_init(skills=["s"]), error_result(404)]},
            retry=True)
        self.assert_failed(envelope, code, "isolation", 1)
        self.assertIn("skills", envelope["detail"])

    def test_leaky_init_stops_child_early(self):
        pidfile = os.path.join(self.dir.name, "fake.pid")
        started = time.monotonic()
        envelope, code = self.run_claude(
            {"lines": [leaky_init(mcp_servers=[{"name": "x"}])],
             "sleep": 30, "pidfile": pidfile})
        self.assertLess(time.monotonic() - started, 5)
        self.assert_failed(envelope, code, "isolation", 1)
        self.assertIn("mcp_servers", envelope["detail"])
        self.assert_pids_gone(pidfile)

    def test_no_init_success_is_isolation(self):
        envelope, code = self.run_claude({"lines": [success_result()]},
                                         retry=True)
        self.assert_failed(envelope, code, "isolation", 1)
        self.assertIn("no init event", envelope["detail"])
        self.assertFalse(os.path.exists(self.base + "-text.md"))

    def test_no_init_error_reports_404(self):
        envelope, code = self.run_claude(
            {"lines": [{"type": "assistant", "error": "model_not_found"},
                       error_result(404, "API Error 404: no such model")]},
            retry=True)
        self.assert_failed(envelope, code, "not_found", 1)
        self.assertEqual(envelope["http_status"], 404)

    def test_overlong_first_line(self):
        with mock.patch.object(mod, "CLAUDE_LINE_MAX", 1000):
            envelope, code = self.run_claude(
                {"lines": ["x" * 5000, clean_init(), success_result()]},
                retry=True)
        self.assert_failed(envelope, code, "isolation", 1)
        self.assertIn("no init event", envelope["detail"])
        self.assertFalse(os.path.exists(self.base + "-text.md"))


class ClaudeCancelTests(_ClaudeRunFixture, unittest.TestCase):
    """SIGTERM to a real runner process: exit 143, no envelope, nothing left
    running or lying around."""

    def wait_for(self, predicate, timeout, what):
        cutoff = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= cutoff:
                self.fail("timed out waiting for " + what)
            time.sleep(0.1)

    def terminate(self, proc, within):
        os.kill(proc.pid, signal.SIGTERM)
        started = time.monotonic()
        out, err = proc.communicate(timeout=within + 10)
        self.assertLess(time.monotonic() - started, within, err)
        self.assertEqual(proc.returncode, 143, err)
        self.assertEqual(out, b"")
        self.assertFalse(os.path.exists(self.base + "-envelope.json"))
        self.assertFalse(os.path.exists(self.base + "-pid.txt"))

    def test_sigterm_during_review(self):
        pidfile = os.path.join(self.dir.name, "fake.pid")
        self.install_fake({"lines": [clean_init()], "sleep": 60,
                           "pidfile": pidfile})
        proc = self.spawn_runner(self.argv)
        self.wait_for(lambda: os.path.exists(pidfile)
                      and os.path.getsize(pidfile) > 0, 10, "the pidfile")
        self.terminate(proc, 10)
        self.assert_pids_gone(pidfile)
        (call,) = self.p_calls()
        self.assertIn("second-opinion-claude-", call["cwd"])
        self.assertFalse(os.path.exists(call["cwd"]))

    def test_sigterm_during_backoff_no_second_spawn(self):
        self.install_fake({"per_call": [
            {"lines": with_init(success_result(""))},
            {"lines": with_init(success_result())}]})
        proc = self.spawn_runner(self.argv)
        log_path = self.base + "-log.txt"

        def in_backoff():
            self.assertLessEqual(len(self.p_calls()), 1,
                                 "second -p call before the backoff")
            try:
                with open(log_path) as f:
                    return "backoff" in f.read()
            except OSError:
                return False

        self.wait_for(in_backoff, 10, "the backoff")
        self.terminate(proc, 5)
        self.assertEqual(len(self.p_calls()), 1)

    def test_sigterm_during_preflight(self):
        for suffix in mod.CLAUDE_STALE:
            with open(self.base + suffix, "w") as f:
                f.write("OLD")
        marker = os.path.join(self.dir.name, "auth.marker")
        self.install_fake({"auth_sleep": 30, "auth_marker": marker})
        proc = self.spawn_runner(self.argv)
        self.wait_for(lambda: os.path.exists(marker), 10, "the auth marker")
        self.terminate(proc, 5)
        self.assertEqual(self.p_calls(), [])
        (call,) = self.wait_for_auth_calls()
        with self.assertRaises(OSError):
            os.kill(call["pid"], 0)
        self.assertIn("second-opinion-claude-", call["cwd"])
        self.assertFalse(os.path.exists(call["cwd"]))
        for suffix in mod.CLAUDE_STALE:
            self.assertFalse(os.path.exists(self.base + suffix), suffix)

    def test_stop_child_escalates_to_sigkill(self):
        pidfile = os.path.join(self.dir.name, "fake.pid")
        bindir = self.install_fake({"ignore_term": True, "pidfile": pidfile,
                                    "lines": [clean_init()], "sleep": 60})
        child = subprocess.Popen([os.path.join(bindir, "claude"), "-p"],
                                 stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: child.poll() is None and child.kill())

        def pid_written():  # SIG_IGN is in place once the pid is there
            try:
                with open(pidfile) as f:
                    return int(f.read()) == child.pid
            except (OSError, ValueError):
                return False

        self.wait_for(pid_written, 10, "the fake's pid")
        live = mod._Live()
        live.proc = child
        grace = 1
        started = time.monotonic()
        with mock.patch.object(mod, "CLAUDE_STOP_GRACE", grace):
            mod.stop_child(live)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, grace)
        self.assertLess(elapsed, grace + 3)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        self.assertIsNone(live.proc)


class ClaudeCaptureUnitTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "capture.jsonl")

    def write(self, data):
        with open(self.path, "wb") as f:
            f.write(data)

    def test_read_first_line(self):
        with mock.patch.object(mod, "CLAUDE_LINE_MAX", 10):
            self.assertEqual(mod.read_first_line(self.path), ("pending", None))
            self.write(b"")
            self.assertEqual(mod.read_first_line(self.path), ("pending", None))
            self.write(b"0123456789")
            self.assertEqual(mod.read_first_line(self.path), ("pending", None))
            self.write(b"0123456789\nmore")
            self.assertEqual(mod.read_first_line(self.path),
                             ("line", b"0123456789"))
            self.write(b"{}\n")
            self.assertEqual(mod.read_first_line(self.path), ("line", b"{}"))
            self.write(b"01234567890")
            self.assertEqual(mod.read_first_line(self.path),
                             ("overlong", None))
            self.write(b"01234567890\n")
            self.assertEqual(mod.read_first_line(self.path),
                             ("overlong", None))

    def lines(self, *items):
        self.write(b"".join((i if isinstance(i, bytes)
                             else json.dumps(i).encode()) + b"\n"
                            for i in items))

    def test_parse_skips_malformed_and_last_result_wins(self):
        first = success_result("first")
        last = success_result("last")
        self.lines(clean_init(), b"not json", b"[1, 2]", b"7",
                   {"type": "mystery"}, first, b"{broken", last,
                   {"type": "assistant"})
        raw, result = mod.parse_claude_capture(self.path)
        self.assertEqual(json.loads(raw)["subtype"], "init")
        self.assertEqual(result, last)

    def test_parse_no_result_and_missing_file(self):
        self.assertEqual(mod.parse_claude_capture(self.path), (None, None))
        self.lines(clean_init())
        raw, result = mod.parse_claude_capture(self.path)
        self.assertIsNotNone(raw)
        self.assertIsNone(result)

    def test_parse_skips_overlong_lines(self):
        with mock.patch.object(mod, "CLAUDE_LINE_MAX", 64):
            big = {"type": "result", "is_error": False,
                   "result": "y" * 100}
            small = {"type": "result", "is_error": False, "result": "ok"}
            self.lines(big, small, big)
            raw, result = mod.parse_claude_capture(self.path)
        self.assertIsNone(raw)  # the first line is over the limit
        self.assertEqual(result, small)

    def test_parse_overlong_tail_is_not_a_line(self):
        with mock.patch.object(mod, "CLAUDE_LINE_MAX", 64):
            tail = json.dumps({"type": "result", "is_error": False,
                               "result": "tail"}).encode()
            self.write(b"x" * 80 + tail + b"\n")
            self.assertEqual(mod.parse_claude_capture(self.path),
                             (None, None))

    def test_map_success_branches(self):
        r = success_result()
        self.assertEqual(mod.map_claude_result(r), ("completed", "the review", r))
        r = dict(success_result("cut"), stop_reason="max_tokens")
        self.assertEqual(mod.map_claude_result(r), ("partial", "cut", r))
        out = mod.map_claude_result(
            dict(success_result(""), stop_reason="max_tokens"))
        self.assertEqual(out[:3], ("failed", "output_cap", None))
        out = mod.map_claude_result(success_result(""))
        self.assertEqual(out[:3], ("failed", "empty", None))
        self.assertEqual(mod.map_claude_result(None), ("no_result",))

    def test_map_error_branches(self):
        cases = [(404, "not_found", 404), (401, "auth", 401),
                 (400, "bad_request", 400), (422, "bad_response", 422),
                 (429, "rate_limit", 429), (500, "server_error", 500),
                 ("529", "server_error", 529), (None, "bad_response", None),
                 ("abc", "bad_response", None), ]
        for status, cls, http in cases:
            r = error_result(status, "E" * 400)
            if status is None:
                del r["api_error_status"]
            self.assertEqual(mod.map_claude_result(r),
                             ("failed", cls, http, "E" * 300), status)
        for missing in (None, "drop"):
            r = error_result(429)
            if missing == "drop":
                del r["result"]
            else:
                r["result"] = None
            self.assertEqual(mod.map_claude_result(r),
                             ("failed", "rate_limit", 429,
                              "HTTP 429 (no message)"))
        r = error_result(1, "x")
        r["api_error_status"] = float("inf")
        self.assertEqual(mod.map_claude_result(r)[:3],
                         ("failed", "bad_response", None))

    def test_map_malformed(self):
        malformed = ("failed", "bad_response", None, "malformed result event")
        r = success_result()
        del r["is_error"]
        self.assertEqual(mod.map_claude_result(r), malformed)
        self.assertEqual(mod.map_claude_result(dict(success_result(),
                                                    is_error=0)), malformed)
        self.assertEqual(mod.map_claude_result(dict(success_result(),
                                                    is_error="false")),
                         malformed)
        self.assertEqual(mod.map_claude_result(dict(success_result(),
                                                    result=5)), malformed)
        self.assertEqual(mod.map_claude_result(dict(error_result(500),
                                                    result=None)), malformed)

    def test_claude_retryable(self):
        for cls in ("rate_limit", "launch", "timeout_budget", "output_cap",
                    "isolation"):
            self.assertFalse(mod.claude_retryable(cls, None), cls)
        self.assertFalse(mod.claude_retryable("bad_response", 422))
        self.assertFalse(mod.claude_retryable("not_found", 404))
        self.assertTrue(mod.claude_retryable("server_error", 500))
        self.assertTrue(mod.claude_retryable("bad_response", None))
        self.assertTrue(mod.claude_retryable("empty", None))

    def test_claude_backoff(self):
        logged = []
        latch = mod._Latch()
        now = time.monotonic()
        with mock.patch.object(mod.time, "sleep") as sleep:
            self.assertFalse(mod.claude_backoff(1, logged.append, now + 5,
                                                latch))
            sleep.assert_not_called()
        self.assertIn("no room", logged[-1])
        latch.set()
        with mock.patch.object(mod.time, "sleep") as sleep:
            self.assertTrue(mod.claude_backoff(2, logged.append, None, latch))
            sleep.assert_not_called()
        latch = mod._Latch()
        steps = []

        def fake_sleep(s):
            steps.append(s)
            if len(steps) == 3:
                latch.set()

        with mock.patch.object(mod.time, "sleep", fake_sleep):
            self.assertTrue(mod.claude_backoff(1, logged.append, None, latch))
        self.assertEqual(len(steps), 3)
        self.assertTrue(all(s <= mod.CLAUDE_POLL for s in steps))


FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


class ClaudeRealCaptureTests(unittest.TestCase):
    """Captures from the real CLI (Claude Code 2.1.337, 2026-12-04), trimmed
    of session ids, paths and account data, fed through the same parse,
    isolation check and mapping the attempt loop uses."""

    def capture(self, name):
        first, result = mod.parse_claude_capture(os.path.join(FIXTURES, name))
        self.assertIsNotNone(first)
        self.assertIsNotNone(result)
        return first, result

    def test_real_capture_success(self):
        first, result = self.capture("claude-success.jsonl")
        self.assertEqual(mod.check_init(first), (True, []))
        self.assertEqual(mod._effective_model(first), "claude-opus-5-5")
        self.assertEqual(json.loads(first)["apiKeySource"], "none")
        kind, text, mapped = mod.map_claude_result(result)
        self.assertEqual(kind, "completed")
        self.assertTrue(text)
        self.assertIs(mapped, result)
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertIsInstance(result["usage"], dict)
        self.assertIsInstance(result["total_cost_usd"], float)

    def test_real_capture_404(self):
        first, result = self.capture("claude-404.jsonl")
        self.assertEqual(mod.check_init(first), (True, []))
        self.assertEqual(mod._effective_model(first), "claude-nonexistent-9")
        # subtype "success" on an error result: is_error is the signal, and
        # the status arrives as an integer.
        self.assertEqual(result["subtype"], "success")
        self.assertEqual(result["api_error_status"], 404)
        out = mod.map_claude_result(result)
        self.assertEqual(out[:3], ("failed", "not_found", 404))
        self.assertIn("claude-nonexistent-9", out[3])
        self.assertFalse(mod.claude_retryable(out[1], out[2]))


if __name__ == "__main__":
    unittest.main()
