#!/usr/bin/env python3
"""run-request.py — execute a second-opinion review request with classified retries.

Usage (build mode — the documented interface; the runner builds the request):
  run-request.py [--long] [--no-stream] --prompt-file <path>
                 [--model <id>] [--effort <level>] <provider> <output-base>
Usage (legacy mode — bring-your-own request body):
  run-request.py [--long] [--no-stream] <provider> <request.json>
                 <output-base> [gemini-model]
  provider     kimi | openai | deepseek | xai | zai | minimax | gemini over
               HTTP, or claude (build mode only), which runs the Claude Code
               CLI on the user's subscription; see "The claude provider" below
  output-base  writes <base>-raw.json, <base>-text.md, <base>-log.txt,
               <base>-pid.txt, <base>-envelope.json, and (build mode)
               <base>-request.json — the built body, re-runnable via legacy
               mode (gemini: append the resolved model as the 4th arg).
               claude writes <base>-raw.jsonl (the CLI's stream-json capture)
               and <base>-stderr.txt in place of -raw.json, and its
               -request.json is a record only: legacy mode refuses claude
  --prompt-file  UTF-8 review prompt; the runner wraps it in the standard
               system+user message shape (SYSTEM_PROMPT)
  --model      build mode: override the model (else SECOND_OPINION_<PROVIDER>_MODEL,
               else DEFAULT_MODELS). Legacy mode never reads that env var.
  --effort     build mode: low|medium|high|xhigh|max (case-insensitive).
               Omitted -> DEFAULT_EFFORT ("high") is injected for every
               provider but gemini. Pass --effort low for a quick check.
               gemini gets an explicit level as its thinkingLevel and takes
               only low|medium|high; omitted, it decides for itself.
  --long       acknowledge this is a long-path request (see "The gate" below)
  --no-stream  disable streaming (see "Streaming" below); rarely wanted

Env:
  MAX_TIME     socket timeout in seconds (default 1800). Its meaning depends on
               the mode: streaming (default) makes it an IDLE timeout — the most
               dead air tolerated between chunks — while --no-stream makes it the
               total wait for the whole response. This is a socket timeout either
               way, so it never bounds a streamed run's total duration; DEADLINE
               does that. For claude it is a wall limit on each attempt.
  DEADLINE     TOTAL wall-clock budget in seconds across all attempts and
               backoffs (default: none). Set this to slightly less than the
               caller's own timeout — retries then can never overrun it. Without
               it, 4 attempts at MAX_TIME=480 can run 33 minutes inside a Bash
               call that dies at 10. For claude it starts after the login
               check, which has its own 20 s limit.
  ATTEMPTS     max attempts (default 4; claude 2). Callers on a tight foreground budget
               should use 1 — a retry rarely fits a short window; the
               sanctioned background flow keeps the default.

The gate — why this script may refuse to start
----------------------------------------------
The sanctioned plugin flow always launches this script as a BACKGROUND task
with --long, so the gate never fires there; it protects DIRECT callers. A
foreground tool call dies at 10 minutes and orphans this process (it keeps
running and keeps billing), so the script refuses, with a usage_error, to
start a request that is too big or too slow for a foreground call unless
`--long` says the caller knows it is running in the background. Blocking
conditions:

  * the serialized request body >= 32768 bytes, or
  * reasoning_effort is high / xhigh / max (gemini: thinkingLevel high/xhigh), or
  * the model reasons at high or above when the request does not set
    reasoning_effort (the kimi K3 ids, which default to max; both deepseek models and
    grok-4.7, which default to high) — such a request is wire-identical to the
    explicit high/xhigh/max the line above already blocks; kimi-k3 measured at
    ~460s for a 10 KB prompt vs ~90s at "low". Reachable in legacy mode only:
    build mode always resolves an effort for these providers, or
  * gemini sets no thinkingLevel and the model thinks at high by default
    (gemini-4-hydrogen, gemini-4-neon) — in both modes, since build mode
    sends gemini no level unless --effort names one.

Since DEFAULT_EFFORT is "high", a build-mode call that does not pass --effort
trips the first effort condition by design — the default IS a long-path
request. A direct caller who wants a foreground run passes --effort low; the
sanctioned flow passes --long and is unaffected.

This is enforced here rather than in SKILL.md prose because prose gates get
skipped: the failure that motivated it was a 52 KB request started with no
MAX_TIME at all.

Stdout is EXACTLY one JSON envelope describing the outcome, so the calling agent
gets a typed result instead of parsing the log file:
  completed:   {"status":"completed","provider","model","http_status","attempts",
                "usage","text_path","chars","log_path"[,"finish_reason"]}
  partial:     {"status":"partial", ...same..., "detail"}   run cut short: the
                stream broke before the finish reason or ended without an
                end marker, or the model hit its output-token cap
  failed:      {"status":"failed","provider","model","error_class","http_status",
                "attempts","detail","raw_path","log_path"}
  usage_error: {"status":"usage_error","detail"}
Any of them also carries "redactions": {type: count} when the PII scan replaced
something in the outgoing body (see "PII redaction" below); never for claude,
whose envelope adds effective_model, cost_usd_equivalent and raw_path
(api-reference.md, "Claude backend", enumerates them).

Exit codes: 0 = text extracted; 1 = failed after retries; 2 = usage/input error;
3 = partial text on disk (the review was cut short but is readable).

finish_reason — why the model stopped
-------------------------------------
Providers report it in the same place streaming or not, at the choice/candidate
level rather than inside a streamed delta: `choices[0].finish_reason` on the
OpenAI-compatible backends, `candidates[0].finishReason` on gemini. Whatever the
provider sends is recorded in the envelope, lowercased. Verified 2026-08-20 on
z.AI glm-5.3 ("length") and gemini-3.1-pro-preview ("MAX_TOKENS"), both in the
same SSE event that carries the usage totals, and end to end on kimi-k3 (a
capped run returned `partial` with 1320 chars of review on disk); the cap reason
is unprobed on the other four backends, and an absent reason is reported as
absent, never as a clean stop. How each backend ends a clean stream (probed
2026-09-26) is in stream_sse's docstring.

Of the finish reasons, only a CAP_FINISH one downgrades a run to `partial`
(a stream with no end marker at all is `partial` too; see stream_sse). An
output cut at the token cap is a review that stops mid-sentence, and the
reader rule for `partial` says to discard the last finding — so every other
reason (content_filter, safety, …) stays `completed` with the reason visible
in the envelope. A false
`partial` would make the caller throw away a real finding; a filtered stop
reported as complete is visible and costs nothing.

A cap that is hit before ANY review text arrives is a failure, not a partial —
and a deterministic one, classified `output_cap` and never retried. Reasoning
runs first on the reasoning-by-default backends, so a small enough cap is spent
entirely on thinking and the content comes back empty; an identical retry burns
an identical budget. Measured 2026-08-20: z.AI glm-5.3 produced zero content at
caps of both 1500 and 4000 tokens, four attempts running before this class
existed, each one billed.

The runner sends no max_tokens of its own, so a cap here is always the
provider's server-side default.

The same envelope is also written to <base>-envelope.json
-------------------------------------------------------
Stdout has exactly one consumer: whoever launched this process. When that reader
dies first, the outcome dies with it — a completed review can sit on disk with
nothing saying it finished (observed 2026-07-30: a skill fork backgrounded a long
run, returned, and the finished review went unread for ~45 minutes). So the
envelope is persisted next to the other outputs, written atomically at the moment
a terminal outcome is reached and before stdout, so a reader that finds the
process gone always finds the outcome:

  * a fresh -envelope.json means a terminal outcome was reached (not that the
    process has already exited — it is written just before stdout and exit);
  * no envelope but a -pid.txt means it is probably still running (evidence, not
    proof: confirm with kill -0, and treat a pid file older than DEADLINE as
    stale);
  * neither means the outcome is unknown — never started, pid write failed,
    externally terminated, or the envelope write failed. SIGTERM/SIGINT/SIGKILL
    all end this process WITHOUT reaching emit(), so a cancelled run leaves no
    envelope. -log.txt usually says which, but a run can die before it opens.
    On the claude path SIGTERM/SIGINT first stop the child and remove the
    temp dir and pid file (exit 143); a SIGKILL leaves the child running to
    the end of its review and the temp dir behind.

The file describes the LATEST invocation at that output base: a previous run's
envelope is removed as soon as this one knows its base. Prefer a fresh base per
invocation if you need to associate an envelope with a specific run.

Streaming (default; --no-stream opts out)
-----------------------------------------
HTTP backends only. claude does not stream text: -raw.jsonl grows while the
CLI runs, -text.md is written once at the end, and --no-stream has no effect.

Two problems motivated it, both observed on a 51 KB high-effort review:

1. Non-streaming waits with an idle socket for the WHOLE generation, so the
   30-minute default timeout killed a legitimate request that simply needed
   longer — after generating for 30 minutes and returning nothing.
2. Everything generated before a timeout was discarded.

Streaming fixes both. urllib's timeout is per-read, so a stream that keeps
emitting chunks stays alive regardless of total duration (verified: a 48.6 s
generation completed under a 15 s timeout), and text is written to
<base>-text.md as it arrives, so an interrupted run leaves a usable partial
review rather than nothing.

MAX_TIME must still cover the SILENT phase before the first byte, and that phase
can be enormous. Measured 2026-07-21: gpt-5.6-sol at reasoning_effort=high sent
its first SSE event after 5.9 s on a small prompt but **nothing at all for over
10 minutes** on a 52 KB one, while kimi-k3 on the same 52 KB input started
streaming within 300 s. So a small MAX_TIME is NOT a safe "stall detector" — it
silently converts a slow-but-working request into a hard failure. Keep MAX_TIME
generous (the 1800 default) and use DEADLINE to bound total time, which is the
only thing that actually bounds a streamed run.

Retries: up to 4 attempts (claude: 2, and its 429s and other 4xx are never
retried). Transient failures (429, 5xx, network, timeout,
empty/garbled body) back off ATTEMPT*15s; 429 honors a capped Retry-After.
Deterministic failures (400 bad request, 404, a genuine 401/403 auth error,
plus timeout_budget and output_cap above) fail fast with no wasted attempts.
The one exception is OpenAI's *flaky* 401 "insufficient permissions" on ~50 KB+
inputs, which is transient and IS retried; a model the key's tier does not
include (e.g. gpt-5.6-luna on some accounts) returns that message on all 4
attempts and then fails.

The claude provider
-------------------
Not an HTTP backend: the runner checks `claude auth status` (a subscription
login, not an API key), then runs `claude -p` with no tools, settings, MCP
servers or project files, in an empty temp dir, with an allowlisted env that
drops every API key. It checks the CLI's init event for isolation, maps the
last result event to an envelope, and sends the prompt file unredacted (the
skills' prose rule still applies). POSIX only. Argv, env, mapping, envelope
fields and limits: api-reference.md, "Claude backend".

Stdlib only (urllib, json, ssl) — no dependencies, no venv.
"""
import atexit
import http.client
import json
import math
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime

