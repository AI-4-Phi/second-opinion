# second-opinion

A [Claude Code](https://claude.com/claude-code) plugin that asks another AI
model to review Claude's work: code, plans, drafts or arguments. It works with
eight providers: seven APIs (OpenAI, Kimi, Gemini, DeepSeek, xAI, z.AI (GLM)
and MiniMax) and Claude itself, run through the Claude Code CLI on your
subscription. Claude reads the review and decides what to do with it.

    /second-opinion is the refactoring in src/parser.py sound?
    /second-opinion ask DeepSeek to review drafts/intro.md
    /second-opinion in depth: review docs/plan.md

Always name the file. The skill cannot see your conversation, so "review this
plan" gives it nothing to work with. Claude also asks for a review on its own
when a piece of work is worth an outside check.

The review runs in the background and usually takes one to four minutes.
Claude reads it when it arrives.

To send one prompt to several providers, or to run a second round that
carries the first round's findings, use `/second-opinion:direct`.

## Where your content goes

The files you ask to have reviewed are sent to the provider you choose, under
that provider's API terms (for Claude, your Claude subscription's terms).
Don't send anything you would not paste into that provider's own app.

Before anything is sent to an API provider, the runner replaces the email addresses, phone,
social security and card numbers and the credentials (API keys, tokens,
private keys, passwords) it recognizes with placeholders such as
`[REDACTED-EMAIL-1]`. Claude is also told to replace names, postal
addresses and other credentials. Treat that second step as a strong
default, not a guarantee. Nothing looks for confidential business content:
keep it out yourself. For a Claude review the runner replaces nothing: only
the session's own replacement step applies.
Details: [PII redaction](skills/second-opinion/api-reference.md#pii-redaction).

## Install

From the [ai4phi marketplace](https://github.com/AI-4-Phi/plugins):

    /plugin marketplace add AI-4-Phi/plugins
    /plugin install second-opinion@ai4phi

To remove it: `/plugin uninstall second-opinion@ai4phi`.

## Requirements

- macOS or Linux, with `python3`. No packages to install. Windows is
  untested; WSL should work like Linux.
- An API key for each provider you want to use. Any subset works: if the
  default provider has no key, the skill picks one that does.
- For Claude as a reviewer: no key. The `claude` CLI must be logged in with
  a Claude subscription (`claude auth login`); an API-key login is refused.

| Provider | Environment variable | Get a key |
|---|---|---|
| OpenAI (default) | `OPENAI_API_KEY` | [platform.openai.com](https://platform.openai.com/api-keys) |
| Kimi | `MOONSHOT_API_KEY` | [platform.kimi.ai](https://platform.kimi.ai/) |
| Gemini | `GEMINI_API_KEY` | [Google AI Studio](https://aistudio.google.com/apikey) |
| DeepSeek | `DEEPSEEK_API_KEY` | [platform.deepseek.com](https://platform.deepseek.com/api_keys) |
| xAI | `XAI_API_KEY` | [console.x.ai](https://console.x.ai/) |
| z.AI (GLM) | `ZAI_API_KEY` | [docs.z.ai](https://docs.z.ai/) |
| MiniMax | `MINIMAX_API_KEY` | [platform.minimax.io](https://platform.minimax.io/) |

Export the keys in your shell profile (`.zshrc`, `.bashrc`). If you start
Claude Code from a desktop app, it may not see those exports: start it from a
terminal, or set the keys under `env` in Claude Code's `settings.json`.

## Models and cost

Each review is one API call, billed to your key; a Claude review runs on
your subscription instead. The skill picks the model;
you can name another in the request. Typical cost and time for reviewing a
large diff (about 32k tokens):

| Provider | Model | Cost | Time | Used for |
|---|---|---|---|---|
| OpenAI | `gpt-6-luna` | $0.01 | 1 min | Quick checks (the default) |
| OpenAI | `gpt-6.2-sol` | $0.09 | 1 min | In-depth reviews |
| Kimi | `kimi-k3.1-pro` | $0.13–0.17 | 2 min | A second in-depth opinion |
| z.AI | `glm-5.3` | $0.11–0.12 | 4 min | A second opinion on specs and documents |
| Gemini | `gemini-4-hydrogen` | $0.14–0.16 | 1 min | Fast reviews; has a free tier |
| Gemini | `gemini-4-neon` | $0.34–0.40 | 2 min | In-depth Gemini reviews |
| DeepSeek | `deepseek-flash` | $0.03 | 2–3 min | Cheap independent opinions |
| MiniMax | `MiniMax-M3.1-Flash` | $0.01–0.02 | 2–3 min | Cheap independent opinions |
| xAI | `grok-4.3` | $0.03–0.05 | 1–1.5 min | Cheap and fast, but check its findings |
| Claude | `claude-opus-5-5` | no API cost on a subscription | 2 min | Another opinion, not another family's |

Claude at `high` found every planted bug and the real bug in all three test
runs (2026-12-04), but found a design gap once in six runs where
`gpt-6.2-sol` found it every time, so it adds to the outside reviews and replaces none of them.

Costs vary two- to threefold between runs. Per-token prices and the test
results behind this table: [model details](skills/second-opinion/README.md#model-details).

## Using a newer model

Providers release models faster than this plugin. To use a new one now, set
an environment variable:

    export SECOND_OPINION_OPENAI_MODEL=<model id>   # likewise _KIMI_, _GEMINI_,
                                                     # _DEEPSEEK_, _XAI_, _ZAI_, _MINIMAX_,
                                                     # _CLAUDE_

It replaces that provider's default. It does not apply when you name a model
in the request, or to in-depth reviews, which always use `gpt-6.2-sol`. The
model should accept `reasoning_effort`; if it does not, the provider may
reject the request (`bad_request`) or ignore the setting. Details:
[api-reference.md](skills/second-opinion/api-reference.md#model-and-effort-resolution-build-mode).

## Troubleshooting

- **"`<PROVIDER>_API_KEY` not set":** Claude Code cannot see the key. See
  Requirements.
- **A Claude review stops with "could not check the claude login" or "not
  logged in":** run `claude auth login` (with the same `CLAUDE_CONFIG_DIR`,
  if you set one).
- **A review failed:** its `error_class` says why. `rate_limit`,
  `server_error`, `network` and `timeout` are worth a retry. The others mean
  the request does not suit that provider. For Claude, `rate_limit` means
  your subscription's usage limit: use another provider. Details:
  [api-reference.md](skills/second-opinion/api-reference.md).
- **The skill replies `STATUS: PREPARED`:** this is normal. It is the
  handoff, and Claude launches the review next.
- **The review never arrives:** look in the session's scratchpad folder for
  `second-opinion-*/`. A `review-*-text.md` there is the review. If there is
  none, run the command in `launch-<provider>.txt` as a background task.
- **The skill replies `STATUS: FAILED — no target supplied`:** name the file
  in the request. If it keeps happening, use `/second-opinion:direct`.
- **Claude Code runs on a non-Anthropic model** (for example Kimi, through
  `ANTHROPIC_BASE_URL`): the handoff may never arrive. Run
  `launch-<provider>.txt` yourself, as above.

## Using a partial review

A review can be cut off by a dropped connection or by the model's output
limit. It then has the status `partial`.

- Use the complete findings. Ignore the last one, which was cut off.
- If much is missing, fix what you already have, then run it again.
- If it keeps stopping at the same place, split the work into smaller
  reviews.

## Documentation

- [skills/second-opinion/README.md](skills/second-opinion/README.md): usage,
  model details, how a review runs
- [skills/second-opinion/routing.md](skills/second-opinion/routing.md): which
  provider, model and effort for which review
- [skills/second-opinion/api-reference.md](skills/second-opinion/api-reference.md):
  endpoints, request shapes, error classes, measured provider behavior
- [ARCHITECTURE.md](ARCHITECTURE.md): how the pieces fit together
- [CHANGELOG.md](CHANGELOG.md): release history

## Development

Run the runner's unit tests (no network or keys needed):

    python3 -m unittest discover -s tests -v

The tests use a local server on `127.0.0.1`. Behind a proxy, exclude
loopback (`export no_proxy=127.0.0.1`).

## License

[MIT](LICENSE)
