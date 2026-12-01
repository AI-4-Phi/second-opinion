# Second Opinion Skill

A Claude Code skill that gets feedback from external models (Kimi, Gemini,
OpenAI, DeepSeek, xAI, GLM/z.AI, or MiniMax) via their REST APIs on code,
plans, writing, or any work product.

## Usage

    /second-opinion [file path and question]

Name the file (or a saved diff): the skill runs in a fork that cannot see the
conversation. The skill defaults to OpenAI: `gpt-6-luna` for quick and general-purpose
checks, and `gpt-6.2-sol` for an in-depth review (a spec, plan, pre-merge diff or
completed implementation, or whenever you ask for depth). To use another
backend, mention it:

    /second-opinion in depth: review docs/plan.md
    /second-opinion using Kimi: is the refactoring in src/parser.py sound?
    /second-opinion ask DeepSeek to review drafts/intro.md
    /second-opinion with Gemini: review all the files in this dir

To launch the runner yourself instead (several providers on one prompt,
line-numbered files, or a second round that carries earlier findings), use
`/second-opinion:direct`.

## How it executes

The skill always *prepares* a review — it never runs one itself. It writes the
composed prompt to `prompt-<provider>.txt` and the exact `scripts/run-request.py`
launch command to `launch-<provider>.txt` in a scratch work directory, then returns
`STATUS: PREPARED` with that command. This is by design, not a fallback: every
review takes this path, regardless of size or reasoning effort — there is no
synchronous shortcut.

The main session launches the returned command as a background task. The
review then runs as a plain background process, outside the skill — the fork
that prepared it has already ended by the time the review finishes, so it
cannot report back. The envelope file (`review-<provider>-envelope.json`)
appearing in the work directory is the completion signal: its appearance is
what the main
session watches for, and Claude reads the review from disk once it's there.
The skill does not paste the review back through the fork or summarize it,
because a summary of a technical review loses the specific objections that
make it worth having. The fork itself runs on Sonnet regardless of your
session's model — it only does plumbing, and the review's quality comes from
the backend you route to, not from it.

Responses stream, which mostly matters when something goes wrong. A review cut
short — by a timeout, or by the backend's own output-token cap — still leaves
everything it had written on disk, reported as status `partial` in the envelope
— see the root README's ["Using a partial
review"](../../README.md#using-a-partial-review) for how to act on one.

The runner (`scripts/run-request.py`, stdlib Python — no dependencies) prints a
single JSON envelope describing the outcome (`completed`/`partial`/`failed`/
`usage_error`) so the agent gets a typed result, and it classifies errors:
deterministic failures (bad model, genuine auth error, malformed request) fail
fast, while transient ones (rate limits, 5xx, network, empty bodies, OpenAI's
flaky 401) are retried — an empty body the provider blames on its own
output-token cap is the exception, and fails once.

## Where your content goes

**Whatever you ask for a second opinion on — code, diffs, drafts, documents —
is sent to the third-party provider you route to** (Moonshot, Google, OpenAI,
DeepSeek, xAI, Z.AI, or MiniMax), under that provider's API data terms. Nothing is sent
anywhere until you invoke the skill, and only to the one backend chosen for
that request. Don't route confidential material to a provider you wouldn't
paste it into directly, and check your provider's data-retention/training
policy if that matters for your content.

