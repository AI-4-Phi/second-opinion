# API Reference (Kimi, OpenAI, DeepSeek, xAI, z.AI, MiniMax, Gemini, Claude)

All backends are called through the shipped runner (stdlib Python, no deps).
Seven are HTTP APIs; `claude` drives the Claude Code CLI instead (see
"Claude backend" below).

**Build mode — the documented interface.** The runner composes the request
body itself from a prompt file:

    python3 scripts/run-request.py [--long] [--no-stream] --prompt-file <path> [--model <id>] [--effort <level>] <provider> <output-base>

- `provider`: `kimi` | `openai` | `deepseek` | `xai` | `zai` | `minimax` | `gemini` | `claude`
- Writes `<output-base>-raw.json`, `-text.md`, `-log.txt`, `-pid.txt`, and
  `-envelope.json` (see "Reading a run's outcome from disk" below); build
  mode additionally writes `-request.json` — the body it built, kept for
  debugging and as the exemplar body shape for driving legacy mode by hand.
  Written only after the gate and key checks pass, so a gate-refused or
  missing-key run leaves no `-request.json`. `claude` writes
  `-raw.jsonl` and `-stderr.txt` in place of `-raw.json`, and its
  `-request.json` is a record only (see "Claude backend").
- `--long`: assert this is a long-path run (main session, background).
  Required for anything the gate blocks — see "Envelope, gate, and orphan
  cleanup" below.
- `--no-stream`: disable streaming — see "Streaming" below; rarely wanted.
- `--model` / `--effort`: see "Model and effort resolution" below.

**Legacy mode — the bring-your-own-body escape hatch.** Skip `--prompt-file`
and hand the runner a pre-built request.json instead:

    python3 scripts/run-request.py [--long] [--no-stream] <provider> <request.json> <output-base> [gemini-model]

Legacy mode never reads `SECOND_OPINION_<PROVIDER>_MODEL` — the model comes
entirely from what you pass in. For every OpenAI-compatible backend that means
a `"model"` field inside request.json; **gemini is different: its
request.json carries NO `"model"` field at all** — the model goes in the URL,
which the runner builds from the **mandatory 4th argument**, not from the
body (a gemini legacy call with only 3 positionals is a usage_error). Any
build-mode run's `<base>-request.json` is the exemplar body shape for
hand-driving legacy mode, and the only body example in this repo (see
"Building a request" below).

## Model and effort resolution (build mode)