# provider -> (url template, key env var, auth style)
PROVIDERS = {
    "kimi":     ("https://api.moonshot.ai/v1/chat/completions",      "MOONSHOT_API_KEY", "bearer"),
    "openai":   ("https://api.openai.com/v1/chat/completions",       "OPENAI_API_KEY",   "bearer"),
    "deepseek": ("https://api.deepseek.com/chat/completions",        "DEEPSEEK_API_KEY", "bearer"),
    "xai":      ("https://api.x.ai/v1/chat/completions",             "XAI_API_KEY",      "bearer"),
    "zai":      ("https://api.z.ai/api/paas/v4/chat/completions",    "ZAI_API_KEY",      "bearer"),
    "minimax":  ("https://api.minimax.io/v1/chat/completions",       "MINIMAX_API_KEY",  "bearer"),
    "gemini":   ("https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                 "GEMINI_API_KEY", "goog"),
}
DEFAULT_ATTEMPTS = 4
# The claude provider is not an HTTP backend: the runner drives the Claude Code
# CLI (`claude -p`) as a child process on the user's subscription. Build mode
# only. Fewer default attempts than HTTP: each retry is a full review against
# the subscription's usage limit. An explicit ATTEMPTS still wins.
CLAUDE = "claude"
CLAUDE_DEFAULT_ATTEMPTS = 2
ALL_PROVIDERS = tuple(PROVIDERS) + (CLAUDE,)
RETRY_AFTER_CAP = 120  # seconds — never wait longer than this on a Retry-After

# Where to persist the envelope. Set in main() as soon as the output base is
# known — deliberately before the request/gate/key checks, so a usage_error also
# leaves a typed explanation on disk. None until then (and reset on every entry
# to main(), which the in-process test suite relies on).
ENVELOPE_PATH = None

# Error classes that are worth retrying. "auth" is decided per-message below.
RETRYABLE = {"rate_limit", "server_error", "network", "timeout", "empty", "bad_response"}

# Finish reasons meaning the output was cut at the model's token cap, normalized
# to lowercase: the OpenAI-compatible backends say "length", gemini "MAX_TOKENS".
# Deliberately an allowlist, not "anything that isn't a clean stop" — see
# "finish_reason" in the module docstring.
CAP_FINISH = {"length", "max_tokens"}

# --- gate thresholds (see module docstring) ---
GATE_BYTES = 32768
HIGH_EFFORTS = {"high", "xhigh", "max"}
# Models that reason at high or above unless told otherwise, so an *unset*
# reasoning_effort is a long-path request — the same request the gate blocks
# when the level is spelled out. Keyed on that behavior, not on a level name:
# kimi-k3's unset default is its top tier ("max"), DeepSeek's and grok-4.7's
# are "high".
# Positive evidence only, and it differs per model. kimi-k3, kimi-k3.1-pro and
# kimi-k3.1-pro-highspeed: GET /v1/models reports
# reasoning_efforts.default_effort == "max" (K3.1 ids verified 2026-10-23). DeepSeek: GET /models
# reports effort.default_level == "high" for both models (verified
# 2026-09-25). deepseek-v4-pro also shows it on the wire: an omitted field
# bills the same prompt tokens as "high" (90 on a one-line prompt), "low"
# 11, "max" 103. deepseek-flash bills the same prompt tokens at every level, so
# its /models entry is the only evidence there. xAI: GET /v1/models reports
# capabilities.default_reasoning_effort == "high" for grok-4.7 (verified
# 2026-09-25). The retired id deepseek-v4-flash, served by deepseek-flash, shares
# the behavior but is left out on purpose: only current canonical ids are listed,
# and build mode always sets an effort; the older deepseek-chat/-reasoner
# aliases, which also resolve to the flash tier, are left out for the same
# reason. Membership follows behavior, not the
# docs' model tables: deepseek-v4-pro and grok-4.7 stay although no table
# recommends them, and grok-4.3 stays out (its /models default is "low").
HIGH_EFFORT_BY_DEFAULT = {"kimi-k3", "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed",
                          "deepseek-v4-pro", "deepseek-flash", "grok-4.7"}
# The gemini counterpart: models that think at high with no thinkingLevel.
# Google's thinking docs give high as the unset default for these two, and
# both spent 10-17k thought tokens on the bake-off review without a level
# (2026-12-01); argon and 3.8-flash default to medium and stay out. Thought
# counts do not prove the level (3.8-flash at medium spent 28k), so this rests
# on the docs, unlike HIGH_EFFORT_BY_DEFAULT: a wrong entry here only refuses
# a foreground run, while a missing one lets a slow run die at the 10-minute
# foreground kill.
GEMINI_HIGH_BY_DEFAULT = {"gemini-4-hydrogen", "gemini-4-neon"}

# --- build mode (0.2.0) ---
# The runner assembles the request itself from a prompt file; the fork no
# longer hand-builds request.json. Single authoritative home for per-provider
# default models (SKILL.md keeps routing guidance and alternatives only).
# Every default verified 2026-12-01 against the provider's GET /models and by
# a live completion through this runner at the shared "high" (gemini: its own
# thinking default). openai's default is the quick-check tier; routing.md
# routes in-depth reviews to gpt-6.2-sol with an explicit --model. Override
# without a release via SECOND_OPINION_<PROVIDER>_MODEL — read here, in build
# mode only; legacy mode never reads env for its model.
DEFAULT_MODELS = {
    "kimi":     "kimi-k3.1-pro",
    "openai":   "gpt-6-luna",
    "deepseek": "deepseek-flash",
    "xai":      "grok-4.3",
    "zai":      "glm-5.3",
    "minimax":  "MiniMax-M3.1-Flash",
    "gemini":   "gemini-4-hydrogen",
    "claude":   "claude-opus-5-5",
}
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# One reasoning level for every backend that has the parameter, so a review is
# comparable across providers instead of landing wherever each vendor's own
# default happens to sit. "high" is the highest level every backend accepts:
# glm-5.3 has no "medium" (z.AI error 1210), which rules the middle out, and
# xhigh/max are not offered everywhere. Overridden per call by --effort; "low" is the
# quick-check opt-out. gemini is not injected (GEMINI_THINKING_LEVELS below).
DEFAULT_EFFORT = "high"
# gemini's own reasoning control, generationConfig.thinkingConfig.thinkingLevel,
# sent only when --effort asks for it. Why there is no default: api-reference.md,
# "Gemini backend".
GEMINI_THINKING_LEVELS = ("low", "medium", "high", "xhigh")

# --- PII redaction (0.6.0) ---
# Every outgoing HTTP body, in both modes, is scanned for identifiers a regex
# can recognize with few false positives, and each match is replaced by a typed,
# numbered placeholder before anything is sent: the same value always gets the
# same number within a run, so a reviewer can still tell two addresses apart.
# No flag turns it off. The scan walks the final request object, keys and
# values, and the runner always sends the re-serialized scanned object, never
# the bytes it read: a duplicate key in a hand-built request.json would
# otherwise hide a value from json.loads but not from the wire. The patterns
# are deliberately narrow, because review targets are full of numbers: a phone
# number needs consistent separators (a bare 10-digit run is usually a Unix
# timestamp), and a card number needs a card prefix and a valid Luhn check
# (millisecond and microsecond timestamps start with "17", which no card prefix
# does). Credentials are scanned too, as one type, "secret" (below). Names,
# postal addresses, record contents and unlabelled secrets are beyond any
# regex; both skills' prompt rules cover those. Patterns, exemptions and the
# envelope field: api-reference.md, "PII redaction".
REDACTIONS = None  # type -> count for the current run; reset on entry to main()
_EMAIL = re.compile(r"(?<![\w.+%-])([\w.+%-]+)@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})(?![\w-])")
# Reserved for documentation and testing (RFC 2606, RFC 6761), plus
# icon@2x.png style image names.
_EMAIL_EXEMPT_DOMAIN = re.compile(
    r"(?:^|\.)(?:example\.(?:com|org|net)|example|test|invalid|localhost)$"
    r"|^\d+x\.(?:png|jpe?g|gif|webp|svg|avif)$", re.IGNORECASE)
# Role addresses, not people: ssh remotes (git@github.com) and no-reply senders.
_EMAIL_EXEMPT_LOCAL = {"git", "noreply", "no-reply"}
# North American (optionally led by "+1" or "1"), North American E.164
# ("+1" and exactly ten digits: timestamps have 10, 13 or 16), then
# international: "+", a country code, an optional "(0)"-style trunk group, then
# groups split by one separator used throughout. A trailing "x89" extension
# stays outside the match.
_PHONE = re.compile(
    r"(?<![\w./+-])(?:\+?1[-. ]?)?(?:\(\d{3}\) ?\d{3}[-. ]|\d{3}([-. ])\d{3}\1)\d{4}"
    r"(?=x\d|(?![\w/:-]|\.\d))"
    r"|(?<![\w./+-])\+1[2-9]\d{2}[2-9]\d{6}(?![\w/:.-])"
    r"|(?<![\w./+-])\+\d{1,3}([ -])(?:\(\d{1,4}\) ?)?\d{1,6}(?:\2\d{1,6}){1,4}(?![\w/:.-])")
_PLACEHOLDER = re.compile(r"\[REDACTED-([A-Z]+)-(\d+)\]")
_SSN = re.compile(r"(?<![\w./-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\w/-])")
_CARD = re.compile(
    r"(?<![\w./-])(?:\d{4}([ -])\d{4}\1\d{4}\1\d{4}|\d{4}([ -])\d{6}\2\d{5}|\d{15,16})(?![\w/-])")
# Visa, Mastercard (51-55, 2221-2720), Amex, Discover (6011, 644-649, 65).
_CARD_PREFIX = re.compile(
    r"^(?:4|5[1-5]|222[1-9]|22[3-9]\d|2[3-6]\d\d|27[01]\d|2720|3[47]|6011|64[4-9]|65)")


# Credentials (0.8.0), all one type, "secret". Only shapes that are secrets
# by construction or by their label: a private-key block, a password inside a
# URL, a value assigned to a name that ends in password/secret/token/…key, an
# Authorization value, tokens with a vendor prefix, JWTs and Slack webhook
# URLs. A bare high-entropy string is not matched: hashes, ids and test
# vectors look the same. Every free-form value stops at whitespace and at the
# characters that would start the next candidate, so no pattern rescans a long
# run once per candidate.
#
# A private-key block runs to its END marker within 20,000 characters; with
# none, through the base64 lines that follow (cat -n numbers allowed), and a
# short last line only when it is "="-padded.
_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r"(?:(?:(?!-----BEGIN ).){0,20000}?-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r"|(?:(?:\s|\\n)*(?:\d{1,6}\t)?[A-Za-z0-9+/=]{16,})*"
    r"(?:(?:\s|\\n)*(?:\d{1,6}\t)?[A-Za-z0-9+/]{1,15}={1,2}(?![A-Za-z0-9+/=]))?)",
    re.DOTALL)
# scheme://user:password@host, the userinfo ending before any "/", "?" or
# "#"; only the password is replaced. It runs to the last "@" before the
# host, so an unencoded "p@ssw0rd" goes whole.
_URL_CRED = re.compile(
    r"(?<![\w+.-])([A-Za-z][A-Za-z0-9+.-]*://[^\s/:@?#\"'<>]*:)([^\s/?#\"'<>]+)(?=@)")
# Template variables, left alone wherever a value is expected. In a URL a
# word stand-in ("password") is replaced all the same: left in place, the
# email shape would take "password@host".
# "<...>" covers <YOUR_KEY> and a tokenizer's special tokens (<|eot_id|>).
_TEMPLATE = re.compile(r"\$\{[^}]*\}|\{\{?[^}]*\}\}?|\[[^\]]*\]|<[^>]*>|\*+")
# An unquoted value that is a variable named like a secret, as in the keyword
# argument api_key=s2_api_key or password = settings2.password.
_REFERENCE = re.compile(
    r"(?=[a-z0-9_.]*[_.])[a-z_][a-z0-9_.]*(?:password|passwd|pwd|secret|token|key)"
    r"[a-z0-9_]*")
