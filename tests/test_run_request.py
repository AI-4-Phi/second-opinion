"""Unit tests for skills/second-opinion/scripts/run-request.py.

Stdlib only (unittest), matching the runner's own no-dependencies promise:

    python3 -m unittest discover -s tests -v

Coverage: the gate (size/effort blocking, --long override, remedy scoping),
error classification (deterministic vs transient, the OpenAI-scoped flaky-401
retry), and the envelope contract (shape and exit codes for completed /
partial / failed / usage_error), the latter end-to-end against a local HTTP
server — no network, no API keys touched.
"""
import contextlib
import http.server
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SCRIPT = os.path.join(os.path.dirname(__file__), os.pardir,
                      "skills", "second-opinion", "scripts", "run-request.py")

spec = importlib.util.spec_from_file_location("run_request", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# Env vars that could influence a run; cleared before every main() invocation
# so the host machine's real keys and settings can never leak into a test.
# Derived from PROVIDERS/DEFAULT_MODELS so new backends are scrubbed
# automatically; the ANTHROPIC_* vars could steer a claude child off the
# subscription. The SECOND_OPINION_*_MODEL overrides are honored by the runner's BUILD mode
# (model resolution); legacy mode never reads them. Scrubbed so the host
# machine's real overrides can never leak into either mode's tests.
RUNNER_ENV = (["MAX_TIME", "DEADLINE", "ATTEMPTS"]
              + [key_env for _, key_env, _ in mod.PROVIDERS.values()]
              + ["SECOND_OPINION_%s_MODEL" % p.upper() for p in mod.DEFAULT_MODELS]
              + ["ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
                 "ANTHROPIC_AUTH_TOKEN"])


def run_main_io(argv, env=None, stdout=None, entry=None):
    """Invoke the runner with controlled argv/env/stdout.

    Returns (stdout_text, stderr_text, exit_code). `stdout` substitutes a custom
    sink (used to simulate a dead reader); `entry` substitutes the callable, so a
    test can drive mod.cli() instead of mod.main().
    """
    saved_argv = sys.argv
    saved_env = {k: os.environ.pop(k) for k in RUNNER_ENV if k in os.environ}
    os.environ.update(env or {})
    sys.argv = ["run-request.py"] + argv
    out = stdout if stdout is not None else io.StringIO()
    err = io.StringIO()
    code = None
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                (entry or mod.main)()
            except SystemExit as e:
                code = e.code
    finally:
        sys.argv = saved_argv
        for k in RUNNER_ENV:
            os.environ.pop(k, None)
        os.environ.update(saved_env)
    written = out.getvalue() if hasattr(out, "getvalue") else ""
    return written, err.getvalue(), code


def run_main(argv, env=None):
    """Invoke mod.main() with controlled argv/env; return (envelope, exit_code)."""
    written, _err, code = run_main_io(argv, env)
    return json.loads(written), code


class _Handler(http.server.BaseHTTPRequestHandler):
    respond = None      # set per test: callable(handler)
    requests = None     # list collecting (path, parsed_body) per test
    raw_bodies = None   # the same requests' bodies, as sent

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        type(self).requests.append((self.path, parsed))
        type(self).raw_bodies.append(body)
        try:
            type(self).respond(self)
        except OSError:
            pass  # client gave up (timeout tests) — not a test failure

    def send_json(self, status, obj):
        raw = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def send_sse(self, events, delay=0.0):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for ev in events:
            payload = ev if isinstance(ev, str) else json.dumps(ev)
            self.wfile.write(("data: " + payload + "\n\n").encode())
            self.wfile.flush()
            if delay:
                time.sleep(delay)

    def log_message(self, *args):
        pass


def openai_completion(text, usage=None, finish=None):
    choice = {"message": {"content": text}}
    if finish is not None:
        choice["finish_reason"] = finish
    return {"choices": [choice], "usage": usage or {}}


class GateTests(unittest.TestCase):
    def reasons(self, obj, size=100):
        return mod.gate_reasons(obj, size)

    def kinds(self, obj, size=100):
        return {kind for kind, _ in self.reasons(obj, size)}

    def test_small_low_effort_passes(self):
        self.assertEqual(self.reasons({"model": "gpt-5.6-sol",
                                       "reasoning_effort": "low"}), [])

    def test_size_boundary(self):
        self.assertEqual(self.kinds({"model": "x"}, mod.GATE_BYTES - 1), set())
        self.assertEqual(self.kinds({"model": "x"}, mod.GATE_BYTES), {"size"})

    def test_high_efforts_block(self):
        for effort in ("high", "xhigh", "max", "HIGH"):
            self.assertEqual(self.kinds({"model": "x", "reasoning_effort": effort}),
                             {"effort"}, effort)

    def test_gemini_high_thinking_levels_block(self):
        for level in ("high", "xhigh"):
            obj = {"generationConfig": {"thinkingConfig": {"thinkingLevel": level}}}
            self.assertEqual(self.kinds(obj), {"effort"}, level)

    def test_gemini_unset_thinking_blocks_on_high_default_model(self):
        # the model travels in the URL, so the caller passes it
        for model in ("gemini-4-hydrogen", "gemini-4-neon"):
            reasons = mod.gate_reasons({"contents": []}, 100, model)
            self.assertEqual({k for k, _ in reasons}, {"effort"}, model)
            self.assertIn("thinkingLevel", reasons[0][1])

    def test_gemini_low_thinking_passes_on_high_default_model(self):
        obj = {"generationConfig": {"thinkingConfig": {"thinkingLevel": "low"}}}
        self.assertEqual(mod.gate_reasons(obj, 100, "gemini-4-hydrogen"), [])

    def test_gemini_unset_thinking_passes_on_other_models(self):
        self.assertEqual(mod.gate_reasons({"contents": []}, 100,
                                          "gemini-3.8-flash"), [])

    def test_low_and_medium_pass(self):
        for effort in ("low", "medium"):
            self.assertEqual(self.kinds({"model": "x", "reasoning_effort": effort}),
                             set(), effort)

    def test_kimi_unset_effort_blocks(self):
        # All three K3 ids report default_effort "max" in /v1/models.
        for model in ("kimi-k3", "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"):
            self.assertEqual(self.kinds({"model": model}), {"effort"}, model)

    def test_kimi_low_effort_passes(self):
        for model in ("kimi-k3", "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"):
            self.assertEqual(
                self.kinds({"model": model, "reasoning_effort": "low"}),
                set(), model)

    def test_deepseek_unset_effort_blocks(self):
        # An omitted field means "high" on both models (their /models
        # default_level), so it must block exactly as the explicit level does.
        for model in ("deepseek-v4-pro", "deepseek-flash"):
            self.assertEqual(self.kinds({"model": model}), {"effort"}, model)

    def test_deepseek_low_effort_passes(self):
        for model in ("deepseek-v4-pro", "deepseek-flash"):
            self.assertEqual(
                self.kinds({"model": model, "reasoning_effort": "low"}),
                set(), model)

    def test_grok_unset_effort_blocks(self):
        # grok-4.7's /models entry reports default_reasoning_effort "high".
        self.assertEqual(self.kinds({"model": "grok-4.7"}), {"effort"})
        self.assertEqual(
            self.kinds({"model": "grok-4.7", "reasoning_effort": "low"}), set())

    def test_other_model_unset_effort_passes(self):
        self.assertEqual(self.kinds({"model": "gpt-6-luna"}), set())

    def test_grok_43_unset_effort_passes(self):
        # The xAI default; its /models entry reports default_reasoning_effort
        # "low", so an unset field is not a long-path request.
        self.assertEqual(self.kinds({"model": "grok-4.3"}), set())

    def test_size_and_effort_both_reported(self):
        self.assertEqual(self.kinds({"model": "x", "reasoning_effort": "max"},
                                    mod.GATE_BYTES), {"size", "effort"})


class ClassifyTests(unittest.TestCase):
    def cls(self, status, parsed=None, raw=b"body"):
        return mod.classify(status, parsed, raw)[0]

    def test_status_mapping(self):
        self.assertEqual(self.cls(400, {}), "bad_request")
        self.assertEqual(self.cls(401, {}), "auth")
        self.assertEqual(self.cls(403, {}), "auth")
        self.assertEqual(self.cls(404, {}), "not_found")
        self.assertEqual(self.cls(429, {}), "rate_limit")
        self.assertEqual(self.cls(500, {}), "server_error")
        self.assertEqual(self.cls(503, {}), "server_error")
        self.assertEqual(self.cls(418, {}), "client_error")

    def test_non_json_body_is_bad_response(self):
        self.assertEqual(self.cls(200, None, b"<html>"), "bad_response")

    def test_detail_prefers_error_message(self):
        _, detail = mod.classify(400, {"error": {"message": "bad model"}}, b"x")
        self.assertEqual(detail, "bad model")


class RetryableTests(unittest.TestCase):
    def test_transient_classes_retry(self):
        for c in ("rate_limit", "server_error", "network", "timeout",
                  "empty", "bad_response"):
            self.assertTrue(mod.retryable(c, "", "kimi"), c)

    def test_deterministic_classes_do_not(self):
        for c in ("bad_request", "not_found", "client_error", "timeout_budget"):
            self.assertFalse(mod.retryable(c, "", "openai"), c)

    def test_flaky_401_retried_only_for_openai(self):
        detail = "You have Insufficient Permissions for this operation"
        self.assertTrue(mod.retryable("auth", detail, "openai"))
        for provider in mod.PROVIDERS:  # every non-openai backend, present and future
            if provider != "openai":
                self.assertFalse(mod.retryable("auth", detail, provider), provider)

    def test_genuine_openai_auth_error_not_retried(self):
        self.assertFalse(mod.retryable("auth", "Incorrect API key provided", "openai"))


class ExtractionTests(unittest.TestCase):
    def test_openai_shape(self):
        self.assertEqual(mod.extract_text("openai", openai_completion("hi")), "hi")

    def test_gemini_joins_parts_and_drops_thoughts(self):
        parsed = {"candidates": [{"content": {"parts": [
            {"text": "secret", "thought": True}, {"text": "a"}, {"text": "b"}]}}]}
        self.assertEqual(mod.extract_text("gemini", parsed), "ab")

    def test_malformed_returns_empty(self):
        self.assertEqual(mod.extract_text("openai", {"choices": []}), "")
        self.assertEqual(mod.extract_text("gemini", {}), "")

    def test_sse_delta_openai_ignores_reasoning(self):
        text, usage = mod.sse_delta("openai", {"choices": [{"delta": {
            "reasoning_content": "thinking...", "content": "out"}}],
            "usage": {"total_tokens": 3}})
        self.assertEqual((text, usage), ("out", {"total_tokens": 3}))

    def test_sse_delta_gemini_drops_thought_parts(self):
        text, _ = mod.sse_delta("gemini", {"candidates": [{"content": {"parts": [
            {"text": "x", "thought": True}, {"text": "y"}]}}]})
        self.assertEqual(text, "y")


class FinishReasonTests(unittest.TestCase):
    """Where each backend reports why generation stopped.

    Both shapes below are copied from live SSE events captured 2026-08-20:
    z.AI `glm-5.3` and `gemini-3.1-pro-preview`, each capped low on purpose.
    """

    def test_openai_compatible_is_choice_level(self):
        self.assertEqual(mod.finish_reason("zai", {"choices": [
            {"index": 0, "finish_reason": "length", "delta": {"content": ""}}],
            "usage": {"total_tokens": 45}}), "length")

    def test_gemini_is_candidate_level_and_lowercased(self):
        self.assertEqual(mod.finish_reason("gemini", {"candidates": [
            {"index": 0, "finishReason": "MAX_TOKENS",
             "content": {"parts": [{"text": ""}]}}]}), "max_tokens")

    def test_absent_is_empty_not_a_clean_stop(self):
        self.assertEqual(mod.finish_reason("kimi", {"choices": [
            {"delta": {"content": "text"}}]}), "")
        self.assertEqual(mod.finish_reason("gemini", {"candidates": [
            {"content": {"parts": [{"text": "t"}]}}]}), "")

    def test_usage_only_event_carries_no_choices(self):
        self.assertEqual(mod.finish_reason(
            "openai", {"choices": [], "usage": {"total_tokens": 1}}), "")

    def test_malformed_never_raises(self):
        for obj in ({}, {"choices": "nope"}, {"choices": ["x"]}, [], None, 7):
            self.assertEqual(mod.finish_reason("openai", obj), "", repr(obj))
            self.assertEqual(mod.finish_reason("gemini", obj), "", repr(obj))


class StripThinkTests(unittest.TestCase):
    def test_no_tags_passes_through(self):
        self.assertEqual(mod.strip_think("plain review"), "plain review")

    def test_single_block_removed(self):
        self.assertEqual(mod.strip_think("<think>reasoning</think>\nanswer"),
                         "answer")

    def test_multiple_blocks_removed(self):
        self.assertEqual(
            mod.strip_think("<think>a</think>one<think>b</think>two"), "onetwo")

    def test_unterminated_block_drops_the_rest(self):
        self.assertEqual(mod.strip_think("intro<think>cut mid-thou"), "intro")

    def test_all_reasoning_becomes_empty(self):
        self.assertEqual(mod.strip_think("<think>only thoughts"), "")


class BackoffTests(unittest.TestCase):
    def go(self, attempt=1, retry_after=None, deadline_ts=None):
        sleeps = []
        with mock.patch.object(mod.time, "sleep", sleeps.append):
            ok = mod.backoff(attempt, retry_after, lambda s: None, deadline_ts)
        return ok, sleeps

    def test_default_backoff_scales_with_attempt(self):
        ok, sleeps = self.go(attempt=2)
        self.assertTrue(ok)
        self.assertEqual(sleeps, [30])

    def test_retry_after_honored_and_capped(self):
        self.assertEqual(self.go(retry_after="5")[1], [5.0])
        self.assertEqual(self.go(retry_after="9999")[1], [mod.RETRY_AFTER_CAP])

    def test_hostile_retry_after_never_reaches_sleep(self):
        for bad in ("-5", "nan", "inf", "soon", None):
            ok, sleeps = self.go(attempt=1, retry_after=bad)
            self.assertTrue(ok)
            self.assertEqual(len(sleeps), 1)
            self.assertGreaterEqual(sleeps[0], 0)

    def test_deadline_with_no_room_stops(self):
        ok, sleeps = self.go(attempt=4, deadline_ts=time.monotonic() + 1)
        self.assertFalse(ok)
        self.assertEqual(sleeps, [])


class _RunnerFixture:
    """A temp output base plus a local HTTP server standing in for a provider."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.base = os.path.join(self.dir.name, "out")

    def write_request(self, obj, pad_to=0):
        path = os.path.join(self.dir.name, "request.json")
        raw = json.dumps(obj)
        if pad_to and len(raw) < pad_to:
            obj = dict(obj, padding="x" * (pad_to - len(raw)))
            raw = json.dumps(obj)
        with open(path, "w") as f:
            f.write(raw)
        return path

    def start_server(self, respond):
        _Handler.respond = staticmethod(respond)
        _Handler.requests = []
        _Handler.raw_bodies = []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def stop():
            server.shutdown()
            server.server_close()  # joins handler threads (block_on_close), so
            # no handler can still be mutating _Handler.* when the next test
            # rebinds those class attributes
        self.addCleanup(stop)
        return "http://127.0.0.1:%d" % server.server_address[1]

    def patch_provider(self, provider, url):
        _, key_env, auth = mod.PROVIDERS[provider]
        return mock.patch.dict(mod.PROVIDERS, {provider: (url, key_env, auth)})


class EnvelopeTests(_RunnerFixture, unittest.TestCase):
    """Exit codes and envelope shapes, end-to-end against a local server."""

    # --- usage errors (exit 2) ---

    def assert_usage_error(self, argv, env=None, detail_contains=""):
        envelope, code = run_main(argv, env)
        self.assertEqual(code, 2)
        self.assertEqual(envelope["status"], "usage_error")
        self.assertIn(detail_contains, envelope["detail"])
        return envelope

    def test_missing_args(self):
        self.assert_usage_error(["kimi"], detail_contains="usage:")

    def test_unknown_provider(self):
        req = self.write_request({"model": "x"})
        self.assert_usage_error(["frontier", req, self.base],
                                detail_contains="unknown provider")

    def test_missing_request_file(self):
        self.assert_usage_error(["kimi", os.path.join(self.dir.name, "nope.json"),
                                 self.base], detail_contains="missing or empty")

    def test_empty_request_file(self):
        path = os.path.join(self.dir.name, "empty.json")
        open(path, "w").close()
        self.assert_usage_error(["kimi", path, self.base],
                                detail_contains="missing or empty")

    def test_request_must_be_json_object(self):
        path = os.path.join(self.dir.name, "request.json")
        with open(path, "w") as f:
            f.write('["not", "an", "object"]')
        self.assert_usage_error(["kimi", path, self.base],
                                detail_contains="JSON object")

    def test_bad_env_numbers(self):
        req = self.write_request({"model": "x", "reasoning_effort": "low"})
        self.assert_usage_error(["kimi", req, self.base], {"MAX_TIME": "soon"},
                                "MAX_TIME")
        self.assert_usage_error(["kimi", req, self.base], {"MAX_TIME": "-1"},
                                "MAX_TIME")
        self.assert_usage_error(["kimi", req, self.base], {"DEADLINE": "nan"},
                                "DEADLINE")
        self.assert_usage_error(["kimi", req, self.base], {"ATTEMPTS": "0"},
                                "ATTEMPTS")

    def test_missing_key_named_in_error(self):
        req = self.write_request({"model": "kimi-k3", "reasoning_effort": "low"})
        self.assert_usage_error(["kimi", req, self.base],
                                detail_contains="MOONSHOT_API_KEY not set")

    def test_gemini_requires_model_arg(self):
        req = self.write_request({"contents": []})
        self.assert_usage_error(["gemini", req, self.base],
                                {"GEMINI_API_KEY": "k"},
                                detail_contains="model name as 4th arg")

    # --- the gate (also exit 2, and --long overrides it) ---

    def test_gate_refuses_oversized_request(self):
        req = self.write_request({"model": "gpt-5.6-sol"}, pad_to=mod.GATE_BYTES)
        env = {"OPENAI_API_KEY": "k"}
        envelope = self.assert_usage_error(["openai", req, self.base], env,
                                           "long-path request refused")
        # remedy scoping: a size-only block must not suggest lowering effort
        self.assertIn("trim the prompt", envelope["detail"])
        self.assertNotIn("reasoning_effort", envelope["detail"])

    def test_gate_refuses_high_effort(self):
        # provider/key match the request body, so this refusal can only be the
        # gate — not a later provider or key check reached in a different order
        req = self.write_request({"model": "gpt-5.6-sol", "reasoning_effort": "high"})
        envelope = self.assert_usage_error(
            ["openai", req, self.base], {"OPENAI_API_KEY": "k"},
            detail_contains="long-path request refused")
        self.assertIn('set reasoning_effort to "low"', envelope["detail"])

    def test_gate_refuses_kimi_unset_effort(self):
        req = self.write_request({"model": "kimi-k3"})
        envelope = self.assert_usage_error(
            ["kimi", req, self.base], {"MOONSHOT_API_KEY": "k"},
            detail_contains="long-path request refused")
        self.assertIn('set reasoning_effort to "low"', envelope["detail"])

    def test_long_flag_overrides_gate(self):
        req = self.write_request({"model": "kimi-k3"})  # unset effort would block
        # passes the gate, then fails on the (absent) key — indirect but
        # sufficient proof that --long disabled the gate
        envelope = self.assert_usage_error(["--long", "kimi", req, self.base],
                                           detail_contains="MOONSHOT_API_KEY not set")
        self.assertNotIn("long-path request refused", envelope["detail"])

    # --- completed / partial / failed against a live local server ---

    def test_completed_non_streaming(self):
        url = self.start_server(
            lambda h: h.send_json(200, openai_completion("the review",
                                                         {"total_tokens": 9})))
        req = self.write_request({"model": "gpt-5.6-terra", "reasoning_effort": "low"})
        with self.patch_provider("openai", url):
            envelope, code = run_main(["--no-stream", "openai", req, self.base],
                                      {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        for key in ("provider", "model", "http_status", "attempts", "usage",
                    "text_path", "chars", "log_path", "raw_path"):
            self.assertIn(key, envelope)
        self.assertEqual(envelope["model"], "gpt-5.6-terra")
        self.assertEqual(envelope["usage"], {"total_tokens": 9})
        self.assertEqual(envelope["chars"], len("the review"))
        with open(envelope["text_path"]) as f:
            self.assertEqual(f.read(), "the review\n")
        # The pid file (the orphan-kill mechanism) must have been written with
        # this process's PID. Its removal happens via atexit/SIGTERM handlers,
        # which cannot fire here: the test catches SystemExit in-process, so
        # the interpreter never actually exits.
        with open(self.base + "-pid.txt") as f:
            self.assertEqual(int(f.read()), os.getpid())

    def test_completed_streaming_injects_stream_fields(self):
        url = self.start_server(lambda h: h.send_sse([
            {"choices": [{"delta": {"content": "Hello "}}]},
            {"choices": [{"delta": {"content": "world"}}],
             "usage": {"total_tokens": 7}},
            "[DONE]"]))
        req = self.write_request({"model": "kimi-k3", "reasoning_effort": "low"})
        with self.patch_provider("kimi", url):
            envelope, code = run_main(["kimi", req, self.base],
                                      {"MOONSHOT_API_KEY": "k"})
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["chars"], len("Hello world"))
        self.assertEqual(envelope["usage"], {"total_tokens": 7})
        sent = _Handler.requests[0][1]
        self.assertIs(sent["stream"], True)
        self.assertEqual(sent["stream_options"], {"include_usage": True})

    def test_minimax_think_block_stripped_across_chunks(self):
        # MiniMax-M3 interleaves chain of thought as <think>...</think> inside
        # delta.content, with tags split across SSE events
        url = self.start_server(lambda h: h.send_sse([
            {"choices": [{"delta": {"content": "<th"}}]},
            {"choices": [{"delta": {"content": "ink>step 1... step 2...</think>"}}]},
            {"choices": [{"delta": {"content": "\nthe actual review"}}],
             "usage": {"total_tokens": 12}},
            "[DONE]"]))
        req = self.write_request({"model": "MiniMax-M3"})
        with self.patch_provider("minimax", url):
            envelope, code = run_main(["minimax", req, self.base],
                                      {"MINIMAX_API_KEY": "k"})
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["chars"], len("the actual review"))
        with open(envelope["text_path"]) as f:
            self.assertEqual(f.read(), "the actual review")

    def test_gemini_streaming_rewrites_url(self):
        # gemini's wire shape: no [DONE]; the last event carries finishReason
        url = self.start_server(lambda h: h.send_sse([
            {"candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"text": "ignored", "thought": True}, {"text": "review"}]}}],
             "usageMetadata": {"totalTokenCount": 4}}]))
        req = self.write_request({"contents": []})
        tmpl = url + "/v1beta/models/{model}:generateContent"
        with self.patch_provider("gemini", tmpl):
            envelope, code = run_main(
                ["gemini", req, self.base, "gemini-2.5-pro"],
                {"GEMINI_API_KEY": "k"})
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["model"], "gemini-2.5-pro")
        self.assertEqual(envelope["chars"], len("review"))
        self.assertEqual(envelope["finish_reason"], "stop")
        path = _Handler.requests[0][0]
        self.assertIn(":streamGenerateContent", path)
        self.assertIn("alt=sse", path)

    def test_partial_when_stream_is_cut(self):
        def respond(h):
            h.send_sse([{"choices": [{"delta": {"content": "three findings..."}}]}])
            time.sleep(3)   # well past the 1 s deadline, so a loaded machine
            h.send_sse([])  # cannot deliver this before the runner gives up
        url = self.start_server(respond)
        req = self.write_request({"model": "kimi-k3", "reasoning_effort": "low"})
        with self.patch_provider("kimi", url):
            envelope, code = run_main(["kimi", req, self.base],
                                      {"MOONSHOT_API_KEY": "k", "DEADLINE": "1",
                                       "ATTEMPTS": "1"})
        self.assertEqual(code, 3)
        self.assertEqual(envelope["status"], "partial")
        self.assertIn("detail", envelope)
        with open(envelope["text_path"]) as f:
            self.assertEqual(f.read(), "three findings...")

    def test_failed_deterministic_no_retry(self):
        url = self.start_server(
            lambda h: h.send_json(400, {"error": {"message": "bad model name"}}))
        req = self.write_request({"model": "nope", "reasoning_effort": "low"})
        with self.patch_provider("openai", url):
            envelope, code = run_main(["openai", req, self.base],
                                      {"OPENAI_API_KEY": "k", "ATTEMPTS": "4"})
        self.assertEqual(code, 1)
        self.assertEqual(envelope["status"], "failed")
        self.assertEqual(envelope["error_class"], "bad_request")
        self.assertEqual(envelope["attempts"], 1)  # deterministic → no retries
        self.assertIn("bad model name", envelope["detail"])
        self.assertEqual(len(_Handler.requests), 1)

    def test_transient_error_retried_to_success(self):
        state = {"calls": 0}

        def respond(h):
            state["calls"] += 1
            if state["calls"] == 1:
                h.send_json(500, {"error": {"message": "upstream blew up"}})
            else:
                h.send_json(200, openai_completion("second try worked"))
        url = self.start_server(respond)
        req = self.write_request({"model": "gpt-5.6-terra", "reasoning_effort": "low"})
        with self.patch_provider("openai", url), \
                mock.patch.object(mod.time, "sleep"):
            envelope, code = run_main(["--no-stream", "openai", req, self.base],
                                      {"OPENAI_API_KEY": "k", "ATTEMPTS": "2"})
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["attempts"], 2)
        self.assertEqual(state["calls"], 2)

    def test_transient_errors_to_exhaustion(self):
        url = self.start_server(
            lambda h: h.send_json(500, {"error": {"message": "still down"}}))
        req = self.write_request({"model": "gpt-5.6-terra", "reasoning_effort": "low"})
        with self.patch_provider("openai", url), \
                mock.patch.object(mod.time, "sleep"):
            envelope, code = run_main(["--no-stream", "openai", req, self.base],
                                      {"OPENAI_API_KEY": "k", "ATTEMPTS": "2"})
        self.assertEqual(code, 1)
        self.assertEqual(envelope["status"], "failed")
        self.assertEqual(envelope["error_class"], "server_error")
        self.assertEqual(envelope["attempts"], 2)
        self.assertEqual(len(_Handler.requests), 2)

    def test_network_error_envelope(self):
        # a port that was just bound and closed — nothing is listening
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        req = self.write_request({"model": "gpt-5.6-terra", "reasoning_effort": "low"})
        with self.patch_provider("openai", "http://127.0.0.1:%d/v1" % port):
            envelope, code = run_main(["openai", req, self.base],
                                      {"OPENAI_API_KEY": "k", "ATTEMPTS": "1"})
        self.assertEqual(code, 1)
        self.assertEqual(envelope["status"], "failed")
        self.assertEqual(envelope["error_class"], "network")

    def test_timeout_budget_not_retried(self):
        def respond(h):
            time.sleep(2)  # never answer within MAX_TIME
            h.send_json(200, openai_completion("too late"))
        url = self.start_server(respond)
        req = self.write_request({"model": "gpt-5.6-terra", "reasoning_effort": "low"})
        with self.patch_provider("openai", url):
            envelope, code = run_main(["openai", req, self.base],
                                      {"OPENAI_API_KEY": "k", "MAX_TIME": "0.5",
                                       "ATTEMPTS": "4"})
        self.assertEqual(code, 1)
        self.assertEqual(envelope["status"], "failed")
        self.assertEqual(envelope["error_class"], "timeout_budget")
        self.assertEqual(envelope["attempts"], 1)  # deterministic — one attempt
        self.assertIn("larger MAX_TIME", envelope["detail"])

    def test_gemini_no_stream_uses_plain_endpoint(self):
        url = self.start_server(lambda h: h.send_json(200, {
            "candidates": [{"content": {"parts": [{"text": "review"}]}}],
            "usageMetadata": {"totalTokenCount": 4}}))
        req = self.write_request({"contents": []})
        tmpl = url + "/v1beta/models/{model}:generateContent"
        with self.patch_provider("gemini", tmpl):
            envelope, code = run_main(
                ["--no-stream", "gemini", req, self.base, "gemini-2.5-pro"],
                {"GEMINI_API_KEY": "k"})
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["chars"], len("review"))
        path = _Handler.requests[0][0]
        self.assertIn(":generateContent", path)
        self.assertNotIn("streamGenerateContent", path)
        self.assertNotIn("alt=sse", path)

    def test_pid_file_removed_on_clean_exit(self):
        # The orphan-kill contract needs a real process exit (atexit), so run
        # the runner as an actual child, pointing its provider at our server.
        url = self.start_server(
            lambda h: h.send_json(200, openai_completion("done")))
        req = self.write_request({"model": "gpt-5.6-terra", "reasoning_effort": "low"})
        driver = (
            "import importlib.util, sys\n"
            "script, url, req, base = sys.argv[1:5]\n"
            "spec = importlib.util.spec_from_file_location('rr', script)\n"
            "m = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(m)\n"
            "m.PROVIDERS['openai'] = (url, 'OPENAI_API_KEY', 'bearer')\n"
            "sys.argv = ['run-request.py', '--no-stream', 'openai', req, base]\n"
            "m.main()\n")
        env = {k: v for k, v in os.environ.items() if k not in RUNNER_ENV}
        env["OPENAI_API_KEY"] = "k"
        proc = subprocess.run(
            [sys.executable, "-c", driver, os.path.abspath(SCRIPT), url,
             req, self.base],
            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        envelope = json.loads(proc.stdout)
        self.assertEqual(envelope["status"], "completed")
        self.assertFalse(os.path.exists(self.base + "-pid.txt"),
                         "pid file must be removed on clean exit")

    def test_failed_rerun_clears_stale_text(self):
        url = self.start_server(
            lambda h: h.send_json(200, openai_completion("fresh review")))
        req = self.write_request({"model": "gpt-5.6-terra", "reasoning_effort": "low"})
        env = {"OPENAI_API_KEY": "k"}
        with self.patch_provider("openai", url):
            envelope, code = run_main(["--no-stream", "openai", req, self.base], env)
        self.assertEqual(code, 0)
        text_path = envelope["text_path"]
        self.assertTrue(os.path.exists(text_path))

        _Handler.respond = staticmethod(
            lambda h: h.send_json(400, {"error": {"message": "nope"}}))
        with self.patch_provider("openai", url):
            envelope, code = run_main(["--no-stream", "openai", req, self.base], env)
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(text_path),
                         "a failed rerun must not leave the prior run's review")


class TruncationTests(_RunnerFixture, unittest.TestCase):
    """A run cut off at the model's output-token cap is `partial`, not `completed`.

    The runner sends no max_tokens of its own, so the cap is the provider's
    server-side default and the review simply stops mid-sentence. Every other
    reason a provider reports is recorded in the envelope but left `completed`:
    `partial` tells the reader to discard the last finding, which is too
    destructive for a stop this runner cannot characterize.
    """

    def stream(self, events):
        return self.start_server(lambda h: h.send_sse(events))

    def run_kimi(self, url):
        req = self.write_request({"model": "kimi-k3", "reasoning_effort": "low"})
        with self.patch_provider("kimi", url):
            return run_main(["kimi", req, self.base], {"MOONSHOT_API_KEY": "k"})

    def run_openai_json(self, body):
        url = self.start_server(lambda h: h.send_json(200, body))
        req = self.write_request({"model": "gpt-5.6-terra",
                                  "reasoning_effort": "low"})
        with self.patch_provider("openai", url):
            return run_main(["--no-stream", "openai", req, self.base],
                            {"OPENAI_API_KEY": "k"})

    # --- streaming ---

    def test_streamed_cap_truncation_is_partial(self):
        envelope, code = self.run_kimi(self.stream([
            {"choices": [{"delta": {"content": "finding one, and fin"}}]},
            {"choices": [{"index": 0, "finish_reason": "length",
                          "delta": {"content": ""}}],
             "usage": {"total_tokens": 45}},
            "[DONE]"]))
        self.assertEqual(code, 3)
        self.assertEqual(envelope["status"], "partial")
        self.assertEqual(envelope["finish_reason"], "length")
        self.assertIn("token cap", envelope["detail"])
        # what did arrive is still real output and still the deliverable
        self.assertEqual(envelope["chars"], len("finding one, and fin"))
        with open(envelope["text_path"]) as f:
            self.assertEqual(f.read(), "finding one, and fin")
        self.assertEqual(envelope["usage"], {"total_tokens": 45})

    def test_clean_stop_is_recorded_and_stays_completed(self):
        envelope, code = self.run_kimi(self.stream([
            {"choices": [{"delta": {"content": "the review"}}]},
            {"choices": [{"index": 0, "finish_reason": "stop", "delta": {}}]},
            "[DONE]"]))
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["finish_reason"], "stop")
        self.assertNotIn("detail", envelope)

    def test_non_cap_reason_never_discards_a_finding(self):
        envelope, code = self.run_kimi(self.stream([
            {"choices": [{"delta": {"content": "the review"}}]},
            {"choices": [{"index": 0, "finish_reason": "content_filter",
                          "delta": {}}]},
            "[DONE]"]))
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["finish_reason"], "content_filter")

    def test_unreported_reason_leaves_the_field_off(self):
        envelope, code = self.run_kimi(self.stream([
            {"choices": [{"delta": {"content": "the review"}}]}, "[DONE]"]))
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertNotIn("finish_reason", envelope)

    def test_reason_survives_a_trailing_usage_only_event(self):
        # include_usage puts the totals in a LAST event with choices: [], so the
        # runner has to keep the last NON-EMPTY reason, not the last event's
        envelope, code = self.run_kimi(self.stream([
            {"choices": [{"delta": {"content": "cut"}}]},
            {"choices": [{"index": 0, "finish_reason": "length", "delta": {}}]},
            {"choices": [], "usage": {"total_tokens": 9}},
            "[DONE]"]))
        self.assertEqual(code, 3)
        self.assertEqual(envelope["finish_reason"], "length")
        self.assertEqual(envelope["usage"], {"total_tokens": 9})

    def test_gemini_max_tokens_is_partial(self):
        url = self.start_server(lambda h: h.send_sse([
            {"candidates": [{"content": {"parts": [{"text": "cut off"}]}}]},
            {"candidates": [{"index": 0, "finishReason": "MAX_TOKENS",
                             "content": {"parts": [{"text": ""}]}}],
             "usageMetadata": {"totalTokenCount": 48}}]))
        req = self.write_request({"contents": []})
        tmpl = url + "/v1beta/models/{model}:generateContent"
        with self.patch_provider("gemini", tmpl):
            envelope, code = run_main(
                ["gemini", req, self.base, "gemini-3.1-pro-preview"],
                {"GEMINI_API_KEY": "k"})
        self.assertEqual(code, 3)
        self.assertEqual(envelope["status"], "partial")
        self.assertEqual(envelope["finish_reason"], "max_tokens")
        self.assertEqual(envelope["chars"], len("cut off"))

    # --- a stream that closes cleanly but never says it ended ---

    def test_close_without_an_end_marker_is_partial(self):
        # no error and no deadline, just EOF after some text: no [DONE] and no
        # finish reason, so nothing says the provider finished the review
        envelope, code = self.run_kimi(self.stream([
            {"choices": [{"delta": {"content": "finding one, and fin"}}]}]))
        self.assertEqual(code, 3)
        self.assertEqual(envelope["status"], "partial")
        self.assertIn("without an end marker", envelope["detail"])
        self.assertNotIn("finish_reason", envelope)
        with open(envelope["text_path"]) as f:
            self.assertEqual(f.read(), "finding one, and fin")

    def test_gemini_close_without_a_finish_reason_is_partial(self):
        # gemini never sends [DONE], so its finish reason is the only marker
        url = self.start_server(lambda h: h.send_sse([
            {"candidates": [{"content": {"parts": [{"text": "cut"}]}}]}]))
        req = self.write_request({"contents": []})
        tmpl = url + "/v1beta/models/{model}:generateContent"
        with self.patch_provider("gemini", tmpl):
            envelope, code = run_main(
                ["gemini", req, self.base, "gemini-3.8-flash"],
                {"GEMINI_API_KEY": "k"})
        self.assertEqual(code, 3)
        self.assertEqual(envelope["status"], "partial")
        self.assertIn("without an end marker", envelope["detail"])

    def test_minimax_finish_reason_without_done_stays_completed(self):
        # MiniMax's wire shape: the reason rides on the last content event,
        # a usage-only event follows, and no [DONE] ever comes
        url = self.stream([
            {"choices": [{"delta": {"content": "the "}}]},
            {"choices": [{"index": 0, "finish_reason": "stop",
                          "delta": {"content": "review"}}]},
            {"choices": [], "usage": {"total_tokens": 9}}])
        req = self.write_request({"model": "MiniMax-M3"})
        with self.patch_provider("minimax", url):
            envelope, code = run_main(["minimax", req, self.base],
                                      {"MINIMAX_API_KEY": "k"})
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["finish_reason"], "stop")
        self.assertEqual(envelope["usage"], {"total_tokens": 9})
        self.assertNotIn("detail", envelope)

    def cut_after(self, events):
        """Send events, then stall past a 2 s deadline: an interruption."""
        def respond(h):
            h.send_sse(events)
            time.sleep(4)
            h.send_sse([{"choices": [], "usage": {"total_tokens": 9}}, "[DONE]"])
        url = self.start_server(respond)
        req = self.write_request({"model": "kimi-k3", "reasoning_effort": "low"})
        with self.patch_provider("kimi", url):
            return run_main(["kimi", req, self.base],
                            {"MOONSHOT_API_KEY": "k", "DEADLINE": "2",
                             "ATTEMPTS": "1"})

    def test_interruption_after_a_finish_reason_stays_completed(self):
        # the finish reason ends the text; the break only costs the usage
        # totals, and a false partial would discard a real finding
        envelope, code = self.cut_after([
            {"choices": [{"index": 0, "finish_reason": "stop",
                          "delta": {"content": "the whole review"}}]}])
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["finish_reason"], "stop")
        self.assertNotIn("detail", envelope)
        with open(envelope["text_path"]) as f:
            self.assertEqual(f.read(), "the whole review")

    def test_interruption_after_a_cap_reason_is_a_cap_partial(self):
        envelope, code = self.cut_after([
            {"choices": [{"delta": {"content": "finding one, and fin"}}]},
            {"choices": [{"index": 0, "finish_reason": "length",
                          "delta": {}}]}])
        self.assertEqual(code, 3)
        self.assertEqual(envelope["status"], "partial")
        self.assertIn("token cap", envelope["detail"])

    def test_interruption_after_a_cap_with_no_text_is_output_cap(self):
        envelope, code = self.cut_after([
            {"choices": [{"index": 0, "finish_reason": "length",
                          "delta": {"content": ""}}]}])
        self.assertEqual(code, 1)
        self.assertEqual(envelope["error_class"], "output_cap")

    def test_text_after_the_finish_reason_keeps_a_break_partial(self):
        # no probed backend sends text after its finish reason; if one ever
        # does, the reason no longer vouches for the text, so fail safe
        envelope, code = self.cut_after([
            {"choices": [{"index": 0, "finish_reason": "stop",
                          "delta": {"content": "early "}}]},
            {"choices": [{"delta": {"content": "and more"}}]}])
        self.assertEqual(code, 3)
        self.assertEqual(envelope["status"], "partial")
        self.assertIn("interrupted", envelope["detail"])

    def test_usage_without_a_marker_is_still_partial(self):
        # usage totals are not an end marker
        envelope, code = self.run_kimi(self.stream([
            {"choices": [{"delta": {"content": "finding one"}}]},
            {"choices": [], "usage": {"total_tokens": 9}}]))
        self.assertEqual(code, 3)
        self.assertIn("without an end marker", envelope["detail"])

    def test_undecodable_lines_are_counted_in_the_log(self):
        envelope, code = self.run_kimi(self.stream([
            {"choices": [{"delta": {"content": "the review"}}]},
            "{not json",
            {"choices": [{"index": 0, "finish_reason": "stop", "delta": {}}]},
            "[DONE]"]))
        self.assertEqual(code, 0)
        with open(envelope["log_path"]) as f:
            self.assertIn("1 undecodable", f.read())

    def test_gemini_stream_reads_the_first_candidate_only(self):
        # the finish reason is tracked on candidate 0, and the non-streaming
        # path extracts candidate 0 alone; streaming must match both
        url = self.start_server(lambda h: h.send_sse([
            {"candidates": [
                {"index": 0, "finishReason": "STOP",
                 "content": {"parts": [{"text": "first"}]}},
                {"index": 1, "content": {"parts": [{"text": "second"}]}}]}]))
        req = self.write_request({"contents": []})
        tmpl = url + "/v1beta/models/{model}:generateContent"
        with self.patch_provider("gemini", tmpl):
            envelope, code = run_main(
                ["gemini", req, self.base, "gemini-3.8-flash"],
                {"GEMINI_API_KEY": "k"})
        self.assertEqual(code, 0)
        with open(envelope["text_path"]) as f:
            self.assertEqual(f.read(), "first")

    def test_empty_close_without_an_end_marker_stays_empty(self):
        # no text at all is still `empty` (retryable), with its own detail
        url = self.stream([{"choices": [{"delta": {"content": ""}}]}])
        with mock.patch.object(mod.time, "sleep"):
            envelope, code = self.run_kimi(url)
        self.assertEqual(code, 1)
        self.assertEqual(envelope["error_class"], "empty")
        self.assertEqual(envelope["detail"], "stream produced no text")
        self.assertEqual(envelope["attempts"], 4)

    # --- non-streaming ---

    def test_non_streaming_cap_truncation_is_partial(self):
        envelope, code = self.run_openai_json(
            openai_completion("half a review", {"total_tokens": 12},
                              finish="length"))
        self.assertEqual(code, 3)
        self.assertEqual(envelope["status"], "partial")
        self.assertEqual(envelope["finish_reason"], "length")
        self.assertIn("token cap", envelope["detail"])
        self.assertIn("raw_path", envelope)
        with open(envelope["text_path"]) as f:
            self.assertEqual(f.read(), "half a review\n")

    def test_non_streaming_clean_stop_stays_completed(self):
        envelope, code = self.run_openai_json(
            openai_completion("the review", finish="stop"))
        self.assertEqual(code, 0)
        self.assertEqual(envelope["status"], "completed")
        self.assertEqual(envelope["finish_reason"], "stop")

    # --- the cap reached before ANY text arrived: deterministic, not `empty` ---

    def test_streamed_cap_with_no_text_fails_once(self):
        # exactly what z.AI glm-5.3 did on 2026-08-20 at max_tokens=1500:
        # reasoning ate the whole allowance, content never started
        envelope, code = self.run_kimi(self.stream([
            {"choices": [{"delta": {"reasoning_content": "thinking..."}}]},
            {"choices": [{"index": 0, "finish_reason": "length",
                          "delta": {"content": ""}}],
             "usage": {"total_tokens": 1500}},
            "[DONE]"]))
        self.assertEqual(code, 1)
        self.assertEqual(envelope["status"], "failed")
        self.assertEqual(envelope["error_class"], "output_cap")
        self.assertEqual(envelope["attempts"], 1)  # ATTEMPTS defaults to 4
        self.assertIn("Retrying sends the identical request", envelope["detail"])

    def test_empty_stream_without_a_cap_reason_still_retries(self):
        # the control: an empty 200 the provider does not explain stays
        # transient, so the deterministic class cannot swallow real flakiness
        url = self.stream([{"choices": [{"delta": {"content": ""}}]}, "[DONE]"])
        with mock.patch.object(mod.time, "sleep"):  # 4 attempts = 90 s of backoff
            envelope, code = self.run_kimi(url)
        self.assertEqual(code, 1)
        self.assertEqual(envelope["error_class"], "empty")
        self.assertEqual(envelope["attempts"], 4)

    def test_non_streaming_cap_with_no_text_fails_once(self):
        envelope, code = self.run_openai_json(
            openai_completion("", {"total_tokens": 1500}, finish="length"))
        self.assertEqual(code, 1)
        self.assertEqual(envelope["error_class"], "output_cap")
        self.assertEqual(envelope["attempts"], 1)

    def test_minimax_thinking_to_the_cap_is_output_cap(self):
        # MiniMax carries its chain of thought inside content, so a run that
        # thinks all the way to the cap strips to nothing — the emptiness is
        # the cap, not flakiness. (A stream *cut* inside a think block is a
        # different branch and stays `empty`.)
        url = self.stream([
            {"choices": [{"delta": {"content": "<think>still weighing it"}}]},
            {"choices": [{"index": 0, "finish_reason": "length", "delta": {}}],
             "usage": {"total_tokens": 900}},
            "[DONE]"])
        req = self.write_request({"model": "MiniMax-M3"})
        with self.patch_provider("minimax", url):
            envelope, code = run_main(["minimax", req, self.base],
                                      {"MINIMAX_API_KEY": "k"})
        self.assertEqual(code, 1)
        self.assertEqual(envelope["error_class"], "output_cap")
        self.assertEqual(envelope["attempts"], 1)


class _DeadStdout(io.StringIO):
    """A reader that has gone away: every write raises, like a broken pipe."""

    def write(self, _s):
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self):
        raise BrokenPipeError(32, "Broken pipe")


class EnvelopeFileTests(_RunnerFixture, unittest.TestCase):
    """<base>-envelope.json: the outcome as an artifact, not just a message.

    Stdout reaches only the process that launched this one, so a launcher that
    dies takes the outcome with it. These pin the on-disk copy.

    Note: in-process runs always leave the pid file behind next to the envelope,
    because run_main_io catches SystemExit and atexit therefore never fires. A
    real process removes the pid file microseconds after writing the envelope —
    see test_subprocess_writes_envelope_and_removes_pid.
    """

    def setUp(self):
        super().setUp()
        self.envelope_path = self.base + "-envelope.json"
        # A test that drives cli() sets the module global by hand; make sure it
        # can never leak into another test.
        self.addCleanup(setattr, mod, "ENVELOPE_PATH", None)

    def read_envelope_file(self):
        with open(self.envelope_path) as f:
            return f.read()

    def completed_server(self, text="the review"):
        return self.start_server(
            lambda h: h.send_json(200, openai_completion(text, {"total_tokens": 3})))

    def openai_request(self):
        return self.write_request({"model": "gpt-5.6-terra",
                                   "reasoning_effort": "low"})

    # --- the regression the reviews caught ---

    def test_dead_stdout_does_not_corrupt_the_envelope(self):
        # The motivating case: the launcher is gone, so writing stdout raises.
        # That must not escape emit() into cli()'s catch-all, which would emit a
        # second, false "internal" envelope over the truthful one.
        url = self.completed_server()
        req = self.openai_request()
        with self.patch_provider("openai", url):
            _out, err, code = run_main_io(["--no-stream", "openai", req, self.base],
                                          {"OPENAI_API_KEY": "k"},
                                          stdout=_DeadStdout(), entry=mod.cli)
        self.assertEqual(code, 0, "a dead reader must not change the exit code")
        on_disk = json.loads(self.read_envelope_file())
        self.assertEqual(on_disk["status"], "completed")
        self.assertEqual(on_disk["chars"], len("the review"))
        self.assertNotIn("internal", err)

    def test_cli_catch_all_persists_internal_envelope(self):
        mod.ENVELOPE_PATH = self.envelope_path
        with mock.patch.object(mod, "main", side_effect=RuntimeError("boom")):
            out, _err, code = run_main_io([], entry=mod.cli)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error_class"], "internal")
        on_disk = json.loads(self.read_envelope_file())
        self.assertEqual(on_disk["error_class"], "internal")
        self.assertIn("boom", on_disk["detail"])

    # --- the four terminal statuses ---

    def test_completed_envelope_is_byte_identical_to_stdout(self):
        url = self.completed_server()
        req = self.openai_request()
        with self.patch_provider("openai", url):
            out, _err, code = run_main_io(["--no-stream", "openai", req, self.base],
                                          {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 0)
        self.assertEqual(self.read_envelope_file(), out)  # trailing newline included

    def test_partial_envelope_persisted(self):
        def respond(h):
            h.send_sse([{"choices": [{"delta": {"content": "three findings..."}}]}])
            time.sleep(3)
            h.send_sse([])
        url = self.start_server(respond)
        req = self.write_request({"model": "kimi-k3", "reasoning_effort": "low"})
        with self.patch_provider("kimi", url):
            out, _err, code = run_main_io(["kimi", req, self.base],
                                          {"MOONSHOT_API_KEY": "k", "DEADLINE": "1",
                                           "ATTEMPTS": "1"})
        self.assertEqual(code, 3)
        on_disk = json.loads(self.read_envelope_file())
        self.assertEqual(on_disk["status"], "partial")
        self.assertIn("detail", on_disk)
        self.assertEqual(self.read_envelope_file(), out)
        with open(on_disk["text_path"]) as f:
            self.assertEqual(f.read(), "three findings...")

    def test_failed_envelope_persisted(self):
        url = self.start_server(
            lambda h: h.send_json(400, {"error": {"message": "bad model name"}}))
        req = self.write_request({"model": "nope", "reasoning_effort": "low"})
        with self.patch_provider("openai", url):
            _out, _err, code = run_main_io(["--no-stream", "openai", req, self.base],
                                           {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 1)
        on_disk = json.loads(self.read_envelope_file())
        self.assertEqual(on_disk["status"], "failed")
        self.assertEqual(on_disk["error_class"], "bad_request")

    def test_gate_refusal_persists_usage_error(self):
        # A main session that forgot --long gets a typed explanation on disk
        # instead of silence, which is the whole point of writing usage errors.
        req = self.write_request({"model": "kimi-k3"})  # unset effort blocks
        _out, _err, code = run_main_io(["kimi", req, self.base],
                                       {"MOONSHOT_API_KEY": "k"})
        self.assertEqual(code, 2)
        on_disk = json.loads(self.read_envelope_file())
        self.assertEqual(on_disk["status"], "usage_error")
        self.assertIn("long-path request refused", on_disk["detail"])

    def test_unset_key_persists_usage_error(self):
        # A different path from the gate: post-gate, before the log is opened.
        req = self.write_request({"model": "kimi-k3", "reasoning_effort": "low"})
        _out, _err, code = run_main_io(["kimi", req, self.base])
        self.assertEqual(code, 2)
        on_disk = json.loads(self.read_envelope_file())
        self.assertEqual(on_disk["status"], "usage_error")
        self.assertIn("MOONSHOT_API_KEY not set", on_disk["detail"])

    # --- staleness, leakage, write failures ---

    def test_no_envelope_and_no_leak_when_base_is_unknown(self):
        # Pins the reset at the top of main(): an invocation that never learns a
        # base must not write into the previous invocation's directory.
        url = self.completed_server()
        req = self.openai_request()
        with self.patch_provider("openai", url):
            _out, _err, code = run_main_io(["--no-stream", "openai", req, self.base],
                                           {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 0)
        first = self.read_envelope_file()

        _out, _err, code = run_main_io(["kimi"])  # too few arguments
        self.assertEqual(code, 2)
        self.assertIsNone(mod.ENVELOPE_PATH)
        self.assertEqual(self.read_envelope_file(), first,
                         "the earlier run's envelope must be untouched")

    def test_stale_envelope_is_dropped_even_if_the_new_write_fails(self):
        # Seed a completed envelope, then run something that fails while the
        # envelope write is broken. The file must be gone rather than lying.
        with open(self.envelope_path, "w") as f:
            f.write(json.dumps({"status": "completed", "chars": 999}) + "\n")
        url = self.start_server(
            lambda h: h.send_json(400, {"error": {"message": "nope"}}))
        req = self.openai_request()
        with self.patch_provider("openai", url), \
                mock.patch("os.replace", side_effect=OSError("no")):
            out, err, code = run_main_io(["--no-stream", "openai", req, self.base],
                                         {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "failed")
        self.assertFalse(os.path.exists(self.envelope_path),
                         "a stale success must not survive a failed write")
        self.assertIn("could not write", err)
        self.assertFalse(os.path.exists(self.envelope_path + ".tmp"),
                         "the temp file must be cleaned up on failure")

    def test_write_failure_leaves_stdout_and_exit_code_alone(self):
        url = self.completed_server()
        req = self.openai_request()
        with self.patch_provider("openai", url), \
                mock.patch("os.replace", side_effect=OSError("nope")):
            out, err, code = run_main_io(["--no-stream", "openai", req, self.base],
                                         {"OPENAI_API_KEY": "k"})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "completed")
        self.assertIn("could not write", err)
        self.assertFalse(os.path.exists(self.envelope_path))
        self.assertFalse(os.path.exists(self.envelope_path + ".tmp"))

    def test_write_envelope_file_with_no_path_is_a_noop(self):
        self.assertFalse(mod.write_envelope_file(None, "{}\n"))

    # --- ordering, in a real process ---

    def test_subprocess_writes_envelope_and_removes_pid(self):
        # Only a real exit runs atexit, so this is the one place the documented
        # ordering (envelope written, then stdout, then the pid file dropped) can
        # be observed end-to-end.
        url = self.completed_server("done")
        req = self.openai_request()
        driver = (
            "import importlib.util, sys\n"
            "script, url, req, base = sys.argv[1:5]\n"
            "spec = importlib.util.spec_from_file_location('rr', script)\n"
            "m = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(m)\n"
            "m.PROVIDERS['openai'] = (url, 'OPENAI_API_KEY', 'bearer')\n"
            "sys.argv = ['run-request.py', '--no-stream', 'openai', req, base]\n"
            "m.cli()\n")
        env = {k: v for k, v in os.environ.items() if k not in RUNNER_ENV}
        env["OPENAI_API_KEY"] = "k"
        proc = subprocess.run(
            [sys.executable, "-c", driver, os.path.abspath(SCRIPT), url,
             req, self.base],
            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read_envelope_file(), proc.stdout)
        self.assertFalse(os.path.exists(self.base + "-pid.txt"),
                         "pid file must be gone once the envelope is on disk")


if __name__ == "__main__":
    unittest.main()
