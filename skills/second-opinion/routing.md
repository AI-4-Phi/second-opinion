# Routing: backend, model and effort

Both skills choose from this file: the `/second-opinion` fork reads it before
it picks a backend, and `/second-opinion:direct` reads it in the main session.

## Available Backends

| Backend | Requires | Alternatives to the runner's default |
|---------|----------|--------------------------------------|
| Kimi | `MOONSHOT_API_KEY` | `kimi-k3.1-pro-highspeed`, when speed matters more than cost (faster and dearer; api-reference.md, naming traps) |
| Gemini | `GEMINI_API_KEY` | `gemini-4-neon` (in-depth; paid keys only, not the free tier). It thinks at `high` by default (Google's docs); in a 2026-12-01 test it found the real bug in both runs, at about $0.37 a review (skill README, Measured reviews) |
| OpenAI | `OPENAI_API_KEY` | `gpt-6.2-sol` (in-depth review; the default `gpt-6-luna` is the quick and general-purpose check) |
| DeepSeek | `DEEPSEEK_API_KEY` | (none) |
| xAI | `XAI_API_KEY` | `grok-4.7` (listed, not recommended: the slowest review tested, and at $0.34 among the priciest) |
| z.AI | `ZAI_API_KEY` | `glm-5.3-flash` (listed, not recommended: in testing it judged a planted bug's code correct). A `/models` listing isn't access ([api-reference.md](api-reference.md)) |
| MiniMax | `MINIMAX_API_KEY` | (none) |
| Claude | the `claude` CLI on `PATH`, logged in with a Claude subscription (`claude auth login`); no API key, and an API-key login is refused | `claude-fable-5-2`: found the real bug as often as the default at `high`, in about 3 minutes against 2; not measured on documents (verified 2026-12) |

Per-provider **default models live in the runner**
(`scripts/run-request.py`, `DEFAULT_MODELS`, verified 2026-12) and are
resolved at launch: `--model` flag, else `SECOND_OPINION_<PROVIDER>_MODEL`
from the environment, else the built-in default. So pass `--model` in exactly
two cases: the user named a model — a built-in default included, since the
flag is what keeps an env override from replacing the model they named — or
the routing row you chose names a model that is not that provider's runner
default (today only `gpt-6.2-sol`). Otherwise omit it. The `claude`
default is `claude-opus-5-5` (verified 2026-12). An override env var
needs no special handling for effort: the runner's default is keyed to the
provider, not to the model id, so an overridden model gets the same `high`.

**Default backend: OpenAI.** Its runner default, `gpt-6-luna`, is the quick
and general-purpose check; an in-depth review goes to `gpt-6.2-sol` (see the
routing table). Use another backend when the user asks or for an additional
independent perspective — seven outside families means up to seven
independent opinions. Claude is the main session's own family: it adds an
opinion, never another family's. If the chosen backend's key is missing, or
`claude` is not logged in with a subscription, the runner reports it as a
`usage_error` seconds after launch, and the main session can relaunch on
another backend.

## Routing guidance

| Situation | Prefer |
|-----------|--------|
| Quick or general-purpose check (default) | OpenAI (runner default `gpt-6-luna`) |
| In-depth review: the user asks for a thorough or in-depth review, or the target is a spec, design, implementation plan, whole-branch or pre-merge diff, completed implementation, or debugging that is stuck | OpenAI `--model gpt-6.2-sol`. For a second in-depth opinion, Kimi, and z.AI third — but for a spec or document, z.AI second and Kimi third (the maintainer's ranking). The default `high` covers depth; go higher only for the hardest problems (see Effort) |
| Fast feedback | OpenAI (its default `gpt-6-luna`), then Gemini |
| Cheap feedback | OpenAI (its default `gpt-6-luna`), DeepSeek, MiniMax, or xAI. xAI's default `grok-4.3` is cheap and fast, but check what it reports: in testing it asserted bugs that were not there. Kimi is not a cheap check |
| File-heavy or long documents | Any default (each takes ~1M tokens; past a threshold the price rises: xAI past 200k, and OpenAI's GPT-6 models bill 2x input and 1.5x output past 272k) |
| Another independent opinion | Any unused family — different family, different blind spots |
| Another independent opinion at no API cost | Claude (`claude`, on the user's subscription; runner default `claude-opus-5-5` at `high`, about 2 minutes). In the 2026-12-04 bake-off it found every planted bug and the real bug with no false claims, but found a design gap once in six runs where the OpenAI in-depth model found it every time: an addition to the cross-family reviews, never one of them |
| No OpenAI/Kimi credits | Gemini (free tier) or DeepSeek (near-free) |

Apply the table in this order. (1) A provider or model the user names wins;
so does an explicit ask for a quick, fast or cheap check. (2) Otherwise the
in-depth row applies when its trigger matches; when unsure, the request is
not in-depth, and the default quick check applies. (3) "Second" and "third"
in-depth opinions count the external in-depth reviews of the same target
that the request names as done ("OpenAI already reviewed"), or the count it
asks for ("a third opinion"): with none, the review goes to `gpt-6.2-sol`,
even when the user says "a second opinion" (the skill's name, not a count).
A Claude review never counts as one of them, and never takes their place:
it is the main session's own model family, so a request for a cross-family
or in-depth opinion goes to the external backends whatever Claude found.
(4) The long-documents row only adjusts cost; it never replaces the route
chosen above.

The table says what a review would use. It does not record what an earlier
review used.

## Effort

The runner sends `reasoning_effort: high` to every backend but gemini
(claude gets it as the CLI's `--effort high`), so
**omit `--effort`** and the review runs at that shared level whichever of
them you picked. Pass **`--effort low`** only when the user wanted a quick or
cheap check. Gemini is the exception: without `--effort` it gets no
thinking level and runs at the model's own default, which is `high` for
both `gemini-4-hydrogen` and `gemini-4-neon` (Google's docs; about 1 and 2
minutes a review in a 2026-12-01 test). So omit `--effort` for Gemini too,
in-depth included. That holds for these two only: an override to an older
Gemini model (`gemini-3.8-flash`, `gemini-4-argon`) runs at its `medium`
default, so pass `--effort high` there for depth. Higher than `high`
(`xhigh` on OpenAI / xAI / MiniMax / Gemini / Claude, `max` on kimi / DeepSeek /
z.AI / MiniMax / Claude) is for genuinely hard problems and only where the
backend offers it; the runner refuses `max` for gemini. Claude at `xhigh`
took about 5 minutes on the bake-off, two and a half times as long as
`high`, for no better result (2026-12-04). Never use `medium` as a middle ground: z.AI rejects it,
and kimi and DeepSeek return 200 for it but do not document it.