_TOKEN = re.compile(
    r"(?<![\w-])(?:"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}"                       # AWS access key id
    r"|gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|(?:xox[abeoprs]|xapp)-[A-Za-z0-9-]{10,}"        # Slack
    r"|sk-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{20,}"      # OpenAI, Anthropic, ...
    r"|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"           # Stripe
    r"|AIza[0-9A-Za-z_-]{35}"                          # Google API key
    r"|npm_[A-Za-z0-9]{36}|pypi-[A-Za-z0-9_-]{50,}|hf_[A-Za-z0-9]{30,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{8,}"  # JWT
    r")(?![\w-])"
    r"|https://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]+")
_SECRET_NAME = (r"(?:password|passwd|pwd|secret|token|api[-_]?key|access[-_]?key"
                r"|private[-_]?key|secret[-_]?key|auth[-_]?key)")
# name = "value" / "name": "value": any case, the value quoted. No backslash
# in the value: a tokenizer dump is full of "token": "\\x20the1" pairs.
_ASSIGN_QUOTED = re.compile(
    r"(?i)(\b\w*" + _SECRET_NAME + r"[\"']?\s*[:=]\s*)([\"'])([^\"'\s\\]{6,})\2")
# NAME=value as in an environment file: an upper-case name, the value not
# quoted (the whole pair may be: -e "DB_PASSWORD=...").
_ASSIGN_ENV = re.compile(
    r"(?m)((?:^|[\s\"'])[A-Z0-9_]*" + _SECRET_NAME.upper().replace("[-_]?", "_?")
    + r"=)([^\s\"'`$<>{}()\[\],;=]{6,}={0,2})(?=[\s\"'&]|$)")
# name: value / name = value, unquoted, any case, in prose, YAML or a header
# (db_password: ..., X-API-Key: ...). Only names that say what the value is;
# a bare "token", "secret" or "key" is too often something else in code.
_ASSIGN_BARE = re.compile(
    r"(?i)(\b\w*(?:password|passwd|pwd|api[-_]?key|client[-_]?secret"
    r"|secret[-_]?key|access[-_]?key|private[-_]?key|auth[-_]?token"
    r"|access[-_]?token)\s*[:=]\s*)"
    r"([^\s\"'`$<>{}()\[\],;:=]{6,}={0,2})(?=[\s),;&\"']|$)")
# Authorization: Basic|Bearer|Token <value>, and "Bearer <value>" on its own.
_AUTH = re.compile(
    r"(?i)(\bauthorization[\"']?\s*[:=]\s*[\"']?(?:basic|bearer|token)\s+"
    r"|\bbearer\s+)([A-Za-z0-9._~+/=-]{20,})(?![\w-])")
_HAS_LETTER_AND_DIGIT = re.compile(r"(?=.*[A-Za-z])(?=.*\d)")


def _luhn_ok(digits):
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _placeholder(state, kind, value):
    """The numbered placeholder for value, counting the replacement. Numbers
    continue past any placeholder already in the body (seeded by
    redact_request), so a second-round prompt quoting round one's
    [REDACTED-EMAIL-1] never gives a new value that same name."""
    counts, seen = state
    counts[kind] = counts.get(kind, 0) + 1
    key = (kind, value)
    if key not in seen:
        # The next free number per type is kept under (None, type): a body
        # with many distinct values must not rescan seen for each of them.
        nxt = seen.get((None, kind))
        if nxt is None:
            nxt = 1 + max((n for (k, _), n in seen.items() if k == kind),
                          default=0)
        seen[key] = nxt
        seen[(None, kind)] = nxt + 1
    return "[REDACTED-%s-%d]" % (kind.upper(), seen[key])


def _email_sub(state, m):
    local, domain = m.group(1), m.group(2)
    if local.lower() in _EMAIL_EXEMPT_LOCAL or _EMAIL_EXEMPT_DOMAIN.search(domain):
        return m.group(0)
    return _placeholder(state, "email", m.group(0).lower())


def _phone_sub(state, m):
    digits = re.sub(r"\D", "", m.group(0))
    # The bound is part of the pattern, not a sanity check: "+1 2026-10-23"
    # matches the international shape and is left alone only here.
    if not 10 <= len(digits) <= 15:
        return m.group(0)
    return _placeholder(state, "phone", digits)


def _ssn_sub(state, m):
    return _placeholder(state, "ssn", m.group(0))


def _card_sub(state, m):
    digits = re.sub(r"[ -]", "", m.group(0))
    if (len(digits) == 15) != digits.startswith(("34", "37")) \
            or not _CARD_PREFIX.match(digits) or not _luhn_ok(digits):
        return m.group(0)
    return _placeholder(state, "card", digits)


def _secret_sub(state, m):
    return _placeholder(state, "secret", m.group(0))


def _url_cred_sub(state, m):
    """The position in the URL marks the password, so any value is replaced,
    with or without a digit; only a template variable is left alone."""
    value = m.group(2)
    if _TEMPLATE.fullmatch(value):
        return m.group(0)
    return m.group(1) + _placeholder(state, "secret", value)


def _labelled_secret_sub(state, m, long_ok=False):
    """For the patterns that keep a label and replace the value after it:
    the value is the last group. A value with no digit or no letter is left
    alone ("changeme", "required"), and so is a template variable or a
    placeholder ("${API_KEY_1}", "[SECRET-1]"). With long_ok, for a string
    literal, a value of 16 or more characters needs no digit (a passphrase);
    without it, a reference to a variable named like a secret is left alone
    (s2_api_key, settings2.password)."""
    value = m.group(m.lastindex)
    if _TEMPLATE.fullmatch(value) \
            or not long_ok and _REFERENCE.fullmatch(value) or not (
            _HAS_LETTER_AND_DIGIT.match(value)
            or long_ok and len(value) >= 16 and re.search("[A-Za-z]", value)):
        return m.group(0)
    start = m.start(m.lastindex) - m.start(0)
    whole = m.group(0)
    return (whole[:start] + _placeholder(state, "secret", value)
            + whole[start + len(value):])


def _assigned_secret_sub(state, m):
    """The quoted and the environment-file assignment: a string literal, not
    an expression, so a long value with no digit is replaced too. The bare
    and Authorization shapes keep the digit rule: there a long digit-free
    value is usually code (password = credentials.password)."""
    return _labelled_secret_sub(state, m, long_ok=True)


def redact_pii(text, state):
    """Return text with every recognized identifier replaced by its
    placeholder. state is (counts, seen): counts[type] gains one per
    replacement; seen numbers the distinct values. No overlap between the
    personal-data shapes is known; cards and SSNs run before phones only as
    a precaution, the phone shape being the loosest. Credentials run first:
    the email shape would otherwise take the tail of a URL password and its
    host for an address. Among them the labelled shapes run before the
    prefixed tokens, so a token inside a longer labelled value goes with
    the whole value instead of leaving the rest of it behind."""
    for pattern, sub in ((_PRIVATE_KEY, _secret_sub),
                         (_URL_CRED, _url_cred_sub),
                         (_ASSIGN_QUOTED, _assigned_secret_sub),
                         (_ASSIGN_ENV, _assigned_secret_sub),
                         (_ASSIGN_BARE, _labelled_secret_sub),
                         (_AUTH, _labelled_secret_sub),
                         (_TOKEN, _secret_sub),
                         (_EMAIL, _email_sub), (_CARD, _card_sub),
                         (_SSN, _ssn_sub), (_PHONE, _phone_sub)):
        text = pattern.sub(lambda m, sub=sub: sub(state, m), text)
    return text


