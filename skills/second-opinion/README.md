# Second Opinion skill

The reference for the `/second-opinion` skill: how a review runs, the models
it offers and what they cost. Start with the [root README](../../README.md)
for install, API keys and where your content goes.

## Usage

    /second-opinion <file path and question>

    /second-opinion in depth: review docs/plan.md
    /second-opinion using Kimi: is the refactoring in src/parser.py sound?
    /second-opinion ask DeepSeek to review drafts/intro.md
    /second-opinion with Gemini: review all the files in this dir

Name the file, or a saved diff: the skill cannot see the conversation. It
uses OpenAI unless you name another provider: `gpt-6-luna` for quick checks,
and `gpt-6.2-sol` for an in-depth review (a spec, plan, pre-merge diff or
finished implementation, or whenever you ask for depth).

To launch the runner yourself (several providers on one prompt, files with
line numbers, a second round), use `/second-opinion:direct`.

## How a review runs

1. The skill runs as a fork on Sonnet. It writes the prompt to
   `prompt-<provider>.txt` and the launch command to `launch-<provider>.txt`
   in a work folder in the session's scratchpad. It replies
   `STATUS: PREPARED` with that command. It never runs the review itself.
2. The main session launches the command as a background task.
3. The runner, `scripts/run-request.py` (plain Python, no packages), sends
   the request, streams the answer to `review-<provider>-text.md`, and
   writes `review-<provider>-envelope.json` when it ends. For `claude` it
   runs the Claude Code CLI with no tools, settings or project files, and
   writes the review when the CLI finishes.
4. Claude reads the review from disk. The envelope's `status` says how it
   ended: `completed`, `partial` (cut short; see
   [Using a partial review](../../README.md#using-a-partial-review)),
   `failed` or `usage_error`.

The runner retries passing failures such as rate limits, server errors and
network drops. It fails at once on errors a retry cannot fix, such as a
wrong model id. Details: [api-reference.md](api-reference.md).

## Model details

Prices are first-party list prices in US dollars per million tokens,
uncached input / output, read 2026-12-01. Check the provider's page before
you rely on one. Every API model below answered a live request through
the runner on 2026-12-01; the Claude rows have their own stamp, verified
2026-12-04 through the Claude Code CLI as the runner runs it. "(default)"
marks each provider's default.

| Backend | Model | Best for | $/M in / out | Notes |
|---------|-------|----------|--------------|-------|
| Kimi | `kimi-k3.1-pro` (default) | Second in-depth opinion (third for specs and docs) | $2.00 / $10.00 | 1M ctx; always-on thinking |
| OpenAI | `gpt-6-luna` (default) | Quick and general-purpose checks; first pick for a fast review | $0.10 / $0.50 up to 272k | 1.05M ctx; above 272k input tokens, 2x input and 1.5x output; if your key is refused, set `SECOND_OPINION_OPENAI_MODEL=gpt-6.2-sol` |
| OpenAI | `gpt-6.2-sol` | In-depth review, first pick | $2.00 / $10.00 up to 272k | 1.05M ctx; above 272k, 2x input and 1.5x output |
| DeepSeek | `deepseek-flash` (default) | Cheap independent opinion | $0.15 / $0.60 off-peak, $0.30 / $1.20 peak | 1M ctx; peak is 01–04 and 06–10 UTC on weekdays |
| xAI | `grok-4.3` (default) | Cheap, fast opinion — check its findings | $1.25 / $2.50 up to 200k, $2.50 / $5.00 above | 1M ctx; reported bugs that were not there (Measured reviews) |
| xAI | `grok-4.7` | Not recommended: slow and expensive | $2.00 / $6.00 up to 200k, $4.00 / $12.00 above | 500k ctx |
| z.AI | `glm-5.3` (default) | Second in-depth opinion for specs and docs (the maintainer's pick), third otherwise | $1.40 / $4.40 | 1M ctx |
| z.AI | `glm-5.3-flash` | Not recommended for reviews | $0.15 / $0.50 | 1M ctx; judged a planted bug's code correct (Measured reviews) |
| MiniMax | `MiniMax-M3.1-Flash` (default) | Cheap, fast independent opinion | $0.15 / $0.60 | 1M ctx; one price at every length |
| Gemini | `gemini-4-hydrogen` (default) | Fast review, second pick | $1.50 / $7.50 | 1M ctx; free tier per Google's pricing page |
| Gemini | `gemini-4-neon` | In-depth Gemini review | $3.00 / $15.00 | 1M ctx; paid keys only |
| Claude | `claude-opus-5-5` (default) | Another opinion at no API cost; never the cross-family one | none: runs on a Claude subscription and counts against its usage limit | the main session's own family (Measured reviews) |
| Claude | `claude-fable-5-2` | Alternative to the default | none, as above | slower than the default (Measured reviews); not measured on documents |

Kimi has the highest per-token price of the defaults. For a quick or cheap
check, use OpenAI's, DeepSeek's, MiniMax's or xAI's default.

**Reasoning level.** Every provider except Gemini is asked for
`reasoning_effort: high` (Claude through its CLI's `--effort high`), the
highest level all of them accept. Gemini runs
at its model's own default, which is `high` for both models above. Pass
`--effort low` for a quick check, or a higher level for a hard problem where
the provider offers one. Details: [routing.md](routing.md#effort).

### Measured reviews

Each model reviewed the same 121 KB diff (about 32k input tokens). The diff
had three planted bugs and one real bug that no test exposed. Costs are list
prices, uncached. Rows marked * ran on 2026-10-23 or 2026-12-01, the others
on 2026-09-25/26. The evidence for each default change is in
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
| `claude-opus-5-5` † | 3 | none (about $0.26 at API prices) | 2 min | 9 of 9 | 3 of 3 |
| `claude-fable-5-2` † | 3 | none | 3 min | 9 of 9 | 3 of 3 |

† 2026-12-04, at `high`, run the way the runner runs Claude (no project
context), scored blind by another scorer. `claude-opus-5-5` made no false
claims and 10–11 other valid findings a run; given the full project
context (CLAUDE.md, memory, settings), the same model found about half as
many. Across six context-free runs it found a design gap once, where
`gpt-6.2-sol` found it in 3 of 3,
so a Claude review adds to the cross-family ones and replaces none.
`--effort xhigh` took about 5 minutes for no better result.

Reasoning-token counts vary two- to threefold between runs, so read costs as
orders of magnitude. Wrong claims count as much as catches: `grok-4.3`
asserted a nonexistent bug in each of its runs, and `glm-5.3-flash` twice
judged a planted bug's code correct. One diff is not a benchmark.