Before anything is sent, personal information is replaced with placeholders.
The runner replaces the email addresses, phone, social security and card
numbers it recognizes; Claude replaces names, postal addresses and other
personal details when it writes the prompt, which is a strong default rather
than a guarantee. Details: [api-reference.md](api-reference.md#pii-redaction).

## Model details

Verified 2026-12-01: each model is listed by its
provider's `/models` and answered a live completion at the shared `high`
(Gemini at its own thinking default). "Best for" follows
the maintainer's ranking, informed by the measured reviews in the root
README's Cost section.
Prices are first-party list prices in USD per million tokens, uncached input /
output, read 2026-12-01. They change, so check the provider's page before
you rely on one. Models churn faster than skill releases — see "Changing
default models" below to adapt without waiting for one. "(default)" marks
each provider's default model; the skill's default backend is OpenAI. What a
whole review costs: [Measured reviews](#measured-reviews) below.

| Backend | Model | Best for | $/M in / out | Notes |
|---------|-------|----------|--------------|-------|
| Kimi | `kimi-k3.1-pro` (default) | Second in-depth opinion (third for specs and docs) | $2.00 / $10.00 | 1M ctx; always-on thinking; released 2026-10-23 |
| OpenAI | `gpt-6-luna` (default) | Quick and general-purpose checks; first pick for a fast review | $0.10 / $0.50 up to 272k | 1.05M ctx; above 272k input tokens, 2x input and 1.5x output; its predecessor was tier-gated on some keys — if yours is refused, set `SECOND_OPINION_OPENAI_MODEL=gpt-6.2-sol` |
| OpenAI | `gpt-6.2-sol` | In-depth review, first pick | $2.00 / $10.00 up to 272k | 1.05M ctx; above 272k, 2x input and 1.5x output; released 2026-11-17 |
| DeepSeek | `deepseek-flash` (default) | Cheap independent opinion | $0.15 / $0.60 off-peak, $0.30 / $1.20 peak | 1M ctx; peak is 01–04 and 06–10 UTC on weekdays |
| xAI | `grok-4.3` (default) | Cheap, fast opinion — check its findings | $1.25 / $2.50 up to 200k, $2.50 / $5.00 above | 1M ctx; reported bugs that were not there (Measured reviews) |
| xAI | `grok-4.7` | Not recommended: slow and expensive | $2.00 / $6.00 up to 200k, $4.00 / $12.00 above | 500k ctx |
| z.AI | `glm-5.3` (default) | Second in-depth opinion for specs and docs (the maintainer's pick), third otherwise | $1.40 / $4.40 | 1M ctx |
| z.AI | `glm-5.3-flash` | Not recommended for reviews | $0.15 / $0.50 | 1M ctx; judged a planted bug's code correct (Measured reviews) |
| MiniMax | `MiniMax-M3.1-Flash` (default) | Cheap, fast independent opinion | $0.15 / $0.60 | 1M ctx; released 2026-10-19; one price at every length |
| Gemini | `gemini-4-hydrogen` (default) | Fast review, second pick | $1.50 / $7.50 | 1M ctx; GA 2026-11-12; free tier per Google's pricing page |
| Gemini | `gemini-4-neon` | In-depth Gemini review | $3.00 / $15.00 | 1M ctx; GA 2026-11-18; paid keys only |

Kimi has the highest per-token price of the defaults and always reasons;
reserve it for in-depth work. For a quick or cheap check
use the OpenAI default (`gpt-6-luna`), DeepSeek's, MiniMax's or xAI's default.

**Reasoning level.** Every backend but Gemini is asked for
`reasoning_effort: high`, so each gets the same requested level whichever
one you route to — `high` is the highest level all of them accept (`xhigh`
and `max` are not offered everywhere, and `glm-5.3` has no `medium`).
Gemini runs at its model's own thinking default (`high` for both Gemini
models above) unless `--effort` names a level, which it receives as its
thinking level (`low`, `medium`, `high` or `xhigh`). Pass `--effort low` for a quick check. Because `high` is a
long-path level, a run that does not pass `--effort` must also pass `--long`;
the skill's own launch command always does.

Naming traps and API details: see [api-reference.md](api-reference.md).

### Measured reviews

Each model reviewed the same 121 KB diff (about 32k input tokens) with three
planted bugs and one real bug that no test exposed, at the shared `high`
(Gemini at its own default). Costs are first-party list prices, uncached.
Rows marked * ran 2026-10-23 or 2026-12-01 on a rebuilt copy of the diff;
the others ran 2026-09-25/26. The evidence for each default change is in
[CHANGELOG.md](../../CHANGELOG.md).

| Model | Runs | Cost | Time | Planted bugs found | Real bug found |
|---|---|---|---|---|---|
| `gpt-6-luna` | 3 | $0.01 | 1.3 min | 8 of 9 | 3 of 3 |
| `glm-5.3-flash` | 2 | $0.01 | 4–5 min | 4 of 6 | 0 of 2 |
| `MiniMax-M3.1-Flash` * | 3 | $0.01–0.02 | 1.7–2.9 min | 9 of 9 | 2 of 3 |
| `deepseek-flash` | 3 | $0.03 off-peak ($0.06 peak) | 2–3 min | 9 of 9 | 1 of 3 |
| `grok-4.3` | 3 | $0.03–0.05 | 1–1.5 min | 9 of 9 | 0 of 3 |
| `gpt-6.2-sol` * | 3 | $0.09 | 1 min | 9 of 9 | 3 of 3 |
| `glm-5.3` | 2 | $0.11–0.12 | 3.7 min | 5 of 6 | 0 of 2 |
| `kimi-k3.1-pro` * | 3 | $0.13–0.17 | 1.5–2.2 min | 9 of 9 | 1 of 3 |
| `gemini-4-hydrogen` * | 3 | $0.14–0.16 | 1 min | 9 of 9 | 1 of 3 |
| `grok-4.7` | 1 | $0.34 | 9.6 min | 3 of 3 | 1 of 1 |
| `gemini-4-neon` * | 2 | $0.34–0.40 | 2–2.5 min | 6 of 6 | 2 of 2 |

Reasoning-token counts vary two- to threefold between runs, so read costs as
orders of magnitude. Wrong claims count as much as catches: `grok-4.3`
asserted a nonexistent bug in each of its runs, and `glm-5.3-flash` twice
judged a planted bug's code correct. One diff is not a benchmark.

## Changing default models

When a provider ships a new model, set an env var instead of editing the skill:

    export SECOND_OPINION_KIMI_MODEL=...      # likewise _GEMINI_, _OPENAI_,
    export SECOND_OPINION_DEEPSEEK_MODEL=...  # _XAI_, _ZAI_, _MINIMAX_

The override is honored by the runner at launch, in build mode — not by the
skill. When the skill composes a launch command it adds `--model` only when
you named a model (a built-in default included, so your named model wins over
an env override) or when it routes an in-depth review to `gpt-6.2-sol`, which
therefore ignores `SECOND_OPINION_OPENAI_MODEL`. Otherwise an env-var override
takes effect on its own, with no `--model` flag needed. Effort needs no special
handling: the runner's default is keyed to the provider, not to the model id,
so an overridden model gets the same `reasoning_effort: high`. The one thing to
know is that the override should point at a model that *takes* that
parameter. If it doesn't, the provider may answer 400 (the runner reports
`bad_request` naming it), or it may accept the field and ignore it —
`kimi-k2.7-code` does, so an override to it runs at the model's own default.
Details: [api-reference.md](api-reference.md#model-and-effort-resolution-build-mode).

## Requirements

`python3` (stdlib only — no packages, no venv), plus an API key for each
backend you want, exported in your environment (e.g. from your shell profile
or a secrets file it sources). You only need keys for the backends you use:

- **Kimi:** `MOONSHOT_API_KEY` ([platform.kimi.ai](https://platform.kimi.ai/))
- **Gemini:** `GEMINI_API_KEY` ([Google AI Studio](https://aistudio.google.com/apikey); free tier: see the model table)
- **OpenAI:** `OPENAI_API_KEY` ([platform.openai.com](https://platform.openai.com/api-keys))
- **DeepSeek:** `DEEPSEEK_API_KEY` ([platform.deepseek.com](https://platform.deepseek.com/api_keys))
- **xAI:** `XAI_API_KEY` ([console.x.ai](https://console.x.ai/))
- **z.AI:** `ZAI_API_KEY` ([docs.z.ai](https://docs.z.ai/))
- **MiniMax:** `MINIMAX_API_KEY` ([platform.minimax.io](https://platform.minimax.io/))