def redact_obj(obj, state):
    """redact_pii over every string of a parsed JSON body, keys included. Two
    keys that redact to the same placeholder would silently merge, so that
    raises instead, and the caller fails closed."""
    if isinstance(obj, str):
        return redact_pii(obj, state)
    if isinstance(obj, list):
        return [redact_obj(v, state) for v in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            rk = redact_pii(k, state)
            if rk in out:
                raise ValueError("two keys redact to the same placeholder")
            out[rk] = redact_obj(v, state)
        return out
    return obj


def _seed_existing(obj, seen):
    """Reserve the numbers of placeholders already present in obj."""
    if isinstance(obj, str):
        for m in _PLACEHOLDER.finditer(obj):
            seen[(m.group(1).lower(), ("existing", m.group(2)))] = int(m.group(2))
    elif isinstance(obj, list):
        for v in obj:
            _seed_existing(v, seen)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _seed_existing(k, seen)
            _seed_existing(v, seen)


def redact_request(request_obj):
    """Scan the whole request object; return (scanned object, counts). Any
    failure of the scan is a usage_error, so an unscanned body is never sent.
    The detail names the exception type only: its message could quote input."""
    counts, seen = {}, {}
    try:
        _seed_existing(request_obj, seen)
        return redact_obj(request_obj, (counts, seen)), counts
    except Exception as e:  # noqa: BLE001 - fail closed
        usage_error("PII redaction failed, nothing was sent (%s)"
                    % type(e).__name__)


SYSTEM_PROMPT = ("You are an expert reviewer providing a second opinion. "
                 "Be specific, cite evidence, and explain your reasoning.")

BOOL_FLAGS = {"--long", "--no-stream"}
VALUE_FLAGS = {"--prompt-file", "--model", "--effort"}
USAGE = ("usage: run-request.py [--long] [--no-stream] --prompt-file <path> "
         "[--model <id>] [--effort <level>] <provider> <output-base>\n"
         "   or: run-request.py [--long] [--no-stream] <provider> "
         "<request.json> <output-base> [gemini-model]")
# build mode first — it is the documented interface on every surface (USAGE,
# module docstring, api-reference.md); legacy is the escape hatch.


def write_envelope_file(path, payload):
    """Persist the serialized envelope beside the other outputs, atomically.

    Best-effort by design, like the pid file: neither the stdout contract nor the
    exit code may depend on a writable output directory. Returns False when the
    envelope could not be persisted, so the caller can say so on stderr.

    os.replace() from a temp file in the SAME directory is what makes a polling
    reader safe — it can never catch a half-written object.
    """
    if path is None:
        return False
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as f:
            f.write(payload)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def emit(envelope, exit_code):
    """Persist the envelope, print it on stdout, then exit.

    The stdout write is best-effort for the same reason the file is: in the case
    this whole mechanism exists for, the reader is already gone. A BrokenPipeError
    escaping here would reach the catch-all in cli(), which would call emit()
    again and overwrite a truthful envelope on disk with a false "internal" one.
    """
    if REDACTIONS:
        envelope.setdefault("redactions", dict(REDACTIONS))
    payload = json.dumps(envelope) + "\n"
    persisted = write_envelope_file(ENVELOPE_PATH, payload)
    try:
        sys.stdout.write(payload)
        sys.stdout.flush()
    except (OSError, ValueError):
        pass  # dead or closed reader — the on-disk envelope is the record now
    if not persisted and ENVELOPE_PATH is not None:
        try:
            sys.stderr.write("run-request.py: could not write %s\n" % ENVELOPE_PATH)
        except (OSError, ValueError):
            pass
    raise SystemExit(exit_code)


def usage_error(msg):
    sys.stderr.write("run-request.py: " + msg + "\n")
    emit({"status": "usage_error", "detail": msg}, 2)


def parse_args(argv):
    """Strict argv scan; shape errors are usage_errors raised HERE, while
    ENVELOPE_PATH is still None — so a malformed invocation can never remove a
    previous run's envelope at an output base it merely guessed. argparse is
    deliberately not used: it prints its own message and exits without an
    envelope, breaking the one-envelope contract."""
    opts, positionals = {}, []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in BOOL_FLAGS:
            opts[arg] = True
        elif arg in VALUE_FLAGS:
            if arg in opts:
                usage_error("%s given more than once" % arg)
            value = argv[i + 1] if i + 1 < len(argv) else None
            if not value or value.startswith("--"):
                usage_error("%s requires a value\n%s" % (arg, USAGE))
            opts[arg] = value
            i += 1
        elif arg.startswith("--"):
            usage_error("unknown flag %s\n%s" % (arg, USAGE))
        else:
            positionals.append(arg)
        i += 1
    return opts, positionals


def resolve_model(provider, flag_value):
    """Build-mode model precedence: --model, then SECOND_OPINION_<P>_MODEL
    (empty/whitespace treated as unset), then DEFAULT_MODELS. Legacy mode
    never calls this — its model lives in request.json / the 4th argument."""
    if flag_value:
        return flag_value
    env_value = os.environ.get(
        "SECOND_OPINION_%s_MODEL" % provider.upper(), "").strip()
    if env_value:
        return env_value
    return DEFAULT_MODELS[provider]


def resolve_effort(provider, flag_value):
    """Explicit --effort wins (validated case-insensitively, lowercased into
    the body). Absent: DEFAULT_EFFORT for every provider but gemini, which
    then gets no thinking control and decides for itself. gemini has no
    reasoning_effort; build_request sends an explicit level as its
    thinkingLevel, which takes low|medium|high|xhigh on gemini-4-hydrogen
    and gemini-4-neon (verified 2026-12-01, live probes; on
    gemini-3.8-flash and gemini-4-argon xhigh is a 400, 2026-10-23), so max
    is refused here for gemini rather than sent to fail. Why gemini gets no default: GEMINI_THINKING_LEVELS.

    Provider-keyed, deliberately — the model is not even a parameter here.
    DEFAULT_EFFORT is a *policy*: ask every backend for the same level. It
    needs no knowledge of a model's own default, so it covers a model reached
    through SECOND_OPINION_<PROVIDER>_MODEL too. If that model has no
    reasoning_effort, the provider may answer 400 (bad_request) or may accept
    the field and ignore it: kimi-k2.7-code returned 200 at every level
    (2026-09-25) although Moonshot documents the parameter for the K3 series only.

    Per-provider tier validity is still not checked here (glm-5.3 has no
    "medium"), except gemini's max above: the provider's 400, when it
    sends one, is the authority, which keeps a decay-prone table out of the
    code. Not every provider sends one: the Kimi K3 ids return 200 for an
    invented level (2026-10-23). DEFAULT_EFFORT is chosen to be valid
    everywhere, so the default path never relies on that."""
    if flag_value is not None:
        effort = flag_value.lower()
        if effort not in EFFORT_LEVELS:
            usage_error("--effort must be one of %s (got %r)"
                        % ("|".join(EFFORT_LEVELS), flag_value))
        if provider == "gemini" and effort not in GEMINI_THINKING_LEVELS:
            usage_error("gemini's thinkingLevel takes %s (got %r)"
                        % ("|".join(GEMINI_THINKING_LEVELS), flag_value))
        return effort
    if provider == "gemini":
        return None
    return DEFAULT_EFFORT


def read_prompt_file(path):
    """Mirrors the legacy request-file checks: missing/empty/unreadable and
    (new) non-UTF-8 are usage errors."""
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        usage_error("prompt file missing or empty: " + path)
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        usage_error("cannot read prompt file %s (%s)" % (path, e))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as e:
        usage_error("prompt file is not valid UTF-8: %s (%s)" % (path, e))


def build_request(provider, model, effort, prompt):
    """Field-for-field what the 0.1.x documented jq template produced."""
    if provider == "gemini":
        obj = {"systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
               "contents": [{"parts": [{"text": prompt}]}]}
        if effort is not None:
            obj["generationConfig"] = {"thinkingConfig": {"thinkingLevel": effort}}
        return obj
    obj = {"model": model}
    if effort is not None:
        obj["reasoning_effort"] = effort
    obj["messages"] = [{"role": "system", "content": SYSTEM_PROMPT},
                       {"role": "user", "content": prompt}]
    return obj


def gate_reasons(request_obj, size, url_model=None):
    """Why this request is long-path only, as (kind, text) pairs.

    url_model is gemini's model, which travels in the URL, not the body.

    Empty list = safe to run synchronously. The kind lets the refusal message
    suggest a remedy that actually applies: telling a caller to lower
    reasoning_effort when it is already "low" and the block is purely about size
    is noise, and noise in an error message gets acted on wrongly.
    """
    reasons = []
    if size >= GATE_BYTES:
        reasons.append(("size", "request body is %d bytes (>= %d)" % (size, GATE_BYTES)))
    model = request_obj.get("model") or url_model or ""
    effort = request_obj.get("reasoning_effort")
    thinking = request_obj.get("generationConfig")
    thinking = thinking.get("thinkingConfig") if isinstance(thinking, dict) else None
    level = thinking.get("thinkingLevel") if isinstance(thinking, dict) else None
    if isinstance(effort, str) and effort.lower() in HIGH_EFFORTS:
        reasons.append(("effort", "reasoning_effort=%s" % effort))
    elif isinstance(level, str) and level.lower() in HIGH_EFFORTS:
        reasons.append(("effort", "thinkingLevel=%s" % level))
    elif url_model and level is None and model in GEMINI_HIGH_BY_DEFAULT:
        reasons.append(("effort", "%s thinks at high server-side and the "
                                  "request does not set thinkingLevel" % model))
    elif effort is None and not url_model and model in HIGH_EFFORT_BY_DEFAULT:
        reasons.append(("effort", "%s reasons at high or above server-side and "
                                  "the request does not set reasoning_effort"
                                  % model))
    return reasons


def strip_think(text):
    """Drop <think>...</think> blocks from MiniMax M-series content.

    Unlike the other backends, which carry chain of thought in a separate
    reasoning_content/thought field the extractors already skip, MiniMax
    interleaves it INSIDE message content wrapped in <think> tags (verified
    2026-07-23 on MiniMax-M3). It is reasoning, not review — remove it. An
    unterminated block (stream cut mid-thought) drops the rest: everything
    after <think> is reasoning too. MiniMax-M3.1-Flash, the default since
    0.6.0, sends its reasoning in reasoning_content instead (no <think> in
    content on 2026-10-23, streamed or not), so this is a no-op for it and
    stays for MiniMax-M3.
    """
    out, i = [], 0
    while True:
        start = text.find("<think>", i)
        if start == -1:
            out.append(text[i:])
            break
        out.append(text[i:start])
        end = text.find("</think>", start)
        if end == -1:
            break
        i = end + len("</think>")
    return "".join(out).lstrip("\n")


def extract_text(provider, parsed):
    try:
        if provider == "gemini":
            parts = parsed["candidates"][0]["content"]["parts"]
            # thought parts are the model's chain of thought, not the review
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
        return parsed["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        return ""


def finish_reason(provider, obj):
    """Normalized finish reason from a response body or one SSE event, or "".

    The same field serves both: `choices[0].finish_reason` on the
    OpenAI-compatible backends, `candidates[0].finishReason` on gemini — at the
    choice/candidate level, not inside a streamed delta. Most SSE events omit it
    (and an include_usage event carries no choices at all), so "" means "not
    reported here", never "stopped cleanly".
    """
    try:
        if provider == "gemini":
            reason = (obj.get("candidates") or [{}])[0].get("finishReason")
        else:
            reason = (obj.get("choices") or [{}])[0].get("finish_reason")
    except (AttributeError, IndexError, TypeError):
        return ""
    return str(reason).strip().lower() if reason else ""


def cap_detail(reason):
    """The `partial` detail for output cut at the model's output-token cap."""
    return ('output stopped at the model\'s token cap (finish_reason "%s") — the '
            "review is cut off, not finished. Re-run with a shorter prompt, or "
            "on a backend whose cap fits the review." % reason)


def cap_exhausted_detail(reason):
    """The `output_cap` detail: the cap was reached before any review arrived.

    Observed 2026-08-20 on z.AI glm-5.3 capped at 1500 tokens: reasoning
    consumed the whole allowance and the content was empty, four times in a
    row. An empty 200 is normally transient, but this one is not — the retry
    sends the identical request and burns the identical budget.
    """
    return ('the model reached its output-token cap (finish_reason "%s") before '
            "emitting any review text — the whole allowance went to reasoning. "
            "Retrying sends the identical request and truncates identically: "
            "lower the reasoning effort, shorten the prompt, or route to "
            "another backend." % reason)


def error_detail(parsed, raw=b""):
    """Best-effort human-readable error string from a response body."""
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or json.dumps(err))
        if err is not None:
            return str(err)
    return raw[:300].decode("utf-8", "replace") if raw else "no body"


def classify(status, parsed, raw):
    detail = error_detail(parsed, raw)
    if status == 400:
        return "bad_request", detail
    if status in (401, 403):
        return "auth", detail
    if status == 404:
        return "not_found", detail
    if status == 429:
        return "rate_limit", detail
    if 500 <= status < 600:
        return "server_error", detail
    if parsed is None:
        return "bad_response", detail
    return "client_error", detail


def retryable(error_class, detail, provider):
    if error_class in RETRYABLE:
        return True
    if error_class == "auth":
        # OpenAI's flaky 401 "insufficient permissions" is transient and passes
        # on retry; a genuine auth failure (invalid/incorrect key) is not. This
        # is an OpenAI-specific quirk — retrying it elsewhere just burns 4
        # attempts and ~90s of backoff on a real permission error.
        return provider == "openai" and "insufficient permissions" in str(detail).lower()
    return False  # bad_request, not_found, client_error


def sse_delta(provider, event):
    """Pull (text_fragment, usage) out of one decoded SSE event."""
    if provider == "gemini":
        # candidate 0 only, like extract_text() and finish_reason()
        cands = event.get("candidates") or [{}]
        parts = (cands[0].get("content") or {}).get("parts") or []
        text = "".join(p["text"] for p in parts
                       if p.get("text") and not p.get("thought"))
        return text, event.get("usageMetadata") or {}
    choices = event.get("choices") or []
    delta = (choices[0].get("delta") or {}) if choices else {}
    # reasoning_content is the model's private chain of thought — it keeps the
    # connection alive during long thinking, but it is not the review.
    return delta.get("content") or "", event.get("usage") or {}


def stream_sse(resp, provider, text_path, logline, deadline_ts):
    """Consume an SSE body, writing text to text_path as it arrives.

    Returns (text, usage, stop, finish) — stop is None on a clean end, else a
    string naming why it ended early; finish is the provider's last reported
    finish reason, "" if it never sent one. Whatever arrived before an
    interruption is already on disk and is returned, so a partial review is
    never lost.

    A clean end needs an end marker: `[DONE]` or a finish reason. Probed
    2026-09-26, every backend sent a finish reason on a clean end; minimax
    and gemini sent no `[DONE]`. So text followed by a quiet EOF with
    neither marker is a stream cut short, not a finished review. The
    converse holds too: the finish reason arrives with the last text or
    after it, so a break after one costs only the usage totals, and stop
    stays None — unless text did follow the reason, which no probed backend
    sends; then the reason no longer vouches for the text and stop stands.
    """
    chunks, usage, stop, finish, done = [], {}, None, "", False
    text_after_finish, undecodable = False, 0
    out = open(text_path, "w")
    try:
        for raw in resp:
            if deadline_ts is not None and time.monotonic() >= deadline_ts:
                stop = "DEADLINE reached mid-stream"
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue  # skip blank lines, comments (":"), and event: fields
            payload = line[5:].strip()
            if payload == "[DONE]":
                done = True
                break
            try:
                event = json.loads(payload)
            except ValueError:
                undecodable += 1
                continue
            piece, u = sse_delta(provider, event)
            if piece and finish:
                text_after_finish = True  # finish came in an EARLIER event
            reason = finish_reason(provider, event)
            if reason:
                finish = reason  # last non-empty wins; most events carry none
            if u:
                usage = u
            if piece:
                chunks.append(piece)
                out.write(piece)
                out.flush()  # partial output must survive a kill -9
    except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError,
            http.client.HTTPException) as e:
        reason = getattr(e, "reason", e)
        stop = "stream interrupted: %s" % str(reason)[:200]
    finally:
        out.close()
    if stop is not None and finish and not text_after_finish:
        logline("%s, after finish_reason=%s: the text is whole" % (stop, finish))
        stop = None
    elif stop is None and not done and not finish and chunks:
        stop = ("stream ended without an end marker (no [DONE], no finish "
                "reason): the provider closed the connection before saying "
                "the review was finished — or it never marks the end, and "
                "then every run on it ends this way")
    text = "".join(chunks)
    logline("stream: %d chars, %d chunks%s%s%s" %
            (len(text), len(chunks),
             " finish_reason=" + finish if finish else "",
             " (%d undecodable data lines skipped)" % undecodable
             if undecodable else "",
             "" if stop is None else " — " + stop))
    return text, usage, stop, finish


