# Architecture

How the pieces of this plugin fit together, as they are. Descriptive only — no
proposals. Verified against the shipped code 2026-08-23 (plugin 0.3.1); the
forked-skill and direct-skill rows, 2026-09-26 (plugin 0.5.1); the forked
skill's per-provider filenames, 2026-09-29; the runner row's redaction step,
2026-12-02 (plugin 0.8.0); the runner and provider rows' `claude` backend,
2026-12-04 (plugin 0.8.5).

For what the skill *should* do, read
[SKILL.md](skills/second-opinion/SKILL.md) — that file is the contract, and this
one must not restate it. For provider endpoints, model tables, measured timing,
and the envelope/gate/orphan-cleanup facts, read
[api-reference.md](skills/second-opinion/api-reference.md).

## Components

| Piece | What it is | Model / runtime |
|---|---|---|
| Main session | The conversation the user is in. Invokes the skill, then launches the runner as a background Bash task once the fork hands back a PREPARED command; never reads the fork's contract in `SKILL.md` (the direct skill points it at `routing.md` only). | The session's own model |
| Forked skill | A subagent started by the invocation. It sees `SKILL.md` with the request filled in, plus the session's instructions (CLAUDE.md files, memory index), but not the conversation (verified 2026-09-26), so the request must carry the target's path. Reads `SKILL.md` and does the plumbing: locate the target, inline it, compose the review prompt, choose backend and effort from `routing.md`, Write `prompt-<provider>.txt` + `launch-<provider>.txt`, hand back PREPARED (or FAILED). Filenames are provider-qualified (2026-09-29) because the WORKDIR itself is not guaranteed exclusive to one fork — see "Where the files live" below. Tools: `Read`, `Write`, plus `Glob` and `Grep` in builds that have them — no shell, no dispatch (`disallowed-tools` blocks `Bash` and every delegation tool). | `sonnet`, pinned in frontmatter |
| Direct skill | `skills/direct/SKILL.md`, loaded into the main session (no fork). The main session writes `prompt.txt` itself, adding files with the shell, and launches the runner once per provider on that one file, each run with its own output base. For prompts already written, several providers, line-numbered files and second rounds. | The session's own model |
| Runner | `scripts/run-request.py`. Stdlib Python, no venv. Dual-mode CLI: build mode composes the request itself from `--prompt-file`/`--model`/`--effort`, legacy mode takes a pre-built `request.json`; either way it replaces recognized personal identifiers and credentials in the request with placeholders, calls one provider endpoint, streams the response to disk, and prints one JSON envelope. For `claude` (build mode only) it instead runs the Claude Code CLI as a child process, with no redaction, and writes the review when the child ends. | `python3` subprocess |
| Provider | Kimi, Gemini, OpenAI, DeepSeek, xAI, z.AI or MiniMax, over HTTPS; or Claude, through `claude -p` with no tools, in an empty temp dir. The HTTP providers read no local files; the `claude` CLI reads the prompt on stdin and its own auth and config files. | External API; the `claude` CLI on the user's subscription |

## Channel topology

```
        ┌──────────────────┐
        │   main session   │  invokes the skill; sees only the fork's final message
        └────────┬─────────┘
                 │  ▲  final message ── the only thing the fork PUSHES anywhere
                 ▼  │  (PREPARED, or FAILED)
        ┌──────────────────┐
        │   forked skill   │  Read, Write (+ Glob, Grep if the build has them) — no shell, no dispatch
        └────────┬─────────┘
           Write │
                 ▼
   <WORKDIR>/prompt-<provider>.txt + launch-<provider>.txt   (fork-written;
                                        exist BEFORE the runner starts)

        main session launches launch-<provider>.txt's command as a BACKGROUND
        Bash task
                 │
                 ▼
        ┌──────────────────┐
        │  run-request.py  │ ──────► provider API (SSE stream by default)
        │  build mode      │
        └────────┬─────────┘
                 │ writes while running          │ writes when the run ends
                 ▼                               ▼
  review-request.json  review-text.md  review-log.txt  review-envelope.json
  (built body,          (grows as the   (prose trace,   (the same envelope stdout
   after gate + key      stream         append-mode)     carried — the typed outcome,
   checks pass)          arrives)                        as an artifact)
                                        review-pid.txt   review-raw.json
                                        (exists while    (raw HTTP response
                                         the run does)    body)
```

The picture shortens the runner's file names: each is
`review-<provider>-<name>` (`review-openai-text.md`).

Two asymmetries in that picture explain most of the skill's rules:

- The fork's final message is its only **push** channel. Files it leaves behind are
  a **pull** channel: they persist, but only a reader who knows to look finds them.
- Stdout reaches exactly one consumer — whoever launched the process. A launcher
  that dies first would take the outcome with it, which is why the envelope is also
  an artifact.

## Where the files live

The fork's work dir is `<session scratchpad>/second-opinion-<slug>`, and that
scratchpad is the **main session's** — a fork does not get its own (verified
2026-07-30: an incident's work dirs and a fork dispatched from a different session
each landed under their respective main session's scratchpad UUID). So a glob under
the main session's scratchpad reaches any fork's output.

