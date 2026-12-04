"""Stand-in for the Claude Code CLI in the claude-backend tests.

Never the real `claude`: the tests put a shim named `claude` on PATH that
execs this file with FAKE_CLAUDE_SCENARIO (a JSON scenario file) and
FAKE_CLAUDE_LOG (a JSON-lines call log) baked in. Stdlib only.

Scenario keys (all optional):
  auth status   auth_marker (path to touch), auth_sleep (s, default 0),
                auth_raw (printed verbatim) or auth (dict, default
                {"loggedIn": true, "authMethod": "claude.ai"}),
                auth_exit (default 0).
  -p            per_call (list: entry n is the scenario of the n-th -p call,
                0-based by a counter file next to the log, auth calls not
                counted; else the top level),
                ignore_term (SIGTERM ignored, set before the pidfile is
                written), pidfile (pid appended), lines (dicts are json-dumped, strings
                written as-is; default: clean init, one success result),
                write_before_read (thinking_tokens lines between lines[0] and
                the stdin read, default 0), stderr (no trailing newline),
                sleep (s, default 0), exit (default 0).
"""

import json
import os
import signal
import sys
import time

DEFAULT_PLUGINS = [
    {"name": n, "path": "builtin", "source": n + "@builtin"}
    for n in ("cc-plugin-sec-default", "cc-plugin-agents-md",
              "cc-plugin-telemetry", "cc-plugin-privacy",
              "cc-plugin-plugin-authoring", "cc-plugin-verbs")]


def clean_init(cwd="<cwd>", model="claude-opus-5-5"):
    """The verified clean init event of `claude -p --output-format
    stream-json --verbose` run with the runner's isolation flags."""
    return {"type": "system", "subtype": "init", "cwd": cwd, "tools": [],
            "mcp_servers": [], "model": model, "permissionMode": "default",
            "slash_commands": [], "apiKeySource": "none",
            "output_style": "default", "skills": [],
            "plugins": [dict(p) for p in DEFAULT_PLUGINS]}


def success_result(text="the review"):
    return {"type": "result", "subtype": "success", "is_error": False,
            "stop_reason": "end_turn", "terminal_reason": "completed",
            "result": text, "usage": {"input_tokens": 10, "output_tokens": 3},
            "total_cost_usd": 0.01, "duration_ms": 1000}


def with_init(*events):
    """A `lines` list for a success-path scenario: the clean init, then
    `events`."""
    return [clean_init()] + list(events)


def _log(path, stdin_len):
    record = {"argv": sys.argv[1:], "cwd": os.getcwd(),
              "env": dict(os.environ), "pid": os.getpid(),
              "stdin_len": stdin_len}
    with open(path, "a") as f:
        f.write(json.dumps(record) + "\n")
        f.flush()


def _next_p_call(path):
    """0-based sequence number of this -p invocation, from a counter file
    next to the log (pids can repeat; a counter cannot)."""
    counter = path + ".pseq"
    try:
        with open(counter) as f:
            n = int(f.read() or 0)
    except (OSError, ValueError):
        n = 0
    with open(counter, "w") as f:
        f.write(str(n + 1))
    return n


def _out(line):
    if not isinstance(line, str):
        line = json.dumps(line)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main():
    with open(os.environ["FAKE_CLAUDE_SCENARIO"]) as f:
        top = json.load(f)
    log_path = os.environ["FAKE_CLAUDE_LOG"]
    argv = sys.argv[1:]

    if argv[:2] == ["auth", "status"]:
        _log(log_path, None)
        if top.get("auth_marker"):
            with open(top["auth_marker"], "a"):
                pass
        time.sleep(top.get("auth_sleep", 0))
        if "auth_raw" in top:
            sys.stdout.write(top["auth_raw"])
        else:
            sys.stdout.write(json.dumps(
                top.get("auth", {"loggedIn": True, "authMethod": "claude.ai"})))
        sys.stdout.flush()
        sys.exit(top.get("auth_exit", 0))

    if "-p" not in argv:
        _log(log_path, None)
        sys.stderr.write("fake_claude: unsupported invocation %r" % argv)
        sys.exit(64)

    n = _next_p_call(log_path)
    _log(log_path, None)
    per_call = top.get("per_call") or []
    sc = per_call[n] if n < len(per_call) else top
    if sc.get("ignore_term"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if sc.get("pidfile"):
        with open(sc["pidfile"], "a") as f:
            f.write("%d\n" % os.getpid())
            f.flush()
    lines = sc.get("lines")
    if lines is None:
        lines = [clean_init(), success_result()]
    if lines:
        _out(lines[0])
    for i in range(sc.get("write_before_read", 0)):
        _out({"type": "system", "subtype": "thinking_tokens", "tokens": i + 1})
    stdin_len = len(sys.stdin.buffer.read())
    _log(log_path, stdin_len)  # a child stopped before exit still shows it
    for line in lines[1:]:
        _out(line)
    if sc.get("stderr"):
        sys.stderr.write(sc["stderr"])
        sys.stderr.flush()
    time.sleep(sc.get("sleep", 0))
    _log(log_path, stdin_len)
    sys.exit(sc.get("exit", 0))


if __name__ == "__main__":
    main()