def backoff(attempt, retry_after, logline, deadline_ts):
    """Sleep before the next attempt. False = the deadline leaves no room for it."""
    delay = attempt * 15
    if retry_after:
        try:
            v = float(retry_after)
            # a hostile or malformed header must never reach time.sleep():
            # negative and NaN both raise ValueError there.
            if math.isfinite(v):
                delay = max(0.0, min(v, RETRY_AFTER_CAP))
        except (TypeError, ValueError):
            pass  # HTTP-date form — fall back to the computed backoff
    if deadline_ts is not None and time.monotonic() + delay >= deadline_ts:
        logline("deadline leaves no room for a %gs backoff — stopping" % delay)
        return False
    logline("backoff %gs" % delay)
    time.sleep(delay)
    return True


# --- claude backend --------------------------------------------------------
# Tunables are read at call time (never as default-argument values), so tests
# can patch them on the module.
CLAUDE_AUTH_TIMEOUT = 20          # s, for `claude auth status`
CLAUDE_POLL = 0.5                 # s, supervision step for every child wait
CLAUDE_STOP_GRACE = 5             # s between SIGTERM and SIGKILL
CLAUDE_LINE_MAX = 16 * 1024 * 1024

# The child env is an allowlist: it routes traffic (proxies, CAs) and finds the
# profile, but never carries anything that changes who is billed — every
# *_API_KEY, ANTHROPIC_* and CLAUDE_CODE_USE_* is dropped by omission.
CLAUDE_ENV_ALLOW = ("HOME", "USER", "LOGNAME", "PATH", "SHELL", "TERM",
                    "TMPDIR", "LANG", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                    "NO_PROXY", "http_proxy", "https_proxy", "all_proxy",
                    "no_proxy", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
                    "SSL_CERT_DIR", "CLAUDE_CONFIG_DIR")
CLAUDE_ENV_ADD = {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
                  "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}


def claude_child_env(environ):
    """The env every claude child runs with (auth status and -p alike)."""
    env = {k: environ[k] for k in CLAUDE_ENV_ALLOW if k in environ}
    env.update((k, v) for k, v in environ.items() if k.startswith("LC_"))
    # The child runs in the temp dir, so a relative profile path would point
    # somewhere else there; an empty one would mean "the temp dir". An
    # absolute one passes byte-for-byte: the CLI derives the profile's
    # Keychain entry from the string, so normalizing it would change profiles.
    config_dir = env.get("CLAUDE_CONFIG_DIR")
    if config_dir and not os.path.isabs(config_dir):
        env["CLAUDE_CONFIG_DIR"] = os.path.abspath(config_dir)
    elif not config_dir:
        env.pop("CLAUDE_CONFIG_DIR", None)
    env.update(CLAUDE_ENV_ADD)
    return env


def claude_argv(exe, model, effort):
    """The review child's argv: no tools, no session file, no settings, MCP
    servers or slash commands; the runner's system prompt is appended to the
    harness prompt."""
    return [exe, "-p", "--model", model, "--effort", effort,
            "--tools", "", "--no-session-persistence",
            "--output-format", "stream-json", "--verbose",
            "--append-system-prompt", SYSTEM_PROMPT,
            "--strict-mcp-config", "--setting-sources", "",
            "--disable-slash-commands"]


class _Latch:
    """Set by the claude path's SIGTERM/SIGINT handlers; polled, never raised."""

    def __init__(self):
        self._set = False

    def set(self):
        self._set = True

    def is_set(self):
        return self._set


def install_claude_latch():
    """Install latch-only SIGTERM/SIGINT handlers. Returns (latch, previous
    handlers) for restore_handlers()."""
    latch = _Latch()
    prev = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            prev[sig] = signal.signal(sig, lambda *_: latch.set())
        except (OSError, ValueError):
            pass  # not the main thread: no handler, the latch just never sets
    return latch, prev


def restore_handlers(prev):
    for sig, handler in prev.items():
        if handler is None:  # installed outside Python: nothing to put back
            continue
        try:
            signal.signal(sig, handler)
        except (OSError, ValueError, TypeError):
            pass


class _Live:
    """The one claude child currently running (auth or review), if any, and
    the pid file this run wrote, if any: run_claude's finally owns both."""

    def __init__(self):
        self.proc = None
        self.pid_path = None


def stop_child(live, grace=None):
    """SIGTERM, wait the grace (CLAUDE_STOP_GRACE, or less when the caller
    caps it by the time left), SIGKILL, reap. No-op when idle."""
    proc, live.proc = live.proc, None
    if proc is None:
        return
    if grace is None or grace > CLAUDE_STOP_GRACE:
        grace = CLAUDE_STOP_GRACE
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(max(0, grace))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    except OSError:
        pass
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass


def claude_preflight(exe, env, cwd, latch, live):
    """Check that the profile is logged in on a subscription. None = OK (or
    the latch was set: the caller checks it); else the usage_error detail.
    Captures the child's stdout and stderr — the runner's stdout is the
    envelope's — and never quotes them: only loggedIn, authMethod and
    apiProvider are read."""
    fail = "could not check the claude login: "
    if latch.is_set():
        return None
    try:
        proc = subprocess.Popen([exe, "auth", "status"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=cwd, env=env)
    except OSError as e:
        return fail + "cannot run %s (%s)" % (exe, e.strerror or type(e).__name__)
    live.proc = proc
    started = time.monotonic()
    while True:
        if latch.is_set():
            stop_child(live)
            return None
        try:
            out, _err = proc.communicate(timeout=CLAUDE_POLL)
            break
        except subprocess.TimeoutExpired:
            if time.monotonic() - started >= CLAUDE_AUTH_TIMEOUT:
                stop_child(live)
                return fail + ("`claude auth status` did not answer within %gs"
                               % CLAUDE_AUTH_TIMEOUT)
    live.proc = None
    if latch.is_set():
        return None
    try:
        status = json.loads(out)
    except (ValueError, RecursionError):
        status = None
    if proc.returncode != 0:
        # A signed-out profile exits 1 but still prints its status (verified
        # 2026-12, Claude Code 2.1.337): that is the login hint, not a
        # failed check.
        if not (isinstance(status, dict) and status.get("loggedIn") is False):
            return fail + ("`claude auth status` exited with status %d"
                           % proc.returncode)
    elif status is None:
        return fail + "`claude auth status` printed no JSON"
    elif not isinstance(status, dict):
        return fail + "`claude auth status` printed JSON that is not an object"
    def shown(value):
        if isinstance(value, str):
            return value[:64]
        try:  # loads accepts nesting that dumps cannot re-serialise
            return json.dumps(value)[:64]
        except (RecursionError, ValueError, TypeError):
            return "<unprintable>"

    method = status.get("authMethod")
    if status.get("loggedIn") is True and method == "claude.ai":
        # A subscription login billed elsewhere (Bedrock, Vertex, ...) is not
        # this provider: the CLI reports "firstParty" for Anthropic itself.
        if "apiProvider" in status and status["apiProvider"] != "firstParty":
            return ("claude in this profile runs through apiProvider=%s, not "
                    "Anthropic (firstParty); the claude provider runs only "
                    "on a first-party subscription. Nothing was sent."
                    % shown(status["apiProvider"]))
        return None
    return ("claude is not logged in with a subscription in this profile "
            "(authMethod=%s); run `claude auth login` there. Nothing was sent."
            % ("missing" if method is None else shown(method)))


CLAUDE_STALE = ("-text.md", "-raw.json", "-raw.jsonl", "-stderr.txt")
# Final for claude whatever retryable() says: a subscription usage limit lasts
# hours (every 429 is treated as one), and the rest fail identically again.
CLAUDE_FINAL = {"rate_limit", "launch", "timeout_budget", "output_cap",
                "isolation"}


def read_first_line(path):
    """The capture's first line, once complete: ("line", raw bytes without the
    newline) | ("pending", None) | ("overlong", None). A line may hold up to
    CLAUDE_LINE_MAX bytes before its newline; reads at most one byte more."""
    limit = CLAUDE_LINE_MAX
    try:
        with open(path, "rb") as f:
            data = f.read(limit + 1)
    except OSError:
        return ("pending", None)
    nl = data.find(b"\n")
    if nl != -1:
        return ("line", data[:nl])
    if len(data) > limit:
        return ("overlong", None)
    return ("pending", None)


def _capture_lines(f):
    """Yield each line of a binary capture (newline stripped), or None for a
    line over CLAUDE_LINE_MAX bytes; memory stays bounded by the limit."""
    limit = CLAUDE_LINE_MAX
    while True:
        chunk = f.readline(limit + 1)
        if not chunk:
            return
        if chunk.endswith(b"\n"):
            yield chunk[:-1]
        elif len(chunk) <= limit:
            yield chunk  # last line, no newline (a child cut off mid-write)
        else:
            while True:  # discard the rest of the overlong line
                rest = f.readline(65536)
                if not rest or rest.endswith(b"\n"):
                    break
            yield None


def parse_claude_capture(path):
    """(raw first line or None, the last well-formed `result` event or None)
    from a stream-json capture. Overlong, malformed and non-object lines are
    skipped; unknown event types are ignored."""
    first, result, seen_first = None, None, False
    try:
        with open(path, "rb") as f:
            for line in _capture_lines(f):
                if not seen_first:
                    first, seen_first = line, True
                if line is None:
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(event, dict) and event.get("type") == "result":
                    result = event
    except OSError:
        pass
    return first, result


def map_claude_result(result):
    """Map the last `result` event to an outcome:
    ("completed"|"partial", text, result) | ("failed", error_class,
    http_status, detail) | ("no_result",)."""
    if result is None:
        return ("no_result",)
    is_error, text = result.get("is_error"), result.get("result")
    if type(is_error) is not bool:
        return ("failed", "bad_response", None, "malformed result event")
    status = None
    if is_error:
        try:
            status = int(result.get("api_error_status"))
        except (TypeError, ValueError, OverflowError):
            pass
    if not isinstance(text, str):
        # A usage limit must stay a rate limit (final) even without a message.
        if status == 429:
            return ("failed", classify(status, None, b"")[0], status,
                    "HTTP 429 (no message)")
        return ("failed", "bad_response", None, "malformed result event")
    stop = result.get("stop_reason")
    if is_error:
        detail = text[:300] or "claude reported an error with no message"
        if status is None:
            return ("failed", "bad_response", None, detail)
        return ("failed", classify(status, None, b"")[0], status, detail)
    if not text:
        if stop == "max_tokens":
            return ("failed", "output_cap", None,
                    cap_exhausted_detail("max_tokens"))
        return ("failed", "empty", None, "claude returned an empty result")
    return ("partial" if stop == "max_tokens" else "completed", text, result)


def claude_retryable(error_class, http_status):
    if error_class in CLAUDE_FINAL:
        return False
    if http_status is not None and 400 <= http_status < 500:
        return False  # the same request fails the same way (422 included)
    return retryable(error_class, "", CLAUDE)


def claude_backoff(attempt, logline, deadline_ts, latch):
    """Sleep before the next attempt in steps of at most CLAUDE_POLL, waking
    early on the latch (True; the caller checks it). False = the deadline
    leaves no room for the backoff."""
    delay = attempt * 15
    if deadline_ts is not None and time.monotonic() + delay >= deadline_ts:
        logline("deadline leaves no room for a %gs backoff — stopping" % delay)
        return False
    logline("backoff %gs" % delay)
    end = time.monotonic() + delay
    while not latch.is_set():
        left = end - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(CLAUDE_POLL, left))
    return True


def _stderr_tail(path):
    """The last 300 chars of the last 4 KB of the child's stderr, or ""."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 4096))
            data = f.read()
    except OSError:
        return ""
    return data.decode("utf-8", "replace").strip()[-300:]


def _effective_model(first):
    """The `model` of the init event on the capture's first line, or None."""
    try:
        event = json.loads(first)
    except (TypeError, ValueError, RecursionError):
        return None
    if (isinstance(event, dict) and event.get("type") == "system"
            and event.get("subtype") == "init"
            and isinstance(event.get("model"), str)):
        return event["model"]
    return None


CLAUDE_INIT_EMPTY = ("tools", "mcp_servers", "skills", "slash_commands")


def check_init(raw_first_line):
    """(is an init event, offending "field=value" strings) for the capture's
    first line. A clean init has every CLAUDE_INIT_EMPTY field an empty list,
    only plugins whose source ends in "@builtin", apiKeySource "none",
    output_style "default", and served_by_anthropic not false (the field is
    optional). A missing or wrong-typed field is an offense, never an
    exception."""
    try:
        event = json.loads(raw_first_line)
    except (TypeError, ValueError, RecursionError):
        return (False, [])
    if not (isinstance(event, dict) and event.get("type") == "system"
            and event.get("subtype") == "init"):
        return (False, [])

    def shown(field, value):
        # loads accepts nesting that dumps cannot re-serialise from here
        try:
            return "%s=%s" % (field, json.dumps(value)[:200])
        except (RecursionError, ValueError, TypeError):
            return "%s=<unprintable>" % field

    missing = object()
    offenses = []
    for field in CLAUDE_INIT_EMPTY:
        value = event.get(field, missing)
        if value is missing:
            offenses.append(field + "=missing")
        elif not isinstance(value, list) or value:
            offenses.append(shown(field, value))
    plugins = event.get("plugins", missing)
    if plugins is missing:
        offenses.append("plugins=missing")
    elif not isinstance(plugins, list):
        offenses.append(shown("plugins", plugins))
    else:
        for i, plugin in enumerate(plugins):
            if not isinstance(plugin, dict):
                offenses.append(shown("plugins[%d]" % i, plugin))
                continue
            source = plugin.get("source", missing)
            if source is missing:
                offenses.append("plugins[%d].source=missing" % i)
            elif not (isinstance(source, str) and source.endswith("@builtin")):
                offenses.append(shown("plugins[%d].source" % i, source))
    key_source = event.get("apiKeySource", missing)
    if key_source is missing:
        offenses.append("apiKeySource=missing")
    elif key_source != "none":
        offenses.append(shown("apiKeySource", key_source))
    style = event.get("output_style", missing)
    if style is missing:
        offenses.append("output_style=missing")
    elif style != "default":
        offenses.append(shown("output_style", style))
    if event.get("served_by_anthropic", missing) is False:
        offenses.append("served_by_anthropic=false")
    return (True, offenses)


def _isolation_failure(offenses):
    return ("isolation", None,
            "child context not minimized: " + "; ".join(offenses))


def _claude_body(base, exe, model, effort, prompt_bytes, body, tmp, latch,
                 live, request_bytes, long_ok, stream, max_time, deadline,
                 max_attempts):
    """Everything between the temp dir and the envelope. Returns an outcome:
    ("usage_error", detail) | ("envelope", envelope_dict, exit_code); on the
    latch the returned value is ignored."""
    # Clear both transports' outputs (see the HTTP path's stale cleanup)
    # first, so a refused or cancelled preflight leaves no earlier review.
    for suffix in CLAUDE_STALE:
        try:
            os.remove(base + suffix)
        except OSError:
            pass
    # Every attempt reads its stdin from this one snapshot of the prompt (the
    # bytes the request record was built from), so the prompt file may
    # change or vanish between attempts, and stdin is never an output file.
    stdin_path = os.path.join(tmp, "prompt.txt")
    try:
        with open(stdin_path, "wb") as f:
            f.write(prompt_bytes)
    except OSError as e:
        return ("usage_error", "cannot write the prompt snapshot %s (%s)"
                % (stdin_path, e))
    env = claude_child_env(os.environ)
    refused = claude_preflight(exe, env, tmp, latch, live)
    if refused is not None:
        return ("usage_error", refused)
    if latch.is_set():
        return None
    try:
        with open(base + "-request.json", "wb") as f:
            f.write(body)
    except OSError as e:
        return ("usage_error", "cannot write %s (%s)"
                % (base + "-request.json", e))
    log_path = base + "-log.txt"
    try:
        log = open(log_path, "a", encoding="utf-8")
    except OSError as e:
        return ("usage_error", "cannot write to output base %r (%s)"
                % (base, e))
    try:
        def logline(s):
            log.write(s + "\n")
            log.flush()

        # The orphan-kill pid file; no signal handlers here: the latch owns
        # signals, and run_claude's finally removes the file.
        pid_path = base + "-pid.txt"
        try:
            with open(pid_path, "w") as f:
                f.write("%d\n" % os.getpid())
            live.pid_path = pid_path
        except OSError:
            pass  # a missing pid file must never stop the actual request

        started = time.monotonic()
        deadline_ts = started + deadline if deadline is not None else None
        # Always max_time: the cutoff is a wall limit, not HTTP's idle timeout.
        logline("=== run %s provider=%s model=%s bytes=%d attempts<=%d "
                "max_time=%gs%s%s ===" %
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), CLAUDE, model,
                 request_bytes, max_attempts, max_time,
                 " deadline=%gs" % deadline if deadline is not None else "",
                 (" [--long]" if long_ok else "")
                 + ("" if stream else " [--no-stream]")))
        return _claude_attempts(base, exe, model, effort, stdin_path, tmp,
                                env, latch, live, logline, log_path, max_time,
                                deadline, deadline_ts, max_attempts)
    finally:
        log.close()