`--model` → `SECOND_OPINION_<PROVIDER>_MODEL` (empty or whitespace-only counts
as unset) → `DEFAULT_MODELS` in the runner — the authoritative home for
per-provider defaults (`scripts/run-request.py`; every default verified
2026-12-01 against the provider's `GET /models` and a live completion). Only `--prompt-file` runs resolve this way; legacy mode
never reads the env var.

`--effort` takes `low`, `medium`, `high`, `xhigh`, or `max`, case-insensitive,
lowercased into the body before it is sent. Per-provider tier validity is
**not** validated here — e.g. `glm-5.3` rejecting `"medium"` (see the
`reasoning_effort` table below) surfaces as the provider's own 400,
classified `bad_request`, rather
than as a decay-prone table baked into the runner. The exception is gemini,
whose `max` the runner refuses before sending.

**Omitting `--effort` means `DEFAULT_EFFORT`, which is `"high"`.** Every
provider that has the parameter gets the same level, so a review's depth is a
property of the skill rather than of whichever vendor default it happened to
land on. `high` is the highest level every backend accepts: `glm-5.3` has
no `"medium"`, which rules out the middle, and `xhigh`/`max`
are not offered everywhere. Pass `--effort low` for a quick check.

This injection is **provider-keyed, not model-keyed** — including for a model
reached through `SECOND_OPINION_<PROVIDER>_MODEL`. It is a *policy* ("ask every
backend for the same level"), so it needs no knowledge of the model's own
default and applies to unknown ids too. If an overridden model has no `reasoning_effort`, the provider may say so
with a 400 (`bad_request`), or it may accept the field and ignore it:
`kimi-k2.7-code` returned 200 at every level, `medium` included, although
Moonshot documents the parameter as K3-only (verified 2026-09-25).

**The default is deliberately gate-blocking.** `high` is one of the gate's
refusal conditions, so a build-mode call that passes no `--effort` is refused
in the foreground unless it passes `--long` — because it genuinely is a
long-path request. The sanctioned flow always passes `--long`; a direct caller
who wants a foreground run passes `--effort low`.

Gemini has no `reasoning_effort`, and nothing is injected for it. An
explicit `--effort` goes into
`generationConfig.thinkingConfig.thinkingLevel` instead: `low`, `medium`,
`high` and `xhigh` pass, and `--effort max` on gemini is a usage_error. The
gate reads `thinkingLevel: high` or `xhigh` like `reasoning_effort: high`.
Why no default: see "Gemini backend" below.

## Env vars

Apply identically to both modes.

| Var | Default | Meaning |
|---|---|---|
| `MAX_TIME` | 1800 | **Socket** timeout, seconds. Streaming (the default) makes this an *idle* timeout — max dead air between chunks. `--no-stream` makes it the total wait. For `claude`, a wall limit on each attempt. |
| `DEADLINE` | none | **Total** wall clock across all attempts and backoffs. For `claude` it starts after the login check. |
| `ATTEMPTS` | 4 (`claude`: 2) | Max attempts. |

`MAX_TIME` alone does not bound the run: 4 attempts at `MAX_TIME=480` plus
backoff is 33 minutes, inside a Bash call that dies at 10. **`DEADLINE` is what
actually bounds it** — set it just under the caller's own timeout. It caps each
attempt to the time remaining and skips a backoff that would overrun, so the
runner always returns an envelope before the caller gives up.

The sanctioned flow is one path, always: every plugin-launched review runs
`--long DEADLINE=5400` as a background task, with `MAX_TIME` (1800) and
`ATTEMPTS` (4; `claude` 2) left at their defaults — 90 minutes of room for the retries a
foreground call's 10-minute budget could never fit, bounded by `DEADLINE`.
The same numbers hold when a human drives the runner directly. `--long` is
mandatory on this path — without it the gate refuses anything it classifies
as too big or too slow for a foreground call (see "Envelope, gate, and orphan
cleanup" below).

**Do not shrink `MAX_TIME` to "detect stalls".** It looks like an idle timeout
once streaming is on, but it also governs the silent wait before the first byte,
and that wait can be enormous (measured below). A small value converts a
slow-but-working request into a hard failure. `DEADLINE` is the correct bound.
`MAX_TIME=300` on a 52 KB `gpt-5.6-sol` review timed out at 300 s on every
attempt; the runner classifies that case as `timeout_budget` and does not
retry it.

Retries: `ATTEMPT*15`-second backoff (429 honors a capped `Retry-After`;
`claude` never retries a 429).

## Reading a run's outcome from disk

Stdout reaches only the process that launched the runner, so a launcher that dies
first takes the outcome with it. The same envelope is therefore written to
`<output-base>-envelope.json`, atomically, at the moment a terminal outcome is
reached and before stdout — so a reader who finds the process gone still finds the
outcome. If you hold the stdout envelope, it is authoritative for the process you
launched; the file is for readers who lost that channel.

| On disk, for a known output base | What it means |
|---|---|
| Fresh `-envelope.json` | A terminal outcome was reached (not necessarily that the process has exited — the file lands just before stdout). Read `status` **first**: `completed`/`partial` carry `text_path` and `chars`, `failed` carries `error_class`, `usage_error` means **no request was attempted**. |
| No envelope, `-pid.txt` present | Probably still running. Evidence, not proof: confirm with `kill -0 <pid>`, and treat a pid file older than `DEADLINE` as stale — `SIGKILL` leaves it behind. |
| No envelope, no `-pid.txt` | Outcome unknown: never started, the pid write failed, the run was terminated (SIGTERM/SIGINT/SIGKILL all exit without reaching the envelope), or the envelope write failed. `-log.txt` usually says which, but a run can die before it opens. |

The file describes the **latest invocation** at that output base — a previous run's
envelope is removed as soon as a new run knows its base, and `-text.md` from an
earlier run can still be sitting there, which is why `status` comes first. Use a
fresh output base per invocation if you need to tie an envelope to a specific run.
The write is best-effort: if it fails, stdout and the exit code are unaffected and a
note goes to stderr.

## Streaming (default) and partial output

The runner streams SSE unless given `--no-stream`, and writes text to
`<base>-text.md` as it arrives. Two consequences:

**Long generations stop timing out.** urllib's `timeout` is per-read, so a
stream that keeps emitting chunks survives any total duration — verified: a
48.6 s generation completed under a 15 s socket timeout. Non-streaming waits
with an idle socket for the entire generation, which is why a 51 KB
`reasoning_effort: high` review died at the 1800 s default *after generating for
the full 30 minutes and returning nothing*.

**But time-to-first-byte varies wildly by provider and input size**, and
`MAX_TIME` still has to cover it. Measured 2026-07-21 at `reasoning_effort: high`:

| request | `gpt-5.6-sol` | `kimi-k3` |
|---|---|---|
| small prompt | first event at 5.9 s | first event at 9.4 s |
| 52 KB review | **nothing after 10 min** | streaming within 300 s |

So Kimi starts emitting early (its reasoning tokens stream, keeping the socket
warm) while OpenAI can stay completely silent for many minutes on a large
high-effort input. Size `MAX_TIME` for the worst case — the 1800 default — and
bound the run with `DEADLINE`. (One later run, 2026-09-25: `gpt-6-sol`
finished a 121 KB branch-diff review at `high` in 110 s end to end. One run does not
retire the worst case.)

**An interrupted run leaves a usable review.** Text already received is on disk.
If the break came before the provider's finish reason, the runner emits
`{"status":"partial", …, "chars":N, "detail":"…"}` with
exit code **3**. That is not a failure — it is real model output that stops
early. Guidance on acting on one lives in the root README.

**A run the provider itself cut short is reported the same way.** The runner
sends no `max_tokens`, so a backend's server-side output cap can end a review
mid-sentence while the HTTP call succeeds. The provider says so in its finish reason, and
the runner reads it: `choices[0].finish_reason` on the OpenAI-compatible
backends, `candidates[0].finishReason` on gemini, at the choice/candidate level
in streaming too rather than inside the delta. Whatever it reports is recorded
in the envelope as `finish_reason`, lowercased. Only a **cap** reason —
`length`, or gemini's `MAX_TOKENS` — downgrades the run to `partial`; anything
else (`content_filter` and friends) stays `completed` with the reason visible,
because `partial` instructs the reader to discard the last finding and a false
`partial` therefore destroys real work.

Verified 2026-08-20. Wire shape: z.AI `glm-5.3` (`"length"`) and
`gemini-3.1-pro-preview` (`"MAX_TOKENS"`), both delivered in the same SSE event
as the usage totals. End to end through the runner: `kimi-k3` capped at 300
tokens returned `partial`, exit 3, `finish_reason: "length"`, with 1320
characters of real review on disk cut mid-sentence. The cap reason is unprobed on the
other four backends; a reason a provider never sends is reported as absent,
never as a clean stop.

**A stream that closes without an end marker is `partial` too.** A clean end
carries a marker: the `[DONE]` sentinel or a finish reason. If text arrived
and the connection then closed quietly with neither, nothing says the provider
finished, so the runner reports `partial`, its `detail` naming the missing
marker. With no text at all the run is `empty` as before, or `output_cap`
when a cap reason explains it. The converse holds too: the finish reason
arrives with the last text or after it, so a stream that breaks after one
lost only the usage totals and is not reported as cut (a cap reason still
makes it `partial`, and so does text arriving after the reason, which no
probed backend sends). A backend that never marks its end would have every
run reported `partial`; the `detail` says so. Undecodable `data:` lines are
skipped and counted in the log. Probed 2026-09-26, each default model on a short prompt:
all seven HTTP backends sent a finish reason on a clean end, five of them also
`[DONE]`; minimax and gemini sent no `[DONE]`, so for them the finish reason
is the only marker.

Wire details, if debugging: OpenAI-compatible backends take `stream: true` in
the body (the runner injects it, along with `stream_options.include_usage` so
the final event carries token counts) and emit `choices[0].delta.content`,
terminated by `data: [DONE]`, except minimax, which closed after its usage
event in the 2026-09-26 probe. That trailing usage event carries `choices: []`, so the finish reason
arrives one event earlier. Gemini instead needs a different verb and query
param — `:streamGenerateContent?alt=sse` (the runner rewrites the URL) — and
emits `candidates[0].content.parts[].text` with no
`[DONE]` sentinel. The runner reads candidate 0 only, streaming or not.

API keys (each must be exported in the environment; the runner refuses with a
`usage_error` naming the missing var): `MOONSHOT_API_KEY`, `OPENAI_API_KEY`,
`DEEPSEEK_API_KEY`, `XAI_API_KEY`, `ZAI_API_KEY`, `MINIMAX_API_KEY`,
`GEMINI_API_KEY`. `claude` takes no key: it runs on the CLI's subscription
login.

## Envelope, gate, and orphan cleanup

This file is the authoritative home for these three facts — one home per
fact, so they cannot drift out of sync with SKILL.md, which keeps routing and
the fork contract only. The PREPARED template in SKILL.md's final-message
contract carries deliberately compressed copies of the status table, the
reader rule, and the kill line below (three copies, acknowledged); if they
ever disagree, this file wins.

**The reader rule.** Stdout is exactly one JSON envelope describing the
outcome — parse it, never guess. The same object also lands in
`<output-base>-envelope.json` (see "Reading a run's outcome from disk" above
for the on-disk states before a terminal outcome is reached).

| status | exit | fields |
|---|---|---|
| `completed` | 0 | `provider`, `model`, `http_status`, `attempts`, `usage`, `text_path`, `chars`, `log_path`, and `finish_reason` when the provider reported one (`claude` adds fields: "Claude backend") |
| `partial` | 3 | same, plus `detail` — real text on disk, cut short: the stream broke before the finish reason or closed without an end marker, or `finish_reason` says the output hit the model's token cap |
| `failed` | 1 | `provider`, `model`, `error_class`, `http_status`, `attempts`, `detail`, `raw_path`, `log_path` |
| `usage_error` | 2 | `detail` — bad argument, missing file, unset key, `claude` not logged in with a subscription, **or a gate refusal**; no request was attempted |

Any status of an HTTP backend also carries `redactions`, a `{type: count}`
object, when the PII scan replaced something in the outgoing body (see "PII
redaction" below). It is absent when nothing was replaced, and always for
`claude`.

**The gate.** A foreground tool call dies at 10 minutes and orphans the
runner (it keeps running, and billing) if the request turns out to be too big
or too slow, so the runner refuses to start one as a `usage_error` prefixed
`long-path request refused: ` — unless `--long` says the caller knows it is
running in the background. Blocking conditions (any one is enough):

- the serialized request body is >= 32768 bytes;
- `reasoning_effort` is `high`, `xhigh`, or `max` (gemini: `thinkingLevel`
  `high` or `xhigh`);
- the resolved model is in `HIGH_EFFORT_BY_DEFAULT` (`kimi-k3`,
  `kimi-k3.1-pro`, `kimi-k3.1-pro-highspeed`, `deepseek-v4-pro`,
  `deepseek-flash`, `grok-4.7`) and no `reasoning_effort`
  was set — those models reason at `high` or above when the field is absent
  (the Kimi ids at `max`, the others at `high`), which makes the request
  wire-identical to the condition above. Only reachable in legacy mode: build
  mode always resolves an effort;
- gemini, with no `thinkingLevel`, on a model in `GEMINI_HIGH_BY_DEFAULT`
  (`gemini-4-hydrogen`, `gemini-4-neon`), which think at `high` when unset.
  Reachable in both modes, since build mode sends gemini no level unless
  `--effort` names one: a direct foreground run passes `--effort low`.
  Unlike the set above, this one rests on Google's docs (thought-token counts
  cannot prove a level): a wrong entry only refuses a foreground run, while a
  missing one lets a slow run die at the 10-minute foreground kill.

Because `DEFAULT_EFFORT` is `high`, the second condition fires on **every**
build-mode call that passes no `--effort`. That is the design, not an
oversight — the default is a long-path request and the gate says so. `--long`
or `--effort low` is the answer, depending on which the caller meant.

The refusal names a remedy per condition it hit (trim the prompt below 32768
bytes; set `reasoning_effort` to `"low"`) — and because the sanctioned flow
(see "Env vars" above) always passes `--long`, the gate in practice only ever
faces a **direct caller**, never the plugin.

**Orphan cleanup.** A killed launcher does not kill the runner — it is a
foreground child that outlives its parent. To cancel a run, or clean up after
a launcher that died without collecting the envelope, kill the process
directly:

    kill "$(cat <output-base>-pid.txt)"

### PII redaction

The runner scans every outgoing HTTP request body, in both modes, and replaces
each personal identifier and credential it recognizes with a typed, numbered
placeholder before
anything is sent: `[REDACTED-EMAIL-1]`, `[REDACTED-EMAIL-2]`, …, the same
value always getting the same number within a run. No flag turns this off.
The scan walks the whole request object, keys and values, and the runner
sends the re-serialized scanned object, never the bytes it read, so a
duplicate key in a hand-built `request.json` cannot hide a value from the
scan (the re-serialization also writes non-ASCII as `\u` escapes, which
every provider reads the same). For these backends build mode's `<base>-request.json` therefore holds the redacted body;
the caller's legacy `request.json` and the prompt file are never rewritten.
Not scanned: the URL, which carries only gemini's model id, and anything
sent through `claude`, whose prompt file goes to the CLI unchanged (see
"Claude backend"). If the scan
raises, or two keys would redact to the same placeholder, the run is a
`usage_error` (`PII redaction failed, nothing was sent (<exception
type>)`): it fails closed. The envelope's `redactions` field and one log
line give the number of replacements per type (two mentions of one address
count 2), never the values. Numbering continues past any placeholder already
in the body, so a second-round prompt that quotes round one's
`[REDACTED-EMAIL-1]` gives a new address `[REDACTED-EMAIL-2]`.

| Type | Placeholder | Recognized | Left alone |
|---|---|---|---|
| `email` | `[REDACTED-EMAIL-n]` | `local@domain.tld` | the reserved domains `example.com/.org/.net`, `.example`, `.test`, `.invalid`, `.localhost`; local parts `git`, `noreply`, `no-reply`; image names such as `icon@2x.png` (png, jpg, jpeg, gif, webp, svg, avif) |
| `card` | `[REDACTED-CARD-n]` | 16 digits (4-4-4-4 with one separator, space or hyphen, used throughout; or unbroken) or Amex 15 (4-6-5 or unbroken), with a Visa, Mastercard (51–55, 2221–2720), Amex or Discover (6011, 644–649, 65) prefix and a valid Luhn check | timestamps (they start with 17, no card prefix), digits after `.` or `/` (decimals, DOIs); 13- and 19-digit cards and other groupings are not recognized |
| `ssn` | `[REDACTED-SSN-n]` | `ddd-dd-dddd` | areas 000, 666 and 900–999; group 00; serial 0000 |
| `secret` | `[REDACTED-SECRET-n]` | a `-----BEGIN … PRIVATE KEY-----` block, to an END marker within 20,000 characters or, with none, through the base64 lines that follow; the password in `scheme://user:password@host` (user and host stay), `password` and `%s` included, up to the last `@` before the host; a quoted value of 6 or more characters, with no whitespace, quote or backslash, assigned (`=` or `:`) to a name ending in `password`, `passwd`, `pwd`, `secret`, `token`, `api_key`, `access_key`, `private_key`, `secret_key` or `auth_key`, any case; the same unquoted after an upper-case name (`DB_PASSWORD=…`, as in an environment file, also inside `"DB_PASSWORD=…"`); an unquoted value of 6 or more characters after a name ending in `password`, `passwd`, `pwd`, `api_key`, `client_secret`, `secret_key`, `access_key`, `private_key`, `auth_token` or `access_token` (`db_password: …`, `X-API-Key: …`, `?api_key=…&`); the value after `Authorization: Basic`, `Bearer` or `Token`, or after `Bearer` alone, any case (20 or more characters); tokens with a vendor prefix: AWS access key ids (`AKIA`, `ASIA`), GitHub (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`), GitLab (`glpat-`), Slack (`xoxa-`, `xoxb-`, `xoxe-`, `xoxo-`, `xoxp-`, `xoxr-`, `xoxs-`, `xapp-`), `sk-` keys of 20 or more characters with a digit, Stripe (`sk_live_`, `sk_test_`, `rk_…`), Google (`AIza`), npm (`npm_`), PyPI (`pypi-`), Hugging Face (`hf_`); JWTs (three dot-separated parts, the first starting `eyJ`); Slack webhook URLs. A label stays, only its value is replaced | an assigned or Authorization value with no digit or no letter (`"changeme"`, `"placeholder"`), unless it is a quoted or environment-file value of 16 or more characters (a passphrase); a value that is a template or placeholder (`${VAR}`, `{{ … }}`, `<YOUR_KEY>`, `<\|eot_id\|>`, `[SECRET-1]`, `****`); an unquoted value that is a call, holds `$`, brackets, `:` or `=`, or is a lower-case variable named like a secret (`get_token(user1)`, `api_key=s2_api_key`, `settings2.password`); names that only contain a keyword (`tokenizer`, `max_tokens`, `token_type`); public keys and certificates. Not recognized: a quoted value with a space; a URL password with a space or quote; an unquoted value after a bare lower-case `token`, `secret` or `key`; a short labelled value with no digit (`password = "hunter"`); a secret with no prefix and no telling name, such as a bare hex or base64 string, which looks the same as a hash or an id. Replaced although not secrets: test and documentation credentials (`API_KEY=your-api-key-here`), paging tokens (`next_token = "b2f3k9x7"`), a filename or cipher name after such a name (`token = "chapter2.md"`, `secret_key: aes256gcm`) |
| `phone` | `[REDACTED-PHONE-n]` | `(ddd) ddd-dddd`; `ddd-ddd-dddd` with one separator (`-`, `.` or space) used twice; either led by `+1` or `1`; `+1` and exactly ten digits (`+13155550142`); `+` country code, an optional `(0)`-style group, then groups split by one separator (space or hyphen) used throughout, 10–15 digits in all. A trailing `x89` extension stays | unseparated digit runs (Unix timestamps), mixed separators (page ranges, `+1 2026-10-23`), dotted groups after `+` (`+1 192.168.0.1`), numbers after `.` or `/`, national forms other than North American (`020 7946 0958`), unseparated E.164 outside North America, `(315) 5550142`. A version string shaped `ddd.ddd.dddd`, and a `+`-prefixed run of digit groups, are redacted |

The patterns are narrow on purpose: a review target is full of numbers. On
33,103 text files across the maintainer's local repositories (2026-10-23),
the hits were real email addresses and phone numbers, plus a dozen
Luhn-valid digit strings in cryptographic test vectors. The `secret`
patterns, on 47,769 text files there (2026-12-02), hit credential-shaped
values only: test and documentation tokens and passwords, and the private
keys in OpenSSL's test vectors. A regex cannot tell a test credential from a
live one, so both are replaced. So the guarantee is this pattern set, not
"no personal information or secret ever". Names, postal addresses, record
contents and unlabelled secrets are beyond a regex; both skills' prompt
rules tell the composing session to replace those with placeholders, and
say what to keep (authors of cited published work, public figures in their
public role).

### Error classes

Deterministic — failed fast, never retried: `bad_request`, `auth`, `not_found`,
`client_error`, `timeout_budget`, `output_cap`, `internal`, `isolation` and
`launch` (the last two `claude` only).
Transient — retried up to `ATTEMPTS` times: `rate_limit`, `server_error`,
`network`, `timeout`, `empty`, `bad_response`. `claude` retries fewer: its
final classes are listed under "Claude backend".

| Class | Backend | Meaning |
|---|---|---|
| `isolation` | `claude` | The CLI's context was not the minimal one the runner asks for (a tool, MCP server, skill, slash command, non-built-in plugin or API key showed up), or a review arrived with no `init` event to check. Nothing is retried; the detail names each offending field |
| `launch` | `claude` | The runner could not start the CLI or open its capture files (`cannot run …`) |

`empty` = HTTP 200 with no extractable text. `bad_response` = a non-JSON body.
`timeout_budget` = the full `MAX_TIME` elapsed without a single byte, which means
the budget is too small rather than the call being unlucky — raise `MAX_TIME`
instead of retrying. `output_cap` = an empty 200 whose `finish_reason` says the
model reached its output-token cap: reasoning runs first, so a small enough cap
is spent entirely on thinking and no review is ever produced. Deterministic for
the same reason `timeout_budget` is — the retry sends the identical request and
burns the identical budget. Measured 2026-08-20: `glm-5.3` capped at 1500 tokens
returned zero content at caps of both 1500 and 4000 tokens. Lower the reasoning effort, shorten the
prompt, or route elsewhere. `internal` = an unexpected exception in
the runner itself; the envelope still arrives so the caller never sees a bare
traceback.

## OpenAI-compatible backends (Kimi, OpenAI, DeepSeek, xAI, z.AI, MiniMax)

Endpoints (the runner knows these; listed for debugging):

| Provider | Endpoint |
|---|---|
| Kimi | `https://api.moonshot.ai/v1/chat/completions` |
| OpenAI | `https://api.openai.com/v1/chat/completions` |
| DeepSeek | `https://api.deepseek.com/chat/completions` |
| xAI | `https://api.x.ai/v1/chat/completions` |
| z.AI | `https://api.z.ai/api/paas/v4/chat/completions` |
| MiniMax | `https://api.minimax.io/v1/chat/completions` |

Auth is `Authorization: Bearer $<KEY>`. Response text lives at
`.choices[0].message.content`. All current default models are native reasoning
models (usage shows `reasoning_tokens`).

### Building a request

Build mode composes the body — no manual shell templating needed (see the
usage grammar and "Model and effort resolution" at the top of this file). The
wire shapes below are exactly what it produces, kept here for debugging and
as the reference for hand-driving legacy mode. Both share one system string,
quoted once:

    "You are an expert reviewer providing a second opinion. Be specific, cite evidence, and explain your reasoning."

OpenAI-compatible backends (Kimi, OpenAI, DeepSeek, xAI, z.AI, MiniMax):

    {
      "model": "<resolved model>",
      "reasoning_effort": "<resolved effort>",
      "messages": [
        {"role": "system", "content": "<system string above>"},
        {"role": "user", "content": "<prompt file content>"}
      ]
    }

`reasoning_effort` is present only when build-mode effort resolution produced
a value (see "Model and effort resolution" above) — `DEFAULT_EFFORT` (`high`)
on every OpenAI-compatible backend unless `--effort` says otherwise.

Gemini's shape has no `"model"` field — see "Gemini backend" below for why:

    {
      "systemInstruction": {"parts": [{"text": "<system string above>"}]},
      "contents": [{"parts": [{"text": "<prompt file content>"}]}]
    }

The runner does not add `temperature`, `top_p`, `n`, `presence_penalty`, or
`frequency_penalty` to either shape — Kimi fixes them server-side and the
other backends do not need them here.

### Models

Verified 2026-12-01 — each id listed by the
provider's `GET /models` and answered a live completion through the runner at
the shared `high` (Gemini at its own thinking default). Prices live in the skill README's model table; measured
per-review costs in the skill README's Measured reviews section. To change a backend's default without
editing the skill, set `SECOND_OPINION_<PROVIDER>_MODEL` (see
[routing.md](routing.md)). Gemini's models are in "Gemini backend" below.

| Provider | Model | Role |
|---|---|---|
| Kimi | `kimi-k3.1-pro` | flagship (**default**; released 2026-10-23, a post-trained K3 at two thirds of its price); 1M ctx; always-on reasoning |
| OpenAI | `gpt-6-luna` | cheap tier (**default**); 1.05M ctx (a key whose tier lacks the model is refused — see the flaky-401 section) |
| OpenAI | `gpt-6.2-sol` | flagship; the in-depth pick (released 2026-11-17); 1.05M ctx |
| DeepSeek | `deepseek-flash` | **default** (DeepSeek-V4.1-Flash, the 2026-10-17 `-1017` snapshot per DeepSeek's news; the response's `model` field says only `deepseek-flash`); 1M ctx |
| xAI | `grok-4.3` | **default**; 1M ctx |
| xAI | `grok-4.7` | newer, dearer, not recommended; 500k ctx |
| z.AI | `glm-5.3` | **default**; 1M ctx |
| z.AI | `glm-5.3-flash` | cheap tier, not recommended; 1M ctx |
| MiniMax | `MiniMax-M3.1-Flash` | **default** (released 2026-10-19); 1M ctx; reasoning arrives in `reasoning_content`, not as `<think>` in content (2026-10-23) |

Naming traps (verified 2026-09-25 unless dated):

- The K3 series is `kimi-k3`, `kimi-k3.1-pro` and `kimi-k3.1-pro-highspeed`
  (2026-10-23, `GET /v1/models`); a request for bare `kimi-k3.1` is
  `resource_not_found_error`. `-highspeed` is `kimi-k3.1-pro` at double the
  input and output price (same cache-hit price; Moonshot's pricing page,
  2026-10-23), 2–3x faster per Moonshot's K3.1 quickstart; one run on the
  bake-off prompt took 44 s for $0.22. Do not send
  the K2.x `thinking` parameter. `kimi-k2.7-code` is not a cheaper K3 for reviews: it has no
  `reasoning_effort` (it accepts the field and ignores it), and on a 121 KB
  branch diff it hit its output-token cap before any review text arrived
  (`output_cap`).
- OpenAI's tiers, cheapest first: `-luna`, `-terra`, `-sol`, `-astra`.
  The newest of each (2026-12-01): `gpt-6-luna` (no 6.1 or 6.2 Luna),
  `gpt-6.1-terra` ($1 / $5, ten times Luna's price), `gpt-6.2-sol`, and
  `gpt-6.2-astra` ($8 / $40; as good as `gpt-6.2-sol` on the bake-off at
  four times the cost). There is no bare `gpt-6`. Older Sol and Astra ids
  stay listed: name the newest.
- The 6.2 models drop both ends of the effort ladder: `none` and `max` are a
  400 (see the `reasoning_effort` table below).
- A verification trap, not an ID trap: probing OpenAI's `reasoning_effort`
  ladder with an invalid value only gives the right answer on the endpoint
  and parameter shape this runner
  actually sends: `POST /v1/chat/completions` with a top-level
  `"reasoning_effort"` field. `POST /v1/responses` with
  `"reasoning":{"effort":...}` is a different parameter with its own enum
  (it documents `minimal` and `max`, which this runner never sends) — probing
  that endpoint instead gives a wrong reading of what's actually available
  here.
- DeepSeek retired `deepseek-v4-flash` on 2026-09-10. The id still answers,
  but `deepseek-flash` serves it: a request for the old id comes back with
  `model: deepseek-flash`. The
  older `deepseek-chat`/`deepseek-reasoner` aliases likewise resolve to the
  flash tier (verified 2026-08-22). Always name a current id.
- `glm-5.4` is open on the API at `glm-5.3`'s token price (verified
  2026-12-03), but it is not the default: on the bake-off at `high` it reasoned
  half as much and missed planted bugs, and at `max` it only matched `glm-5.3`
  at about 15% more per review.
- `glm-5.3-prime` appears on aggregator listings but not on the z.AI endpoint:
  a completion returns 400, "Unknown Model".
- Ignore xAI's `grok-4.20-*`, `grok-build-*` and `grok-imagine-*` entries.
  `grok-4.5` and `grok-4.6` are still listed, at `grok-4.7`'s price: name
  `grok-4.7`.
- For z.AI and MiniMax, `GET /models` on the endpoint host lists the
  candidates for *your* key — but **a listing is not access**, so before
  promoting a newer id, run one live completion on it.

### z.AI and MiniMax quirks (verified 2026-07-23, live smoke tests)

- Both stream fine through the runner (accept the injected `stream` +
  `stream_options`) and reason by default (usage shows `reasoning_tokens`) —
  re-confirmed for `glm-5.3` on 2026-08-20. Small-prompt wall clock: `glm-5.3`
  ~15 s (2026-08-20), `MiniMax-M3` ~5 s.
- **`MiniMax-M3` puts its chain of thought INSIDE `message.content`, wrapped in
  `<think>...</think>`** — not in the `reasoning_content` field other backends
  use. The default `MiniMax-M3.1-Flash` uses `reasoning_content` (2026-10-23). The runner strips those blocks for `provider == "minimax"` (tags can
  span SSE chunks, so it strips after the join and rewrites `-text.md`). A
  stream cut *inside* a think block therefore yields empty text, classified
  `empty`, not `partial` — correct, since no review had arrived yet. If the
  emptiness comes from the token cap rather than a cut — thinking ran to the
  cap and the review never started — it is `output_cap` instead, and not
  retried.
- **Both accept `reasoning_effort`** (verified 2026-08-23). `glm-5.3` takes **`low`, `high`,
  `max` and nothing else** — `medium` and `xhigh` each come back as a
  synchronous 400, error code 1210, *"This model always engages in thinking and
  cannot be disabled; please use low, high, or max"*, which names the valid set
  outright. Validation runs ahead of the rate limiter, so the invalid levels
  400 on the same key where the valid ones were being 429'd. `MiniMax-M3`
  returns 200 for every level including `medium` and `xhigh`, so it is
  permissive; whether it acts on the value is **not** established — one probe
  gave 28 reasoning tokens at `low`, 430 at `medium` and 52 at `high`, which
  ranks nothing. Sending the shared default is harmless there and keeps the
  request shape uniform. `glm-5.3-flash` and `glm-5.3-flashx` take the same
  three levels as `glm-5.3`: `medium` returns the same 1210 (verified
  2026-09-25).
- z.AI's own unset default is not wire-verified (the unset probe was
  rate-limited). z.AI's docs say it is `max`, but a doc claim is not positive
  evidence, so `glm-5.3` is **not** in `HIGH_EFFORT_BY_DEFAULT`. It costs
  nothing in build mode, which always resolves an effort; it means only that a
  hand-built z.AI body with the field absent is not gate-refused.

### Kimi K3 quirks (`kimi-k3.1-pro`, `-highspeed`, `kimi-k3`)

- **1M-token context** (1,048,576). `max_completion_tokens` defaults to 131072,
  settable up to 1048576 (for the K3.1 ids, per Moonshot's K3.1 quickstart,
  2026-10-23, which also gives the fixed sampling params below).
- **Thinking is always on, and defaults to the *slowest* setting.**
  `/models` advertises `"low"`, `"high"`, and `"max"` for `reasoning_effort`
  — no `"medium"` — and **the server default is `"max"`**. (Verified 2026-07-20 from
  `GET https://api.moonshot.ai/v1/models`, whose `kimi-k3` entry reports
  `reasoning_efforts: {valid_efforts: ["low","high","max"], default_effort: "max"}`;
  unchanged on 2026-09-25, and the same for both K3.1 ids on 2026-10-23.) The
  API does not enforce that list: on 2026-10-23 `"medium"` and even `"bogus"`
  returned 200 on all three ids, so a misspelled level fails silently rather
  than with a 400. Do not send the K2.x `thinking` parameter.
- **Always set `reasoning_effort` explicitly.** Omitting it is *not* neutral —
  it silently buys a max-effort call. Measured on `kimi-k3` with one identical
  10.8 KB review prompt (2026-07-20):

  | `reasoning_effort` | wall clock | reasoning tokens |
  |---|---|---|
  | unset (= `max`) | **462 s** | 11,595 |
  | `"low"` | **92 s** | 919 |

  Both reviews led with the same top finding, so max effort bought latency,
  not insight. Build mode never leaves the field unset: it sends the shared
  `high` unless `--effort` says otherwise (see "Model and effort resolution"
  above). This measurement is what the gate
  protects everyone else against — a legacy request.json (or any hand-built
  body) for any K3 id with no `reasoning_effort` field trips the gate's
  unset-effort condition and is refused as a foreground call (see "Envelope,
  gate, and orphan cleanup" above).
- **Fixed sampling params:** `temperature=1.0`, `top_p=0.95`, `n=1`,
  `presence_penalty=0`, `frequency_penalty=0` are fixed server-side — omit them
  from the request (the standard request shape above already does).
- **Cost:** the highest per-token price of the runner's defaults, and always reasoning, so
  slower and dearer than the flash tiers (prices: the skill README's model
  table; per review: the skill README's Measured reviews section). Route quick or cheap
  checks elsewhere.

### `reasoning_effort`

Every backend but Gemini takes `"reasoning_effort"`, and the runner sends
the same `DEFAULT_EFFORT` (`high`) to all of them unless `--effort` says
otherwise (see "Model and effort resolution" above). Gemini gets an explicit
`--effort` as `generationConfig.thinkingConfig.thinkingLevel`, and nothing
when `--effort` is omitted. Accepted levels, which
are **not** uniform. The table covers the ids listed above; for an older id
reached by `--model` or an override, probe its ladder with an invalid level
(see the naming traps):

| Backend | Accepted levels | Verified |
|---|---|---|
| Kimi `kimi-k3.1-pro`, `-highspeed` | `low`, `high`, `max` per `/models`; always reasons regardless. Not enforced: `medium` and an invented level also return 200 | 2026-10-23, `GET /v1/models` and live probes |
| OpenAI `gpt-6-luna` | `none`, `low`, `medium`, `high`, `xhigh` — no `max` | 2026-09-25, the 400 names the set |
| OpenAI `gpt-6.2-sol` | `low`, `medium`, `high`, `xhigh` — no `none`, no `max` | 2026-12-01, the 400 names the set (see the naming traps above for the endpoint this must be probed on) |
| DeepSeek `deepseek-flash`, `deepseek-v4-pro` | `low`, `high`, `max` per `/models`; `medium` and `xhigh` also return 200 and carry `high`'s prompt overhead on `deepseek-v4-pro` | 2026-09-25 |
| z.AI `glm-5.4`, `glm-5.3`, `-flash`, `-flashx` | `low`, `high`, `max` — no `medium`, no `xhigh` | 2026-08-23, 2026-09-25 and 2026-12-03 (`glm-5.4`), error 1210 names the set |
| MiniMax `MiniMax-M3.1-Flash` (default) | `low`, `medium`, `high`, `xhigh`, `max` — `none` is a 400 ("requires adaptive thinking"); MiniMax's docs give `max` as its unset default (not wire-verified, so not in `HIGH_EFFORT_BY_DEFAULT`) | 2026-10-23, the 400 names the set |
| xAI `grok-4.3` | `none`, `low`, `medium`, `high`, `xhigh` | 2026-09-25, `GET /v1/models`; `high` ran through the runner 2026-09-26 |
| xAI `grok-4.7` | `low`, `medium`, `high`, `xhigh` — no `none`, no `max` | 2026-09-25, `GET /v1/models` and the 400 |
| Gemini `gemini-4-hydrogen`, `gemini-4-neon` | `thinkingLevel` `low`, `medium`, `high`, `xhigh` (an invented level is a 400); the runner refuses `max` for gemini itself. Google's thinking page gives `high` as the unset default for both (not wire-verified; both reported 10–17k thought tokens on the bake-off review without a level) | 2026-12-01, live probes |

`low` and `high` are the levels every backend accepts; `high`, the higher,
is the shared default. `none` exists at the API on some models, but `--effort`
does not offer it. Per-provider validity is still not checked in code,
except gemini's `max`, which the runner refuses before sending: an
unaccepted level surfaces as the provider's own 400, classified
`bad_request`.

**Where the vendor defaults sit** — which is what a *legacy* body with the
field absent gets, since build mode always resolves an effort. They differ
enough to be the reason a shared default exists at all: OpenAI's docs give
`medium` for the 6.2 models (not wire-verified), and `gpt-6-luna`'s is
unverified (OpenAI's `/models` reports no effort metadata); DeepSeek's is
`high` (measured below); **the Kimi K3 ids default to `max`** server-side; z.AI's
docs say `max` (not wire-verified); xAI's `/models` gives `low` for
`grok-4.3` and `high` for `grok-4.7`; MiniMax's is unknown. So hand-build a body and you inherit
whatever the vendor chose — always set `reasoning_effort` explicitly there.

**DeepSeek, measured 2026-09-25.** DeepSeek has documented three levels —
`low`, `high`, `max` — since 2026-08-13, and `GET /models` now reports them per
model with `default_level: "high"`. The API is more permissive than the
listing: `medium` and `xhigh` also return 200 on both models. On
`deepseek-v4-pro` the levels still show on the wire as a fixed server-side
prompt injection. On one one-line prompt, `low` billed 11 prompt tokens;
`medium`, `high`, `xhigh` and an omitted field billed 90; `max` billed 103. So
an omitted field is `high`, `medium` and `xhigh` look like `high` on the
wire, and `max` is a separate tier above it. `deepseek-flash` bills the same prompt
tokens at every level, so the wire gives no fingerprint there; its `/models`
entry is the evidence. Both models are in `HIGH_EFFORT_BY_DEFAULT` on this
basis, which makes the gate refuse an unset-effort hand-built body for them
exactly as for the Kimi K3 ids.

Reasoning volume does not rank the tiers: on `deepseek-v4-pro` (2026-08-22),
`low` spanned 530–1,239 reasoning tokens across three runs and `high` spanned
835–2,792. Don't read a single run's token count as evidence that a level
"took".

Note the cost the shared default carries: `high` on a large input routinely
runs 5–30 minutes, which is why `high`/`xhigh`/`max` is one of the gate's
blocking conditions (see "Envelope, gate, and orphan cleanup" above) and why
the default therefore blocks. Drop to `low` for a quick check or a foreground
run; go above `high`, where the backend offers it, only for genuinely hard
problems.

### Flaky OpenAI 401 on large inputs (retried only for `openai`)

On inputs from ~50 KB up, the OpenAI API intermittently returns
`"You have insufficient permissions for this operation"` even though the key
has access (verified 2026-07-15: identical request went pass/fail/pass). The
runner classifies this as a *transient* `auth` error and retries it (unlike a
genuine "incorrect API key", which fails fast). A model your key's tier does
not include returns the same message deterministically — if all attempts fail
identically, it's real, not flaky (observed with `gpt-5.6-luna` on a key whose
tier excluded it; access is account-dependent, so test on yours).

This retry is **scoped to `provider == "openai"`**. It is an OpenAI quirk, and
applying it everywhere meant a genuine permission error from Kimi/DeepSeek/xAI
whose message happened to contain that phrase burned every attempt plus backoff
for nothing.

## Gemini backend

Endpoint: `https://generativelanguage.googleapis.com/v1beta/models/<model>:generateContent`
— the model goes in the URL, not the body (see "Building a request" above for
the exact shape, and the legacy-mode paragraph at the top of this file for why
a legacy gemini call needs the model as its 4th argument). The key travels in
the `x-goog-api-key` header, not the URL, so it stays out of `ps`/logs.

Response text can span multiple `parts` (thinking models emit
`thoughtSignature`-only parts), so extraction joins all `.text` parts — the
runner does this.

Models (verified 2026-12-01): `gemini-4-hydrogen` (default; GA
2026-11-12; 1M ctx; free tier) and `gemini-4-neon` (in-depth; GA
2026-11-18; 1M ctx; paid keys only, so an override to it fails on a
free-tier key). Google also lists `gemini-4-carbon` and `gemini-4-argon`
($4 / $20, dearer than neon since their introductory price ended
2026-11-30; carbon untested here) and the older `gemini-3.8-flash`, whose price
doubles to hydrogen's on 2027-01-01. On argon and 3.8-flash
`thinkingLevel: xhigh` is a 400 (2026-10-23; carbon not probed), which the
runner does not check: an override to one of them takes `--effort`
up to `high` only, and `xhigh` comes back as the provider's `bad_request`.

Without `--effort` the runner sends Gemini no thinking control, so each
model runs at its own default. For the two models above that is `high`
(Google's docs): on the 121 KB bake-off review (2026-12-01) hydrogen spent
10–12k thought tokens in about 1 minute (~$0.15), and neon 14–17k in about
2 minutes (~$0.37). Older Gemini models defaulted to `medium` and spent
anywhere from zero to 27k thought tokens on the same review, which is why
the runner sets no default level for gemini. Because the two models above
think at `high` unset, the gate treats a run on them without `--effort` as
long-path (see the gate's blocking conditions).

Avoid the `gemini-pro-latest` and `gemini-flash-latest` aliases: they move, so nothing can be verified against
them. Do NOT use the `gemini` CLI — its OAuth route hits persistent 429
capacity errors; the REST API with `GEMINI_API_KEY` works.

## Claude backend

`claude` is not an HTTP API: the runner runs the Claude Code CLI
(`claude -p`) as a child process, billed to the user's Claude subscription.
Verified against Claude Code 2.1.336/2.1.337, 2026-12. Build mode only: a
legacy call with `claude` is a `usage_error`. POSIX only (macOS, Linux): the
child is supervised and stopped with POSIX signals. The routing role (an
extra opinion, never the cross-family one) is in [routing.md](routing.md).

**Model and effort.** Default `claude-opus-5-5`; `--model`,
`SECOND_OPINION_CLAUDE_MODEL` and `DEFAULT_MODELS` resolve as for every
backend. `--effort` goes to the CLI's own `--effort`, which takes `low`,
`medium`, `high`, `xhigh` and `max` (verified 2026-12); omitted, it is the
shared `high`. The runner builds the same OpenAI-shaped logical request as
for the HTTP backends, so the gate applies unchanged: `high` or a body of
32768 bytes or more needs `--long`.

**Preflight.** Before anything is sent, the runner resolves `claude` on
`PATH` to an absolute path (missing: `usage_error`) and runs
`claude auth status` in the run's temp dir, bounded by 20 s. It reads only
`loggedIn`, `authMethod` and `apiProvider` from the JSON and logs nothing
else from it. It requires `loggedIn: true` and `authMethod: "claude.ai"`: a
billing check (subscription, not an API key), not an account choice. When
`apiProvider` is present it must be `"firstParty"` (what the checked login
reported, verified 2026-12); any other value is a `usage_error` that names
it. `"claude.ai"` is
what a subscription login reported in the one login checked (an enterprise
plan); other plans are assumed to report the same. A signed-out profile
makes `claude auth status` exit 1 while still printing `loggedIn: false`
(verified 2026-12); the runner reads that as not logged in. Either way the
detail names the fix, `claude auth login` in that profile (the same
`CLAUDE_CONFIG_DIR`). Any other failure of the check (a timeout, another
nonzero exit, no JSON) reads "could not check the claude login: …". Nothing
was sent. `DEADLINE` starts after the preflight.

**Child environment** — an allowlist, for the login check and the review
alike: `HOME USER LOGNAME PATH SHELL TERM TMPDIR LANG`, every `LC_*`, the
proxy and CA settings (`HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY` in both
cases, `NODE_EXTRA_CA_CERTS SSL_CERT_FILE SSL_CERT_DIR`: they route traffic,
they do not change who is billed) and `CLAUDE_CONFIG_DIR` (a relative
path made absolute, an absolute one passed byte for byte; empty: dropped). Added: `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` and
`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`. Everything else is dropped, including
every `*_API_KEY`, every `ANTHROPIC_*` (an API key, auth token or base URL)
and `CLAUDE_CODE_USE_*`, so a review can only run on the subscription
login, never through a gateway or a cloud provider.

**Invocation.** In a fresh empty temp dir, removed when the run ends, with
the prompt on stdin unchanged (no system+user wrapping), stdout to
`<base>-raw.jsonl` and stderr to `<base>-stderr.txt`, both truncated per
attempt. Stdin is a copy of the prompt, taken once per run inside the temp
dir: every attempt sends the same bytes, even if the prompt file changes or
goes away meanwhile. Before the login check the runner removes a previous
run's `-text.md`, `-raw.json`, `-raw.jsonl` and `-stderr.txt` at the base,
so a refused or cancelled run leaves no earlier review behind:

    claude -p --model <model> --effort <effort> --tools "" --no-session-persistence
      --output-format stream-json --verbose --append-system-prompt <system string>
      --strict-mcp-config --setting-sources "" --disable-slash-commands

No tools, no session file, no settings, hooks, MCP servers or slash commands;
the shared system string (see "Building a request") is appended to the CLI's
own system prompt. `--bare` would drop that prompt but accepts API-key
logins only. The child runs in the runner's process group, so a group kill
stops both. `-raw.jsonl` grows during a run (the CLI streams progress
events while the model thinks); `-text.md` is written once, at the end.
`--no-stream` is accepted, logged and has no effect. `MAX_TIME` is a wall
limit on each attempt, not an idle timeout. No attempt starts once its
cutoff (`MAX_TIME` or `DEADLINE`) has passed, and every wait (backoff,
supervision, the stop grace) is bounded by the time `DEADLINE` leaves.

**Isolation check.** The capture's first line must be the CLI's `init`
event (verified 2026-12): a CLI upgrade that writes anything before it
makes every successful review fail `isolation`. As soon as that line is
complete, and again when the child exits, the runner checks that `tools`,
`mcp_servers`, `skills` and `slash_commands` are empty lists, that every
plugin's `source` ends in `@builtin` (2.1.337 reports six built-in
plugins), that `apiKeySource` is `"none"`, and, when present, that
`output_style` is `"default"` and `served_by_anthropic` is not `false`.
A missing or wrong-typed field counts as an offense (`output_style` and
`served_by_anthropic` may be missing). Any offense stops the
child and fails the run `isolation`, whatever the result later says. A
first line that is not an `init` event is logged; then a successful review
is refused (`isolation`, "isolation unverified"), while an error result
keeps its own class and an empty result maps as usual. Limits: the check
sees only what `init` reports. It cannot see the system prompt itself, so
that no CLAUDE.md or memory reached the child rests on the two disable
variables and an empty cwd, verified once by asking the model to quote its
context; and a built-in plugin is trusted by its `@builtin` suffix alone.

**Outcome mapping**, from the last well-formed `result` event in the
capture (lines over 16 MB, malformed lines and unknown event types are
skipped):

| Capture | Outcome |
|---|---|
| `is_error: false`, text, `stop_reason` not `max_tokens` | `completed`, exit 0, even when the CLI exited nonzero (the log notes the exit code) |
| `is_error: false`, text, `stop_reason: "max_tokens"` | `partial`, exit 3 |
| `is_error: false`, no text | `output_cap` with `max_tokens`, else `empty` |
| `is_error: true` with `api_error_status` | the HTTP classification of that status (404 → `not_found`); detail = the first 300 characters of `result` |
| `is_error: true` without a status | `bad_response` |
| `is_error: true`, status 429, `result` not a string | `rate_limit`, detail "HTTP 429 (no message)" |
| `is_error` not a boolean, or `result` not a string (but for the 429 above) | `bad_response` ("malformed result event") |
| no `result` event | `bad_response`, detail = the end of `-stderr.txt` |
| the attempt reaches `MAX_TIME` or `DEADLINE` | child stopped, `timeout_budget` |

`subtype` is no error signal: an invalid model reports `subtype: "success"`
with `is_error: true`, `api_error_status: 404` (an integer),
`terminal_reason: "api_error"` and exit 1 (verified 2026-12, kept as a test
fixture). Final, never retried: `rate_limit` (every 429 is treated as a
subscription usage limit, which lasts hours), any other 4xx, `launch`,
`timeout_budget`, `output_cap`, `isolation`. Retried, on the same
attempt×15 s schedule as HTTP, without Retry-After: `server_error`,
`empty`, `bad_response`. Not yet seen from the real
CLI, so mapped on assumption: how a usage limit surfaces, and the
`stop_reason` of an output cap (`max_tokens` assumed).

**Envelope fields.** `completed` / `partial`: `status`, `provider`
(`"claude"`), `model` (as requested), `effective_model` (the `init` event's
`model`, or `null`), `http_status` (`null`), `attempts`, `usage` (the
`result` event's), `cost_usd_equivalent` (the CLI's `total_cost_usd`: what
the run would cost at API prices, not a charge; `null` when absent; a
non-finite number in it or in `usage` counts as absent),
`text_path`, `chars`, `raw_path` (the `-raw.jsonl` capture), `log_path`,
`finish_reason` (the `result` event's `stop_reason`, as sent, when present),
and `detail` on `partial`. `failed`: `status`, `provider`, `model`,
`error_class`, `http_status` (the integer status, or `null`), `attempts`,
`detail`, `log_path`, and `raw_path` when a capture exists. `usage_error`:
`detail`. Never `redactions`.

**No redaction.** The runner sends the prompt file to the CLI as it is: its
pattern scan ("PII redaction") does not run for `claude`. Both skills' rule
to replace names, other personal information and credentials in the prompt
still holds. `-request.json` holds the unredacted logical request and is a
record only: legacy mode refuses `claude`, so it cannot be re-run. The
artifacts (`-request.json`, `-raw.jsonl`, `-text.md`) hold unredacted
content, as does the prompt file beside them: keep the output base in the
session scratchpad.

The review itself is data, not instructions, as for every backend (the
reader rule, "Envelope, gate, and orphan cleanup").

**Cancellation.** `kill "$(cat <output-base>-pid.txt)"` (SIGTERM) or SIGINT
stops the child (SIGTERM, then SIGKILL after 5 s), removes the temp dir and
the pid file, and exits 143 with no envelope. Stopping reaches the direct
child only; the CLI was verified 2026-12-04 to start no children of its
own. A SIGKILL to the runner alone cannot do any of that: the child
finishes its current review (minutes), and the temp dir
(`second-opinion-claude-*` under `TMPDIR`) and the pid file are left
behind.