The runner is given an output base (`<WORKDIR>/review-<provider>`) and derives
every file from it: `-raw.json`, `-text.md`, `-log.txt`, `-pid.txt`,
`-envelope.json`, and (build mode only) `-request.json`. Same for the fork's
own two files, `prompt-<provider>.txt` and `launch-<provider>.txt`. Every
filename the fork touches is provider-qualified because the WORKDIR itself is
not guaranteed exclusive to one request — two forks reviewing the same target
for different providers land in the same WORKDIR by design (neither's
provider-qualified files exist yet when the other probes, so both see it as
fresh) and coexist there without collision; the qualification is what makes
that safe rather than a race. A bare `prompt.txt` (no provider) belongs to
`/second-opinion:direct`, never a fork; a fork's probe treats one as taken
too, which is what keeps a fork from writing into a WORKDIR a direct session
already claimed with its own `mkdir` — see skills/direct/SKILL.md for that
exclusion's own narrow residual (the window between the `mkdir` and the
direct session's own `prompt.txt` write).

## The launch boundary

Three runtime facts force it:

1. A Bash tool call dies at 10 minutes, so a long request cannot run synchronously
   inside the fork.
2. A background task started in a fork keeps running and billing, but its
   completion notification dies with the fork.
3. A foreground child outlives the fork that started it, so a killed fork leaves the
   runner running — hence `DEADLINE` and the pid file.

So the fork never runs the runner itself: every review is prepared — Written to
`prompt-<provider>.txt` and `launch-<provider>.txt` — and handed to the main
session, which launches the exact `launch-<provider>.txt` command as a
background Bash task with `--long DEADLINE=5400`.
The fork cannot block on the runner synchronously instead: fact 1 caps a
foreground call at 10 minutes while the long path runs `DEADLINE=5400`, so the
prepared handoff is the only viable shape.
The runner's gate enforces the same boundary independently and refuses a request
that does not pass `--long`, because a prose rule gets skipped; in practice that
gate only ever faces a **direct caller** who drives the runner by hand, bypassing
the fork — see "Envelope, gate, and orphan cleanup" in
[api-reference.md](skills/second-opinion/api-reference.md).

## The outcome path

`emit()` is the single choke point: `completed`, `partial`, `failed`, `usage_error`
and `cli()`'s catch-all `internal` all pass through it, and each one persists the
envelope, prints it, and exits. No path writes an outcome and continues, and neither
sink can change the outcome: a dead stdout reader and an unwritable directory are
both swallowed, because an escaping error would re-enter the catch-all and emit a
second, contradictory envelope. The status → exit code table lives in
[api-reference.md](skills/second-opinion/api-reference.md).

Lifetime of a run's files:

```
    prompt-<provider>.txt, launch-<provider>.txt written by the fork
                                                        (before the runner starts)
t0  output base known → any previous envelope removed, and (build mode only)
    any previous -request.json with it, so a refused run leaves neither
    (build mode only) gate + key checks pass → -request.json written
t1  pid file written                              [pid]
t2  attempts, streaming                           [pid] [text ▓▓▓░░ growing]
t3  emit(): envelope written FIRST                [pid] [text ▓▓▓▓▓] [ENVELOPE]
t4  stdout (best-effort), SystemExit
t5  atexit removes pid                                  [text ▓▓▓▓▓] [ENVELOPE]
```

The envelope appears only at `t3`, so its presence never means "in progress"; it is
written before stdout so that a reader who finds the process gone still finds the
outcome.

Consequences worth knowing before changing anything here:

- **`-text.md` is readable while incomplete.** The runner flushes each chunk as it
  arrives, deliberately, so an interrupted run leaves a usable partial review. Its
  existence therefore says nothing about whether the run finished.
- **The pid file is evidence, not proof.** Its write is best-effort (a missing pid
  file must never block a request), `atexit` and the SIGTERM/SIGINT handler remove
  it, and `SIGKILL` runs neither — so it can be absent during a live run or present
  after a dead one.
- **`-log.txt` is prose, and append-mode across runs.** It can be matched but not
  parsed, and its success line differs by mode: `COMPLETED`/`PARTIAL attempt N` when
  streaming, `SUCCESS attempt N` under `--no-stream`.
- **A cancelled or killed run leaves no typed record at all** — no envelope either.
  SIGTERM, SIGINT and SIGKILL all end the process without reaching `emit()`.
- **The envelope describes the latest invocation at that output base.** A new run
  removes the previous envelope as soon as it knows its base, but an earlier run's
  `-text.md` can outlive it, which is why a reader checks `status` first. One output
  base per invocation is the way to keep the association unambiguous.

## Why the review is never carried in a message

The fork names `-text.md`'s path in its PREPARED message before anything runs; the
runner later writes the review there. Neither channel carries the content. Two
reasons, both structural: a fork's message is the narrowest channel in the system,
and a summary of a technical review drops the specific cited objection that makes
an outside opinion worth having.

## Dependencies

`python3` (stdlib only) for the runner. Provider API keys come from the environment
of the Claude Code process — the runner reads exactly one per provider and never
writes them anywhere.