def _deadline_exhausted(last, attempt, deadline):
    """The failure when DEADLINE is gone before attempt `attempt` spawns.
    After a failed attempt its class stays the cause; the deadline only
    explains why there was no retry."""
    note = "DEADLINE=%gs exhausted after %d attempt(s)" % (deadline, attempt - 1)
    if attempt > 1:
        return (last[0], last[1], "%s; %s" % (last[2], note))
    return ("timeout_budget", None, note)


def _grace_left(deadline_ts):
    """The stop grace capped by the time DEADLINE leaves (None: uncapped)."""
    if deadline_ts is None:
        return None
    return max(0, deadline_ts - time.monotonic())


def _finite(value):
    """`value` with every non-finite number (nan, inf: json.loads accepts
    both, and json.dump would emit them as invalid JSON) dropped, recursively;
    _ABSENT when `value` itself is one."""
    if isinstance(value, float) and not math.isfinite(value):
        return _ABSENT
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            v = _finite(v)
            if v is not _ABSENT:
                out[k] = v
        return out
    if isinstance(value, list):
        return [v for v in map(_finite, value) if v is not _ABSENT]
    return value


_ABSENT = object()


def _claude_attempts(base, exe, model, effort, stdin_path, tmp, env, latch,
                     live, logline, log_path, max_time, deadline, deadline_ts,
                     max_attempts):
    """The attempt loop: spawn, supervise against the cutoff, map, retry."""
    raw_path, stderr_path = base + "-raw.jsonl", base + "-stderr.txt"
    text_path = base + "-text.md"
    last = ("timeout_budget", None, "no attempt made")
    attempt = 0
    for attempt in range(1, max_attempts + 1):
        if latch.is_set():
            return None
        if deadline_ts is not None and time.monotonic() >= deadline_ts:
            logline("deadline exhausted before attempt %d" % attempt)
            last = _deadline_exhausted(last, attempt, deadline)
            attempt -= 1
            break
        logline("=== attempt %d %s ===" %
                (attempt, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        attempt_start = time.monotonic()
        cutoff, bound = attempt_start + max_time, "MAX_TIME=%gs" % max_time
        if deadline_ts is not None and deadline_ts < cutoff:
            cutoff, bound = deadline_ts, "DEADLINE=%gs" % deadline

        # No pipes, so nothing can deadlock: the prompt snapshot is stdin,
        # and stdout/stderr go straight to files (truncated per attempt).
        argv = claude_argv(exe, model, effort)
        launch_error, too_late = None, False
        files = []
        try:
            for path, mode in ((stdin_path, "rb"), (raw_path, "wb"),
                               (stderr_path, "wb")):
                files.append(open(path, mode))
            if latch.is_set():
                return None
            # The last check before the spawn: no child starts past a cutoff.
            too_late = time.monotonic() >= cutoff
            if not too_late:
                live.proc = subprocess.Popen(
                    argv, stdin=files[0], stdout=files[1], stderr=files[2],
                    cwd=tmp, env=env)
            if latch.is_set():  # a signal during the spawn: the caller's
                return None     # finally stops the child just created
        except OSError as e:
            launch_error = "cannot run %s (%s)" % (
                exe if len(files) == 3 else e.filename,
                e.strerror or type(e).__name__)
        finally:
            for f in files:
                f.close()  # the child holds its own copies
        if launch_error is not None:
            logline("launch: %s" % launch_error)
            last = ("launch", None, launch_error)
            break
        if too_late:
            logline("cutoff passed before the spawn of attempt %d" % attempt)
            if deadline_ts is not None and time.monotonic() >= deadline_ts:
                last = _deadline_exhausted(last, attempt, deadline)
            else:
                last = ("timeout_budget", None,
                        "claude review exceeded %s before it started" % bound)
            attempt -= 1
            break

        # The isolation check runs as soon as the first line is complete, so
        # a leaky child is stopped early; it runs before the cutoff check, so
        # a leak seen in the last tick still reports isolation (fail closed).
        proc, timed_out, isolated = live.proc, False, False
        first_decided = False
        while True:
            if latch.is_set():
                return None
            if not first_decided:
                state, line = read_first_line(raw_path)
                if state == "line":
                    first_decided = True
                    is_init, offenses = check_init(line)
                    if is_init and offenses:
                        stop_child(live, _grace_left(deadline_ts))
                        last, isolated = _isolation_failure(offenses), True
                        break
                    if not is_init:
                        logline("first line not an init event")
                elif state == "overlong":
                    first_decided = True
                    logline("first line not an init event (over %d bytes)"
                            % CLAUDE_LINE_MAX)
            now = time.monotonic()
            if now >= cutoff and proc.poll() is None:
                timed_out = True
                break
            try:
                proc.wait(timeout=min(CLAUDE_POLL, max(0.01, cutoff - now)))
                break
            except subprocess.TimeoutExpired:
                continue
        if isolated:
            logline("isolation: %s — not retrying" % last[2])
            break
        if timed_out:
            stop_child(live, _grace_left(deadline_ts))
            last = ("timeout_budget", None,
                    "claude review exceeded %s" % bound)
            logline("timeout_budget: %s — not retrying" % last[2])
            break
        live.proc = None
        if proc.returncode:
            logline("claude exited with exit code %d" % proc.returncode)

        # Decide again from the whole capture: a fast child can exit before
        # the first tick. A leaky init wins over any result; with no init (or
        # an overlong first line) a review is never handed back, while an
        # error result keeps its own class (a model typo still reports 404).
        first, result = parse_claude_capture(raw_path)
        is_init, offenses = (check_init(first) if first is not None
                             else (False, []))
        mapped = map_claude_result(result)
        if is_init and offenses:
            last = _isolation_failure(offenses)
            logline("isolation: %s — not retrying" % last[2])
            break
        if not is_init and mapped[0] in ("completed", "partial"):
            last = ("isolation", None, "no init event: isolation unverified")
            logline("isolation: %s — not retrying" % last[2])
            break
        if mapped[0] in ("completed", "partial"):
            kind, text = mapped[0], mapped[1]
            try:
                with open(text_path, "w", encoding="utf-8",
                          errors="replace") as f:
                    f.write(text)
            except OSError as e:
                return ("usage_error", "cannot write %s (%s)" % (text_path, e))
            usage = result.get("usage")
            try:
                usage = _finite(usage) if isinstance(usage, dict) else {}
                usage_line = json.dumps(usage)
            except (RecursionError, ValueError, TypeError):
                usage, usage_line = {}, "{}"
            cost = result.get("total_cost_usd")
            if (isinstance(cost, bool) or not isinstance(cost, (int, float))
                    or not math.isfinite(cost)):
                cost = None
            stop = result.get("stop_reason")
            logline("usage: %s" % usage_line)
            logline("%s attempt %d" % ("SUCCESS" if kind == "completed"
                                       else "PARTIAL", attempt))
            envelope = {"status": kind, "provider": CLAUDE, "model": model,
                        "effective_model": _effective_model(first),
                        "http_status": None, "attempts": attempt,
                        "usage": usage, "cost_usd_equivalent": cost,
                        "text_path": text_path, "chars": len(text),
                        "raw_path": raw_path, "log_path": log_path}
            if isinstance(stop, str) and stop:
                envelope["finish_reason"] = stop
            if kind == "partial":
                envelope["detail"] = cap_detail("max_tokens")
            return ("envelope", envelope, 3 if kind == "partial" else 0)
        if mapped[0] == "no_result":
            last = ("bad_response", None, _stderr_tail(stderr_path)
                    or "claude exited with code %d and wrote no result event"
                    % proc.returncode)
        else:
            last = mapped[1:]
        error_class, status, detail = last
        logline("%s: %s" % (error_class, detail))
        if not claude_retryable(error_class, status):
            logline("deterministic %s — not retrying" % error_class)
            break
        if attempt < max_attempts and not claude_backoff(
                attempt, logline, deadline_ts, latch):
            break

    error_class, status, detail = last
    logline("FAILED after %d attempt(s): %s" % (attempt, error_class))
    sys.stderr.write("run-request.py: FAILED (%s) — see %s\n"
                     % (error_class, log_path))
    failed = {"status": "failed", "provider": CLAUDE, "model": model,
              "error_class": error_class, "http_status": status,
              "attempts": attempt, "detail": detail, "log_path": log_path}
    if os.path.exists(raw_path):
        failed["raw_path"] = raw_path
    return ("envelope", failed, 1)


def run_claude(base, exe, model, effort, prompt_bytes, body, request_bytes,
               long_ok, stream, max_time, deadline, max_attempts):
    """Run one review through the Claude Code CLI and emit its envelope.
    Never returns. `body` is the serialized logical request.

    The resource owner: whatever happens, the running child is stopped and the
    temp dir (and this run's pid file) removed before anything is emitted. On
    SIGTERM/SIGINT (the latch) it exits 143 with no envelope."""
    latch, prev = install_claude_latch()
    live = _Live()
    tmp = None
    outcome = None
    try:
        try:
            tmp = tempfile.mkdtemp(prefix="second-opinion-claude-")
            outcome = _claude_body(base, exe, model, effort, prompt_bytes,
                                   body, tmp, latch, live, request_bytes,
                                   long_ok, stream, max_time, deadline,
                                   max_attempts)
        finally:
            stop_child(live)
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
            if live.pid_path is not None:
                try:
                    os.remove(live.pid_path)
                except OSError:
                    pass
    except BaseException:
        restore_handlers(prev)
        raise
    if latch.is_set():
        restore_handlers(prev)
        raise SystemExit(143)
    try:
        if outcome[0] == "usage_error":
            usage_error(outcome[1])
        emit(outcome[1], outcome[2])
    finally:
        restore_handlers(prev)


def main():
    global ENVELOPE_PATH, REDACTIONS
    ENVELOPE_PATH = None  # never inherit a previous in-process run's path
    REDACTIONS = None
    opts, args = parse_args(sys.argv[1:])
    long_ok = opts.get("--long", False)
    stream = not opts.get("--no-stream", False)
    build = "--prompt-file" in opts
    if not build and ("--model" in opts or "--effort" in opts):
        usage_error("--model/--effort are build-mode flags — they require "
                    "--prompt-file (legacy mode's model lives in request.json "
                    "/ the 4th argument)\n" + USAGE)
    if build:
        if len(args) != 2:
            usage_error("build mode takes exactly two positional arguments: "
                        "<provider> <output-base> (got %d)\n%s"
                        % (len(args), USAGE))
        provider, base = args
        request_path, gemini_model = None, None
    else:
        if len(args) < 3:
            usage_error(USAGE)
        provider, request_path, base = args[0], args[1], args[2]
        gemini_model = args[3] if len(args) > 3 else None

    # Claim the envelope path only now that the invocation's SHAPE has
    # identified output-base unambiguously, and drop a previous run's envelope
    # right here rather than with the other stale outputs further down:
    # everything between the two points can exit early, and a stale
    # "completed" envelope outliving a fresh usage_error is exactly the false
    # signal this file exists to prevent. (A malformed-shape invocation never
    # reaches this line — parse_args and the checks above die first.)
    ENVELOPE_PATH = base + "-envelope.json"
    try:
        os.remove(ENVELOPE_PATH)
    except OSError:
        pass

    # Same reasoning for the built request body, which build mode writes only
    # after the gate and the key check pass: a refused run must not leave the
    # PREVIOUS run's body behind looking like this one's. Build mode only —
    # in legacy mode <base>-request.json can be the caller's own input file,
    # which is exactly the documented hand re-run of a built body.
    if build:
        try:
            os.remove(base + "-request.json")
        except OSError:
            pass

    # New in 0.2.0, both modes: the runner must not fail on a not-yet-created
    # output directory. `or "."` guards a bare relative base
    # (dirname("review") == ""), which works today and must keep working.
    try:
        os.makedirs(os.path.dirname(base) or ".", exist_ok=True)
    except OSError as e:
        usage_error("cannot create output directory for %r (%s)" % (base, e))

    if provider not in ALL_PROVIDERS:
        usage_error("unknown provider: %s (use %s)"
                    % (provider, "|".join(ALL_PROVIDERS)))
    if provider == CLAUDE and not build:
        usage_error("provider claude runs in build mode only: pass "
                    "--prompt-file <path> <provider> <output-base>\n" + USAGE)

    try:
        max_time = float(os.environ.get("MAX_TIME", "1800"))
    except ValueError:
        usage_error("MAX_TIME must be a number")
    if not math.isfinite(max_time) or max_time <= 0:
        usage_error("MAX_TIME must be finite and > 0 (got %r)" % max_time)
    deadline_raw = os.environ.get("DEADLINE", "").strip()
    try:
        deadline = float(deadline_raw) if deadline_raw else None
    except ValueError:
        usage_error("DEADLINE must be a number")
    if deadline is not None and (not math.isfinite(deadline) or deadline <= 0):
        usage_error("DEADLINE must be finite and > 0 (got %r)" % deadline)
    default_attempts = (CLAUDE_DEFAULT_ATTEMPTS if provider == CLAUDE
                        else DEFAULT_ATTEMPTS)
    try:
        max_attempts = int(os.environ.get("ATTEMPTS", str(default_attempts)))
    except ValueError:
        usage_error("ATTEMPTS must be an integer")
    if max_attempts < 1:
        usage_error("ATTEMPTS must be >= 1")

    raw_path, text_path, log_path = base + "-raw.json", base + "-text.md", base + "-log.txt"
    pid_path = base + "-pid.txt"

    if build:
        model = resolve_model(provider, opts.get("--model"))
        effort = resolve_effort(provider, opts.get("--effort"))
        prompt = read_prompt_file(opts["--prompt-file"])
        request_obj = build_request(provider, model, effort, prompt)
        if provider == "gemini":
            gemini_model = model
    else:
        if not os.path.isfile(request_path) or os.path.getsize(request_path) == 0:
            usage_error("request file missing or empty: " + request_path)
        try:
            with open(request_path, "rb") as f:
                body = f.read()
            request_obj = json.loads(body)
        except OSError as e:
            usage_error("cannot read request file %s (%s)" % (request_path, e))
        except ValueError as e:
            usage_error("request file is not valid JSON: %s (%s)" % (request_path, e))
        if not isinstance(request_obj, dict):
            usage_error("request file must contain a JSON object, got %s"
                        % type(request_obj).__name__)

    # Both modes: scan the final request object and send only its
    # re-serialization (see "PII redaction" above). Not for claude: its
    # request object is only the logical record of what was asked (the prompt
    # file itself goes to the child), so REDACTIONS stays None.
    if provider != CLAUDE:
        request_obj, REDACTIONS = redact_request(request_obj)
    body = json.dumps(request_obj).encode()

    request_bytes = len(body)  # gate size, before any stream fields are injected
    blocked = gate_reasons(request_obj, request_bytes,
                           gemini_model if provider == "gemini" else None)
    if blocked and not long_ok:
        kinds = {kind for kind, _ in blocked}
        remedies = []
        if "size" in kinds:
            remedies.append("trim the prompt below %d bytes" % GATE_BYTES)
        if "effort" in kinds:
            remedies.append('set %s to "low"' % (
                "thinkingLevel" if any("thinkingLevel" in text
                                       for _, text in blocked)
                else "reasoning_effort"))
        origin = (" (provider %s, model %s)" % (provider, model)) if build else ""
        usage_error(
            "long-path request refused: %s. A request this large or this slow "
            "can run well past 10 minutes; launch it as a background task "
            "(not a foreground tool call) and pass --long to acknowledge, or "
            "%s to keep it quick.%s"
            % ("; ".join(text for _, text in blocked), " and ".join(remedies),
               origin))

    if provider == CLAUDE:
        exe = shutil.which("claude")
        if not exe:
            usage_error("claude CLI not found on PATH (provider claude, model %s)"
                        % model)
        # A relative PATH entry resolves against the runner's cwd: pin it
        # before any child runs elsewhere.
        exe = os.path.abspath(exe)
        run_claude(base=base, exe=exe, model=model, effort=effort,
                   prompt_bytes=prompt.encode("utf-8"), body=body,
                   request_bytes=request_bytes, long_ok=long_ok,
                   stream=stream, max_time=max_time, deadline=deadline,
                   max_attempts=max_attempts)

    url_tmpl, key_env, _auth = PROVIDERS[provider]
    key = os.environ.get(key_env)
    if not key:
        if build:
            usage_error("%s not set (provider %s, model %s)"
                        % (key_env, provider, model))
        usage_error("%s not set" % key_env)

    if build:
        # Persist the built body so a failed run can be re-driven by hand:
        # verbatim through legacy mode for the OpenAI-compatible providers; a
        # gemini re-run appends the resolved model as the 4th argument (it is
        # in the log's run header, and in the usage_error details on the paths
        # that never open the log). Written only after the gate and key checks
        # pass — prompt.txt is the re-runnable artifact for refused runs.
        try:
            with open(base + "-request.json", "wb") as f:
                f.write(body)
        except OSError as e:
            usage_error("cannot write %s (%s)" % (base + "-request.json", e))

    if provider == "gemini":
        if not gemini_model:
            usage_error("gemini requires a model name as 4th arg")
        url = url_tmpl.format(model=gemini_model)
        model = gemini_model
        headers = {"Content-Type": "application/json", "x-goog-api-key": key}
        if stream:
            # Gemini streams from a different verb, and needs alt=sse to emit
            # SSE rather than a JSON array.
            url = url.replace(":generateContent", ":streamGenerateContent") + "?alt=sse"
    else:
        url = url_tmpl
        model = request_obj.get("model", "unknown")
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
        if stream:
            # Inject rather than require it in request.json, so callers cannot
            # forget it. include_usage makes the final event carry token counts.
            request_obj["stream"] = True
            request_obj.setdefault("stream_options", {"include_usage": True})
            body = json.dumps(request_obj).encode()

    # Clear outputs from any previous run at this base. Otherwise a failed rerun
    # leaves the PRIOR run's -text.md on disk, and a caller that reads the path
    # without checking the envelope gets a stale review it believes is fresh.
    # Both transports' outputs, so a base reused across an HTTP and a claude
    # run leaves nothing stale either way.
    for stale in (base + suffix for suffix in CLAUDE_STALE):
        try:
            os.remove(stale)
        except OSError:
            pass

    try:
        log = open(log_path, "a", encoding="utf-8")
    except OSError as e:
        usage_error("cannot write to output base %r (%s)" % (base, e))

    def logline(s):
        log.write(s + "\n")
        log.flush()

    # Record the PID so an orphan (fork killed, this process still billing) can
    # be found and killed: kill "$(cat <base>-pid.txt)". Removed on clean exit.
    try:
        with open(pid_path, "w") as f:
            f.write("%d\n" % os.getpid())

        def drop_pid_file(*_):
            try:
                os.remove(pid_path)
            except OSError:
                pass
            if _:  # arrived via signal — exit, which is what the killer asked for
                sys.exit(143)

        atexit.register(drop_pid_file)
        # atexit does NOT run on SIGTERM, and a stale PID file is worse than
        # none: PIDs get recycled, so a later `kill $(cat …-pid.txt)` could hit
        # an unrelated process. Streamed text already written stays on disk.
        signal.signal(signal.SIGTERM, drop_pid_file)
        signal.signal(signal.SIGINT, drop_pid_file)
    except (OSError, ValueError):
        pass  # a missing pid file must never stop the actual request

    started = time.monotonic()
    deadline_ts = started + deadline if deadline is not None else None
    logline("=== run %s provider=%s model=%s bytes=%d attempts<=%d %s=%gs%s%s ===" %
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), provider, model, request_bytes,
             max_attempts, "idle_timeout" if stream else "max_time", max_time,
             " deadline=%gs" % deadline if deadline is not None else "",
             (" [--long]" if long_ok else "") + ("" if stream else " [--no-stream]")))
    if REDACTIONS:
        logline("redacted before sending: %s" % ", ".join(
            "%s=%d" % kv for kv in sorted(REDACTIONS.items())))

    ctx = ssl.create_default_context()
    last = {"error_class": "unknown", "http_status": None, "detail": "no attempt made"}
    attempt = 0

    for attempt in range(1, max_attempts + 1):
        attempt_timeout = max_time
        if deadline_ts is not None:
            remaining = deadline_ts - time.monotonic()
            if remaining <= 0:
                logline("deadline exhausted before attempt %d" % attempt)
                last = {"error_class": "timeout", "http_status": None,
                        "detail": "DEADLINE of %gs exhausted after %d attempt(s)"
                                  % (deadline, attempt - 1)}
                attempt -= 1
                break
            # Never let one attempt outlive the caller's own timeout.
            attempt_timeout = min(max_time, remaining)
        logline("=== attempt %d %s (timeout %gs) ===" %
                (attempt, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), attempt_timeout))
        attempt_started = time.monotonic()
        retry_after = None
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=attempt_timeout, context=ctx) as resp:
                status = resp.getcode()
                if stream:
                    text, usage, stop, finish = stream_sse(
                        resp, provider, text_path, logline, deadline_ts)
                    if provider == "minimax" and "<think>" in text:
                        # tags can span SSE chunks, so strip after the join and
                        # rewrite the file so text_path matches the envelope
                        text = strip_think(text)
                        with open(text_path, "w") as f:
                            f.write(text)
                        logline("stripped <think> block: %d chars remain" % len(text))
                    if text:
                        # An interrupted stream is cut short whatever the model
                        # meant to do; a cap truncation is the same outcome
                        # reported by the provider instead of observed here.
                        kind, detail = "completed", None
                        if stop is not None:
                            kind, detail = "partial", stop
                        elif finish in CAP_FINISH:
                            kind, detail = "partial", cap_detail(finish)
                        logline("usage: %s" % json.dumps(usage))
                        logline("%s attempt %d" % (kind.upper(), attempt))
                        envelope = {"status": kind, "provider": provider, "model": model,
                                    "http_status": status, "attempts": attempt,
                                    "usage": usage, "text_path": text_path,
                                    "chars": len(text), "log_path": log_path}
                        if finish:
                            envelope["finish_reason"] = finish
                        if detail is not None:
                            envelope["detail"] = detail
                        emit(envelope, 3 if kind == "partial" else 0)
                    # A 200 stream that yielded no text at all — treat as empty
                    # (retryable) exactly like the non-streaming case, unless
                    # the provider says the cap is why, which makes it
                    # deterministic.
                    raw = b""
                    if stop is None and finish in CAP_FINISH:
                        last = {"error_class": "output_cap", "http_status": status,
                                "detail": cap_exhausted_detail(finish)}
                        logline("deterministic output_cap — not retrying")
                        break
                    last = {"error_class": "empty", "http_status": status,
                            "detail": stop or "stream produced no text"}
                    logline("empty: %s" % last["detail"])
                    if attempt < max_attempts and not backoff(attempt, None, logline, deadline_ts):
                        break
                    continue
                raw = resp.read()
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                raw = e.read() or b""   # can itself raise if the connection dropped;
            except Exception:           # an exception in an except block is uncatchable
                raw = b""               # by sibling handlers, so swallow it here
            retry_after = e.headers.get("Retry-After")
        except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError,
                http.client.HTTPException) as e:
            reason = getattr(e, "reason", e)
            is_timeout = isinstance(e, TimeoutError) or "timed out" in str(reason).lower()
            error_class = "timeout" if is_timeout else "network"
            spent = time.monotonic() - attempt_started
            logline("%s error after %.0fs: %s" % (error_class, spent, reason))
            last = {"error_class": error_class, "http_status": None, "detail": str(reason)[:300]}
            # A timeout that burned the WHOLE budget without a single byte is not
            # transient — the request simply needs longer than MAX_TIME allows,
            # and an identical retry fails identically. (Seen for real: four
            # 300 s attempts on one 52 KB gpt-5.6-sol request, ~20 min wasted.)
            if is_timeout and spent >= 0.9 * attempt_timeout:
                last["error_class"] = "timeout_budget"
                last["detail"] = ("no response within MAX_TIME=%gs. This request needs a "
                                  "larger MAX_TIME, not a retry — some backends (OpenAI on "
                                  "large high-effort inputs) send nothing at all for many "
                                  "minutes before the stream starts." % attempt_timeout)
                logline("deterministic timeout_budget — not retrying")
                break
            if attempt < max_attempts and not backoff(attempt, None, logline, deadline_ts):
                break
            continue

        with open(raw_path, "wb") as f:
            f.write(raw)
        logline("HTTP %s, %d bytes" % (status, len(raw)))

        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None

        if status == 200 and parsed is not None:
            text = extract_text(provider, parsed)
            if provider == "minimax":
                text = strip_think(text)
            finish = finish_reason(provider, parsed)
            if text:
                with open(text_path, "w") as f:
                    f.write(text + "\n")
                usage = parsed.get("usageMetadata") or parsed.get("usage") or {}
                kind = "partial" if finish in CAP_FINISH else "completed"
                logline("usage: %s" % json.dumps(usage))
                logline("%s attempt %d%s"
                        % ("SUCCESS" if kind == "completed" else "PARTIAL", attempt,
                           " finish_reason=" + finish if finish else ""))
                envelope = {"status": kind, "provider": provider, "model": model,
                            "http_status": status, "attempts": attempt, "usage": usage,
                            "text_path": text_path, "chars": len(text),
                            "raw_path": raw_path, "log_path": log_path}
                if finish:
                    envelope["finish_reason"] = finish
                if kind == "partial":
                    envelope["detail"] = cap_detail(finish)
                emit(envelope, 3 if kind == "partial" else 0)
            # 200 with no extractable text: normally transient, but not when
            # the provider says the cap is why — see cap_exhausted_detail.
            if finish in CAP_FINISH:
                error_class, detail = "output_cap", cap_exhausted_detail(finish)
            else:
                error_class = "empty"
                detail = error_detail(parsed, raw) or "empty response text"
        else:
            error_class, detail = classify(status, parsed, raw)

        logline("%s: %s" % (error_class, detail[:300]))
        last = {"error_class": error_class, "http_status": status, "detail": detail[:300]}

        if not retryable(error_class, detail, provider):
            logline("deterministic %s — not retrying" % error_class)
            break
        if attempt < max_attempts and not backoff(attempt, retry_after, logline, deadline_ts):
            break

    logline("FAILED after %d attempt(s): %s" % (attempt, last["error_class"]))
    sys.stderr.write("run-request.py: FAILED (%s) — see %s\n" % (last["error_class"], log_path))
    failed = {"status": "failed", "provider": provider, "model": model,
              "error_class": last["error_class"], "http_status": last["http_status"],
              "attempts": attempt, "detail": last["detail"], "log_path": log_path}
    if os.path.exists(raw_path):
        failed["raw_path"] = raw_path
    emit(failed, 1)


def cli():
    """Entry point: main() plus the last-resort envelope.

    The "exactly one JSON envelope" contract must hold even when something
    unforeseen goes wrong; a bare traceback gives the calling agent nothing to
    parse and looks indistinguishable from a hang. Extracted from __main__ so the
    catch-all is reachable from the tests.
    """
    try:
        main()
    except SystemExit:
        raise
    except BaseException as e:  # noqa: BLE001 - deliberate catch-all
        emit({"status": "failed", "error_class": "internal",
              "detail": "%s: %s" % (type(e).__name__, e)}, 1)


if __name__ == "__main__":
    cli()
