#!/usr/bin/env python3
"""A stand-in for the Codex CLI, used by the offline tests.

Behaviour is controlled with environment variables:
  FAKE_CODEX_LOGIN    "ok" (default) or "out"
  FAKE_CODEX_MODE     accepted | issues | accepted_with_major | issues_minor_only |
                      malformed | malformed_once | empty | hang | auth_error | quota_error | error |
                      turn_failed_quota (turn.failed event but exit 0) |
                      error_event_malformed (non-fatal error event, malformed output once)
  FAKE_CODEX_RESUME_MODE  overrides FAKE_CODEX_MODE for `exec resume` calls only
  FAKE_CODEX_LOG      file; each invocation appends one JSON line with argv and stdin
  FAKE_CODEX_COUNTER  file used by malformed_once and error_event_malformed to count exec calls
  FAKE_CODEX_PIDFILE  file the hang mode writes its pid to
"""

import json
import os
import sys
import time

CATALOG = {
    "models": [
        {
            "slug": "gpt-test-luna",
            "display_name": "GPT-Test-Luna",
            "visibility": "list",
            "default_reasoning_level": "medium",
            "supported_reasoning_levels": [{"effort": e} for e in ("low", "medium", "high")],
        },
        {
            "slug": "gpt-test-terra",
            "display_name": "GPT-Test-Terra",
            "visibility": "list",
            "default_reasoning_level": "medium",
            "supported_reasoning_levels": [{"effort": e} for e in ("low", "medium", "high", "xhigh", "ultra")],
        },
        {
            "slug": "gpt-hidden",
            "display_name": "Hidden",
            "visibility": "hide",
            "supported_reasoning_levels": [{"effort": "low"}],
        },
    ]
}

ISSUE_MAJOR = {
    "id": "R1",
    "severity": "major",
    "title": "Comparison inverted",
    "location": "bank.py:7",
    "evidence": "amount < balance raises",
    "recommendation": "use amount > balance",
}
ISSUE_MINOR = {
    "id": "R2",
    "severity": "minor",
    "title": "Naming",
    "location": None,
    "evidence": "x",
    "recommendation": "rename",
}


def log_call(argv, stdin_text):
    path = os.environ.get("FAKE_CODEX_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": argv, "stdin": stdin_text, "cwd": os.getcwd()}) + "\n")


def opt(argv, name):
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    argv = sys.argv[1:]
    if argv[:1] == ["--version"]:
        print("codex-cli 0.0.0-fake")
        return 0
    if argv[:2] == ["login", "status"]:
        if os.environ.get("FAKE_CODEX_LOGIN", "ok") == "ok":
            print("Logged in using ChatGPT")
            return 0
        print("Not logged in", file=sys.stderr)
        return 1
    if argv[:2] == ["debug", "models"]:
        print(json.dumps(CATALOG))
        return 0
    if argv[:1] != ["exec"]:
        print(f"fake codex: unsupported args {argv}", file=sys.stderr)
        return 2

    stdin_text = sys.stdin.read() if "-" in argv else ""
    log_call(argv, stdin_text)
    mode = os.environ.get("FAKE_CODEX_MODE", "accepted")
    if len(argv) > 1 and argv[1] == "resume" and os.environ.get("FAKE_CODEX_RESUME_MODE"):
        mode = os.environ["FAKE_CODEX_RESUME_MODE"]
    if mode == "error_event_malformed":
        n_path = os.environ["FAKE_CODEX_COUNTER"]
        n = int(open(n_path).read()) if os.path.exists(n_path) else 0
        with open(n_path, "w") as fh:
            fh.write(str(n + 1))
        out_path = opt(argv, "-o")
        emit({"type": "thread.started", "thread_id": "thread-fresh-0001"})
        emit({"type": "error", "message": "Reconnecting... 1/5"})
        with open(out_path, "w", encoding="utf-8") as fh:
            if n == 0:
                fh.write("not json")
            else:
                fh.write(json.dumps({"verdict": "ACCEPTED", "summary": "ok", "issues": [], "unverified": []}))
        return 0
    if mode == "turn_failed_quota":
        emit({"type": "thread.started", "thread_id": "thread-fresh-0001"})
        emit({"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again later."}})
        return 0
    if "smoke test" in stdin_text and mode not in ("hang", "auth_error", "quota_error", "error", "malformed", "empty"):
        mode = "accepted"
    out = opt(argv, "-o")
    resume = len(argv) > 1 and argv[1] == "resume"
    thread_id = argv[-2] if resume else "thread-fresh-0001"

    if mode == "hang":
        pidfile = os.environ.get("FAKE_CODEX_PIDFILE")
        if pidfile:
            with open(pidfile, "w") as fh:
                fh.write(str(os.getpid()))
        time.sleep(600)
        return 0
    if mode == "auth_error":
        print("ERROR: 401 Unauthorized: please log in again", file=sys.stderr)
        return 1
    if mode == "quota_error":
        print("ERROR: You've hit your usage limit. Try again later.", file=sys.stderr)
        return 1
    if mode == "error":
        print("ERROR: something unexpected exploded", file=sys.stderr)
        return 1

    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})

    if mode == "malformed_once":
        counter = os.environ["FAKE_CODEX_COUNTER"]
        n = int(open(counter).read()) if os.path.exists(counter) else 0
        with open(counter, "w") as fh:
            fh.write(str(n + 1))
        mode = "malformed" if n == 0 else "issues"

    if mode == "accepted":
        body = {"verdict": "ACCEPTED", "summary": "Looks right.", "issues": [], "unverified": []}
    elif mode == "issues":
        body = {"verdict": "ISSUES", "summary": "Broken.", "issues": [ISSUE_MINOR, ISSUE_MAJOR], "unverified": ["tests not run"]}
    elif mode == "accepted_with_major":
        body = {"verdict": "ACCEPTED", "summary": "Fine.", "issues": [ISSUE_MAJOR], "unverified": []}
    elif mode == "issues_minor_only":
        body = {"verdict": "ISSUES", "summary": "Nits.", "issues": [ISSUE_MINOR], "unverified": []}
    elif mode == "malformed":
        body = None
    elif mode == "empty":
        body = ""
    else:
        print(f"fake codex: unknown mode {mode}", file=sys.stderr)
        return 2

    if out:
        with open(out, "w", encoding="utf-8") as fh:
            if body is None:
                fh.write('{"verdict": "MAYBE", "summary": 3}')
            elif body == "":
                pass
            else:
                fh.write(json.dumps(body))
    emit({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
