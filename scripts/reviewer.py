#!/usr/bin/env python3
"""external-reviewer: advisor-style external review by the standalone Codex CLI.

Standard library only. Subcommands:

  setup --probe                       locate Codex, check login, list models (JSON)
  setup --model M|--default-model --effort E [--timeout N]
                                      run a real smoke test, then save the config
  setup --check                       re-verify the saved config with a smoke test
  review --brief FILE --cwd DIR [--followup] [--model M] [--effort E] [--timeout N]
                                      run a read-only review and print the verdict

Exit codes:
  0 review produced (either verdict) / setup succeeded
  2 not configured (run /external-reviewer:setup)
  3 Codex missing or not logged in
  4 timeout (Codex is killed)
  5 malformed output after one retry
  6 other Codex error (stderr tail included)
  7 invalid input (bad arguments, unknown model, unsupported effort, missing brief)
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

EXIT_OK = 0
EXIT_NOT_CONFIGURED = 2
EXIT_CODEX_UNAVAILABLE = 3
EXIT_TIMEOUT = 4
EXIT_MALFORMED = 5
EXIT_CODEX_ERROR = 6
EXIT_INVALID_INPUT = 7

SCRIPT_DIR = Path(__file__).resolve().parent
SCHEMA_PATH = SCRIPT_DIR / "schema" / "review.schema.json"
INSTRUCTIONS_PATH = SCRIPT_DIR / "prompts" / "reviewer-instructions.md"

SEVERITY_ORDER = ["critical", "major", "medium", "minor"]
BLOCKING_SEVERITIES = {"critical", "major", "medium"}
DEFAULT_TIMEOUT = 900
SMOKE_TIMEOUT = 300
RECOMMENDED_EFFORT = "high"
SLOW_EFFORTS = {"xhigh", "max", "ultra"}
INSTALL_HINT = (
    "Install the standalone Codex CLI (https://developers.openai.com/codex/cli), "
    "make sure `codex` is on PATH, then run `codex login`."
)

SMOKE_PROMPT = (
    "This is a connectivity smoke test for an external-reviewer setup. "
    "Do not run any commands and do not read any files. "
    'Return exactly: verdict "ACCEPTED", summary "smoke test ok", '
    "an empty issues array and an empty unverified array."
)

FOLLOWUP_PREAMBLE = (
    "# Follow-up review\n\n"
    "This is a follow-up review in the same thread. The rules, severity definitions, "
    "verdict rule and output format from the first message still apply. Re-read the "
    "current source before concluding: do not inherit conclusions from your earlier "
    "review, and say explicitly in `summary` which earlier issues are now resolved.\n"
)


class ReviewerError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message
        self.quota = False  # set by classify_failure for quota / rate-limit errors


# ---------------------------------------------------------------------------
# Paths, config and state


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "external-reviewer"


def config_path() -> Path:
    return config_dir() / "config.json"


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "external-reviewer"


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_config() -> dict:
    path = config_path()
    if not path.is_file():
        raise ReviewerError(
            EXIT_NOT_CONFIGURED,
            f"external-reviewer is not configured ({path} missing). Run /external-reviewer:setup.",
        )
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReviewerError(
            EXIT_NOT_CONFIGURED, f"Config {path} is unreadable ({exc}). Re-run /external-reviewer:setup."
        )
    codex = cfg.get("codex") if isinstance(cfg, dict) else None
    problems = []
    if not isinstance(cfg, dict) or cfg.get("version") != 1:
        problems.append("version must be 1")
    if isinstance(cfg, dict) and cfg.get("reviewer") != "codex":
        problems.append("reviewer must be 'codex' (the only implemented reviewer)")
    if not isinstance(codex, dict):
        problems.append("missing 'codex' section")
    else:
        if not isinstance(codex.get("bin"), str) or not codex.get("bin"):
            problems.append("codex.bin must be a path")
        if codex.get("model") is not None and not isinstance(codex.get("model"), str):
            problems.append("codex.model must be a string or null")
        if not isinstance(codex.get("effort"), str) or not codex.get("effort"):
            problems.append("codex.effort must be a string")
        t = codex.get("timeoutSeconds", DEFAULT_TIMEOUT)
        if not isinstance(t, int) or isinstance(t, bool) or t <= 0:
            problems.append("codex.timeoutSeconds must be a positive integer")
    if problems:
        raise ReviewerError(
            EXIT_NOT_CONFIGURED,
            f"Config {path} is invalid: {'; '.join(problems)}. Re-run /external-reviewer:setup.",
        )
    return cfg


def project_slug(cwd: Path) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", cwd.name).strip("-") or "root"
    digest = hashlib.sha1(str(cwd).encode("utf-8")).hexdigest()[:8]
    return f"{name}-{digest}"


def new_run_dir(slug: str) -> Path:
    base = state_dir() / "runs" / slug
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base.mkdir(parents=True, exist_ok=True)
    candidate = base / stamp
    n = 2
    while True:
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            candidate = base / f"{stamp}-{n}"
            n += 1


def thread_file(slug: str) -> Path:
    return state_dir() / "threads" / f"{slug}.json"


def load_thread(slug: str) -> str | None:
    path = thread_file(slug)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    tid = data.get("lastThreadId")
    return tid if isinstance(tid, str) and tid else None


def save_thread(slug: str, thread_id: str, cwd: Path) -> None:
    atomic_write_json(
        thread_file(slug), {"lastThreadId": thread_id, "cwd": str(cwd), "updated": utc_now_iso()}
    )


# ---------------------------------------------------------------------------
# Codex discovery and probing


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def resolve_codex(cli_bin: str | None = None, cfg: dict | None = None) -> tuple[str, str]:
    """Return (absolute path, source).

    Order: --bin flag, $EXTERNAL_REVIEWER_CODEX_BIN, configured codex.bin, `codex` on PATH.
    The first source that is set wins; if it does not point at an executable, fail
    instead of silently falling through, so a wrong explicit path is noticed.
    """
    candidates: list[tuple[str, str]] = []
    if cli_bin:
        candidates.append(("--bin", cli_bin))
    env_bin = os.environ.get("EXTERNAL_REVIEWER_CODEX_BIN")
    if env_bin:
        candidates.append(("EXTERNAL_REVIEWER_CODEX_BIN", env_bin))
    if cfg and isinstance(cfg.get("codex"), dict) and cfg["codex"].get("bin"):
        candidates.append(("config", cfg["codex"]["bin"]))
    for source, raw in candidates:
        path = Path(raw).expanduser()
        if _is_executable(path):
            return os.path.abspath(str(path)), source
        raise ReviewerError(
            EXIT_CODEX_UNAVAILABLE,
            f"Codex not found or not executable at {raw} (from {source}). "
            "Fix that path or re-run /external-reviewer:setup.",
        )
    found = shutil.which("codex")
    if found:
        return os.path.abspath(found), "PATH"
    raise ReviewerError(EXIT_CODEX_UNAVAILABLE, f"Codex CLI not found on PATH. {INSTALL_HINT}")


def _run(argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise ReviewerError(EXIT_CODEX_UNAVAILABLE, f"Cannot execute {argv[0]}. {INSTALL_HINT}")
    except PermissionError:
        raise ReviewerError(EXIT_CODEX_UNAVAILABLE, f"Permission denied executing {argv[0]}.")
    except subprocess.TimeoutExpired:
        raise ReviewerError(
            EXIT_TIMEOUT,
            f"`{' '.join(argv[1:])}` did not finish within {timeout}s (a fixed limit; --timeout does not apply).",
        )
    except OSError as exc:  # e.g. ENOEXEC: the path is executable but not a runnable program
        raise ReviewerError(EXIT_CODEX_UNAVAILABLE, f"Cannot execute {argv[0]}: {exc}. {INSTALL_HINT}")


def codex_version(bin_path: str) -> str:
    proc = _run([bin_path, "--version"], timeout=60)
    out = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    if proc.returncode != 0 or not out:
        raise ReviewerError(
            EXIT_CODEX_UNAVAILABLE, f"`{bin_path} --version` failed (exit {proc.returncode}): {tail(proc.stderr)}"
        )
    return out.splitlines()[0]


def check_login(bin_path: str) -> str:
    proc = _run([bin_path, "login", "status"], timeout=60)
    text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    low = text.lower()
    if proc.returncode == 0 and "logged in" in low and "not logged in" not in low:
        return text.splitlines()[0]
    raise ReviewerError(
        EXIT_CODEX_UNAVAILABLE,
        f"Codex is not logged in ({tail(text) or 'no output'}). Run: ! \"{bin_path}\" login",
    )


def load_catalog(bin_path: str) -> list[dict]:
    proc = _run([bin_path, "debug", "models"], timeout=120)
    if proc.returncode != 0:
        raise ReviewerError(
            EXIT_CODEX_ERROR, f"`codex debug models` failed (exit {proc.returncode}): {tail(proc.stderr)}"
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ReviewerError(EXIT_CODEX_ERROR, f"`codex debug models` returned invalid JSON: {exc}")
    models = data.get("models") if isinstance(data, dict) else data
    if not isinstance(models, list):
        raise ReviewerError(EXIT_CODEX_ERROR, "`codex debug models` has no models list.")
    return [m for m in models if isinstance(m, dict) and isinstance(m.get("slug"), str)]


def model_efforts(entry: dict) -> list[str]:
    levels = entry.get("supported_reasoning_levels") or []
    out = []
    for lvl in levels:
        if isinstance(lvl, dict) and isinstance(lvl.get("effort"), str):
            out.append(lvl["effort"])
        elif isinstance(lvl, str):
            out.append(lvl)
    return out


def listed_models(catalog: list[dict]) -> list[dict]:
    return [m for m in catalog if m.get("visibility", "list") == "list"]


def model_family(slug: str) -> str:
    """gpt-6-luna -> gpt-6, gpt-5.6-terra -> gpt-5.6, gpt-4o-mini -> gpt-4o, foo-bar-baz -> foo-bar, o3 -> o3."""
    m = re.match(r"^(.*?\d+(?:\.\d+)*[a-z]?)(?:-|$)", slug)
    if m:
        return m.group(1)
    parts = slug.split("-")
    return "-".join(parts[:-1]) if len(parts) > 1 else slug


def validate_model_effort(catalog: list[dict], model: str | None, effort: str) -> None:
    if model:
        entry = next((m for m in catalog if m["slug"] == model), None)
        if entry is None:
            names = ", ".join(m["slug"] for m in listed_models(catalog)) or "none"
            raise ReviewerError(EXIT_INVALID_INPUT, f"Unknown Codex model '{model}'. Listed models: {names}.")
        levels = model_efforts(entry)
        if levels and effort not in levels:
            raise ReviewerError(
                EXIT_INVALID_INPUT,
                f"Effort '{effort}' is not supported by {model}. Supported: {', '.join(levels)}.",
            )
    else:
        union: list[str] = []
        for m in listed_models(catalog):
            for lvl in model_efforts(m):
                if lvl not in union:
                    union.append(lvl)
        if union and effort not in union:
            raise ReviewerError(
                EXIT_INVALID_INPUT,
                f"Effort '{effort}' is not supported by any listed model. Supported: {', '.join(union)}.",
            )


# ---------------------------------------------------------------------------
# Schema validation and verdict normalisation


def _type_ok(value, t: str) -> bool:
    return {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "null": value is None,
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
    }.get(t, False)


def validate_schema(value, schema: dict, path: str = "$") -> list[str]:
    errors: list[str] = []
    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        if not any(_type_ok(value, x) for x in types):
            return [f"{path}: expected {'/'.join(types)}, got {type(value).__name__}"]
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in {schema['enum']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required '{key}'")
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    errors.append(f"{path}: unexpected property '{key}'")
        for key, sub in props.items():
            if key in value:
                errors.extend(validate_schema(value[key], sub, f"{path}.{key}"))
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            errors.extend(validate_schema(item, schema["items"], f"{path}[{i}]"))
    return errors


def load_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def normalize_review(review: dict) -> tuple[dict, str | None]:
    """Enforce: ACCEPTED iff no medium-or-higher issue. Sort issues by severity."""
    review = dict(review)
    issues = sorted(
        review.get("issues", []),
        key=lambda i: SEVERITY_ORDER.index(i["severity"]) if i.get("severity") in SEVERITY_ORDER else 99,
    )
    review["issues"] = issues
    blocking = [i for i in issues if i.get("severity") in BLOCKING_SEVERITIES]
    note = None
    if review.get("verdict") == "ACCEPTED" and blocking:
        review["verdict"] = "ISSUES"
        note = (
            f"Reviewer said ACCEPTED but listed {len(blocking)} issue(s) of severity medium or higher; "
            "verdict normalised to ISSUES."
        )
    elif review.get("verdict") == "ISSUES" and not blocking:
        review["verdict"] = "ACCEPTED"
        note = "Reviewer said ISSUES but listed no issue of severity medium or higher; verdict normalised to ACCEPTED."
    return review, note


# ---------------------------------------------------------------------------
# Running Codex


def tail(text: str | None, lines: int = 12) -> str:
    if not text:
        return ""
    return "\n".join(text.strip().splitlines()[-lines:])


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    # Always sweep the group: Codex exiting on SIGTERM can leave tool commands it spawned
    # (same process group) still running.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _kill_tree_shielded(proc: subprocess.Popen) -> None:
    """_kill_tree with SIGINT/SIGTERM/SIGHUP ignored, so a second signal can't abort the
    cleanup before the SIGKILL escalation."""
    saved = {}
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            saved[sig] = signal.signal(sig, signal.SIG_IGN)
        except (ValueError, OSError):
            pass
    try:
        _kill_tree(proc)
    finally:
        for sig, handler in saved.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError, TypeError):
                pass


def run_codex(argv, prompt_path: Path, cwd: Path, timeout: int, events_path: Path, stderr_path: Path):
    """Run Codex with the prompt on stdin. Returns (returncode or None on timeout, seconds)."""
    start = time.monotonic()
    with open(prompt_path, "rb") as stdin, open(events_path, "wb") as out, open(stderr_path, "wb") as err:
        try:
            proc = subprocess.Popen(argv, stdin=stdin, stdout=out, stderr=err, cwd=str(cwd), start_new_session=True)
        except OSError as exc:  # missing, not permitted, or not a runnable program (ENOEXEC)
            raise ReviewerError(EXIT_CODEX_UNAVAILABLE, f"Cannot execute {argv[0]}: {exc}. {INSTALL_HINT}")
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree_shielded(proc)
            return None, time.monotonic() - start
        except BaseException:
            # Codex runs in its own session, so a SIGINT/SIGTERM sent to us never reaches it.
            _kill_tree_shielded(proc)
            raise
    return rc, time.monotonic() - start


def parse_events(events_path: Path) -> dict:
    info: dict = {"thread_id": None, "usage": None, "errors": [], "turn_failed": False, "fatal_errors": []}
    try:
        lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return info
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = ev.get("type")
        if etype == "thread.started" and ev.get("thread_id"):
            info["thread_id"] = ev["thread_id"]
        elif etype == "turn.completed" and isinstance(ev.get("usage"), dict):
            info["usage"] = ev["usage"]
        elif etype in ("error", "turn.failed"):
            msg = ev.get("message")
            if not msg and isinstance(ev.get("error"), dict):
                msg = ev["error"].get("message")
            info["errors"].append(str(msg or ev))
            if etype == "turn.failed":
                info["turn_failed"] = True
                info["fatal_errors"].append(str(msg or ev))
    return info


# Matched only against the decisive failure text (see _decisive_text), never against every
# line Codex printed: incidental mentions ("at line 401", "Reconnecting... rate limit") must
# not turn into "run codex login" or "quota hit". Bare status numbers need HTTP-ish context.
AUTH_PATTERN = re.compile(
    r"not logged in|unauthori[sz]ed|authentication (?:failed|failure|required|error)"
    r"|(?:log|sign) ?in again|token (?:has |was )?(?:expired|already used)"
    r"|\b(?:status|http|code)\W{0,3}401\b",
    re.I,
)
QUOTA_PATTERN = re.compile(
    r"usage[ _-]limit|rate[ _-]limit(?:ed|[ _-](?:exceeded|reached|hit))|too many requests"
    r"|quota[ _-](?:exceeded|reached|exhausted)|exceeded your (?:current )?quota|insufficient_quota"
    r"|\b(?:status|http|code)\W{0,3}429\b",
    re.I,
)
# Codex's transient retry notices ("Reconnecting... 2/5 (rate limit exceeded)"). They are never
# the decisive failure, even when they happen to be the last error event or stderr line.
RECONNECT_PATTERN = re.compile(r"^\W*(?:\w+:\s*)?reconnecting\b", re.I)
ERRORISH_PATTERN = re.compile(r"\b(?:error|panic|fatal|failed|failure|exception|traceback)\b", re.I)


def _decisive_text(rc: int, stderr_text: str, events: dict) -> str:
    """The text that actually explains the failure.

    Always the failed turn's message(s). For a non-zero exit, also the last non-reconnect error
    event and the last non-reconnect lines of stderr (where the CLI prints its final error).
    Earlier error events and reconnect notices are deliberately ignored.
    """
    parts = list(events.get("fatal_errors", []))
    if rc != 0:
        errors = events.get("errors", [])
        last = next((e for e in reversed(errors) if not RECONNECT_PATTERN.match(e)), None)
        lines = [l for l in (stderr_text or "").splitlines() if l.strip() and not RECONNECT_PATTERN.match(l)]
        if not parts and not last and not lines:
            # Nothing but reconnect notices: they are then the only evidence (e.g. retries
            # exhausted on a rate limit), so keep them rather than hide a quota error.
            last = errors[-1] if errors else None
            lines = (stderr_text or "").splitlines()
        if last and last not in parts:  # a turn.failed message is in both lists
            parts.append(last)
        parts.append("\n".join(lines[-8:]))
    return "\n".join(p for p in parts if p)


def _terminal_rate_limit_reconnect(stderr_text: str, events: dict) -> str:
    """A rate-limit reconnect notice that ended its channel, or ''.

    Judged by position within each channel (error events, stderr): the notice counts only
    when nothing but other reconnect notices follows it there, so a recovered rate limit
    followed by the real error (e.g. "session not found") is not mistaken for quota, and
    whatever came before it (banners, warnings) is ignored. Lines in the other channel
    have no reliable order relative to it, so they must not read like an error.
    """
    errors = [e for e in events.get("errors", []) if e.strip()]
    lines = [l for l in (stderr_text or "").splitlines() if l.strip()]
    for own, other in ((errors, lines), (lines, errors)):
        if not own or not RECONNECT_PATTERN.match(own[-1]) or not QUOTA_PATTERN.search(own[-1]):
            continue
        rest = "\n".join(x for x in other if not RECONNECT_PATTERN.match(x))
        if not ERRORISH_PATTERN.search(rest):
            return own[-1]
    return ""


def classify_failure(rc: int, stderr_text: str, events: dict) -> ReviewerError:
    decisive = _decisive_text(rc, stderr_text, events)
    detail = decisive.strip() or tail((stderr_text or "") + "\n" + "\n".join(events.get("errors", [])), 8)
    detail = detail or f"exit code {rc}"
    if AUTH_PATTERN.search(decisive):
        return ReviewerError(EXIT_CODEX_UNAVAILABLE, f"Codex authentication failed. Run `codex login`. Details:\n{detail}")
    reconnect_quota = (
        _terminal_rate_limit_reconnect(stderr_text, events)
        if rc != 0 and not events.get("fatal_errors")
        else ""
    )
    if QUOTA_PATTERN.search(decisive) or reconnect_quota:
        # A rate-limit reconnect notice that ended the output also counts (see
        # _terminal_rate_limit_reconnect): otherwise a --followup would fall back to a fresh
        # run that spends quota again.
        if reconnect_quota and reconnect_quota not in detail:
            detail += "\n" + reconnect_quota
        err = ReviewerError(EXIT_CODEX_ERROR, f"Codex quota or rate limit hit; try again later. Details:\n{detail}")
        err.quota = True
        return err
    if rc == 0:
        return ReviewerError(EXIT_CODEX_ERROR, f"Codex reported a failed turn. Details:\n{detail}")
    return ReviewerError(EXIT_CODEX_ERROR, f"Codex exited with code {rc}. Details:\n{detail}")


def read_output(out_path: Path, schema: dict) -> tuple[dict | None, str | None]:
    try:
        raw = out_path.read_text(encoding="utf-8")
    except OSError:
        return None, "output file missing"
    except UnicodeDecodeError as exc:
        return None, f"output is not valid UTF-8 ({exc})"
    if not raw.strip():
        return None, "output file empty"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"output is not JSON ({exc})"
    errors = validate_schema(data, schema)
    if errors:
        return None, "output does not match schema: " + "; ".join(errors[:5])
    return data, None


def exec_argv(bin_path, cwd: Path, model, effort, out_path: Path, ephemeral: bool) -> list[str]:
    argv = [
        bin_path, "exec",
        "-s", "read-only",
        "--skip-git-repo-check",
        "-C", str(cwd),
        "--json",
        "--output-schema", str(SCHEMA_PATH),
        "-o", str(out_path),
        "-c", f"model_reasoning_effort={json.dumps(effort)}",
    ]
    if model:
        argv += ["-m", model]
    if ephemeral:
        argv.append("--ephemeral")
    argv.append("-")
    return argv


def resume_argv(bin_path, thread_id: str, model, effort, out_path: Path) -> list[str]:
    argv = [
        bin_path, "exec", "resume",
        "-c", 'sandbox_mode="read-only"',
        "--skip-git-repo-check",
        "--json",
        "--output-schema", str(SCHEMA_PATH),
        "-o", str(out_path),
        "-c", f"model_reasoning_effort={json.dumps(effort)}",
    ]
    if model:
        argv += ["-m", model]
    argv += [thread_id, "-"]
    return argv


# ---------------------------------------------------------------------------
# Smoke test


def smoke_test(bin_path: str, model, effort: str, timeout: int = SMOKE_TIMEOUT) -> dict:
    schema = load_schema()
    with tempfile.TemporaryDirectory(prefix="external-reviewer-smoke-") as tmp:
        tmpdir = Path(tmp)
        prompt = tmpdir / "prompt.md"
        prompt.write_text(SMOKE_PROMPT, encoding="utf-8")
        out = tmpdir / "last-message.json"
        events = tmpdir / "events.jsonl"
        stderr = tmpdir / "stderr.txt"
        work = tmpdir / "work"
        work.mkdir()
        argv = exec_argv(bin_path, work, model, effort, out, ephemeral=True)
        rc, seconds = run_codex(argv, prompt, work, timeout, events, stderr)
        if rc is None:
            raise ReviewerError(
                EXIT_TIMEOUT,
                f"Smoke test did not finish within {timeout}s (a fixed limit; --timeout does not apply); "
                "Codex was killed.",
            )
        ev = parse_events(events)
        if rc != 0:
            raise classify_failure(rc, stderr.read_text(encoding="utf-8", errors="replace"), ev)
        review, err = read_output(out, schema)
        if review is None and ev.get("turn_failed"):
            # Same rule as a review: a failed turn is fatal and classified; a non-fatal `error`
            # event (e.g. a reconnect) leaves this a malformed-output failure.
            raise classify_failure(rc, stderr.read_text(encoding="utf-8", errors="replace"), ev)
        if review is None:
            raise ReviewerError(EXIT_MALFORMED, f"Smoke test output was malformed: {err}.")
        if review.get("verdict") != "ACCEPTED" or review.get("issues"):
            raise ReviewerError(
                EXIT_MALFORMED, f"Smoke test returned an unexpected result: {json.dumps(review)[:300]}"
            )
        return {"seconds": round(seconds, 1), "usage": ev.get("usage")}


# ---------------------------------------------------------------------------
# Commands


def _usage_str(usage) -> str:
    if not isinstance(usage, dict):
        return "usage n/a"
    return f"tokens in {usage.get('input_tokens', '?')} / out {usage.get('output_tokens', '?')}"


def cmd_setup(args) -> int:
    modes = sum(bool(x) for x in (args.check, args.probe, args.effort))
    if modes != 1:
        raise ReviewerError(
            EXIT_INVALID_INPUT,
            "setup needs exactly one of: --check, --probe, or --effort E with --model M / --default-model.",
        )
    if (args.check or args.probe) and (args.model or args.default_model or args.timeout is not None):
        raise ReviewerError(
            EXIT_INVALID_INPUT,
            "--model, --default-model and --timeout only apply when saving a config (with --effort E).",
        )
    if args.probe:
        return setup_probe(args)
    if args.check:
        return setup_check(args)
    return setup_save(args)


def setup_probe(args) -> int:
    bin_path, source = resolve_codex(args.bin, None)
    version = codex_version(bin_path)
    login = check_login(bin_path)
    catalog = load_catalog(bin_path)
    families: dict[str, list[dict]] = {}
    for m in listed_models(catalog):
        families.setdefault(model_family(m["slug"]), []).append(
            {
                "slug": m["slug"],
                "displayName": m.get("display_name") or m["slug"],
                "efforts": model_efforts(m),
                "defaultEffort": m.get("default_reasoning_level"),
            }
        )
    print(
        json.dumps(
            {
                "bin": bin_path,
                "source": source,
                "version": version,
                "login": login,
                "families": families,
                "recommendedEffort": RECOMMENDED_EFFORT,
                "slowEfforts": sorted(SLOW_EFFORTS),
                "existingConfig": str(config_path()) if config_path().is_file() else None,
            },
            indent=2,
        )
    )
    return EXIT_OK


def _print_setup_summary(bin_path, version, login, model, effort, smoke, saved: Path) -> None:
    print(f"Codex path:     {bin_path}")
    print(f"Codex version:  {version}")
    print(f"Login:          {login}")
    print(f"Model:          {model or 'Codex default (no -m)'}")
    print(f"Effort:         {effort}")
    print(f"Smoke test:     passed in {smoke['seconds']}s ({_usage_str(smoke.get('usage'))})")
    print(f"Config:         {saved}")


def setup_save(args) -> int:
    if bool(args.model) == bool(args.default_model):
        raise ReviewerError(EXIT_INVALID_INPUT, "Pass exactly one of --model M or --default-model.")
    if args.timeout is not None and args.timeout <= 0:
        raise ReviewerError(EXIT_INVALID_INPUT, "--timeout must be positive.")
    bin_path, _ = resolve_codex(args.bin, None)
    version = codex_version(bin_path)
    login = check_login(bin_path)
    model = None if args.default_model else args.model
    validate_model_effort(load_catalog(bin_path), model, args.effort)
    smoke = smoke_test(bin_path, model, args.effort)
    cfg = {
        "version": 1,
        "reviewer": "codex",
        "codex": {
            "bin": bin_path,
            "model": model,
            "effort": args.effort,
            "timeoutSeconds": args.timeout or DEFAULT_TIMEOUT,
        },
        "verified": {"at": utc_now_iso(), "codexVersion": version, "smokeLatencySeconds": smoke["seconds"]},
    }
    atomic_write_json(config_path(), cfg)
    _print_setup_summary(bin_path, version, login, model, args.effort, smoke, config_path())
    if args.effort in SLOW_EFFORTS:
        print(f"Note: effort '{args.effort}' is slow and uses quota faster.")
    return EXIT_OK


def setup_check(args) -> int:
    cfg = load_config()
    bin_path, source = resolve_codex(args.bin, cfg)
    version = codex_version(bin_path)
    login = check_login(bin_path)
    model = cfg["codex"].get("model")
    effort = cfg["codex"]["effort"]
    validate_model_effort(load_catalog(bin_path), model, effort)
    smoke = smoke_test(bin_path, model, effort)
    configured = os.path.abspath(str(Path(cfg["codex"]["bin"]).expanduser()))
    if source != "config" and bin_path == configured:
        source = "config"  # --bin or the env var named the configured binary itself
    if source == "config":
        # Only stamp `verified` when the configured binary is the one that passed.
        cfg["verified"] = {"at": utc_now_iso(), "codexVersion": version, "smokeLatencySeconds": smoke["seconds"]}
        atomic_write_json(config_path(), cfg)
    _print_setup_summary(bin_path, version, login, model, effort, smoke, config_path())
    if source != "config":
        print(
            f"Note: this checked {bin_path} (from {source}), not the configured codex.bin "
            f"{cfg['codex']['bin']}, so the saved config was not updated. "
            + (
                "Reviews also use that binary while EXTERNAL_REVIEWER_CODEX_BIN is set."
                if source == "EXTERNAL_REVIEWER_CODEX_BIN"
                else "Reviews use it only when they are passed the same --bin."
            )
        )
    return EXIT_OK


def build_prompt(brief: str, followup: bool) -> str:
    if followup:
        return f"{FOLLOWUP_PREAMBLE}\n# Brief\n\n{brief.strip()}\n"
    instructions = INSTRUCTIONS_PATH.read_text(encoding="utf-8").strip()
    return f"{instructions}\n\n---\n\n# Brief\n\n{brief.strip()}\n"


def _cell(value) -> str:
    return " ".join(str(value).split()).replace("|", "\\|")


def render(result: dict) -> str:
    meta = result.get("meta", {})
    lines = [f"## External review: {result['verdict']}", ""]
    lines.append(
        f"Reviewer: codex ({meta.get('model') or 'default model'}, effort {meta.get('effort')})"
        f" · {meta.get('durationSeconds')}s · thread {meta.get('threadId') or 'n/a'}"
        + (" · follow-up" if meta.get("followup") else "")
    )
    lines += ["", "**Reviewer's comment:** " + result.get("summary", "").strip(), ""]
    issues = result.get("issues", [])
    if issues:
        lines += ["| Severity | ID | Issue | Location |", "|---|---|---|---|"]
        for i in issues:
            lines.append(
                f"| {i['severity']} | {_cell(i['id'])} | {_cell(i.get('title', ''))} | {_cell(i.get('location') or '-')} |"
            )
        lines.append("")
        for i in issues:
            lines.append(f"**{i['id']} [{i['severity']}] {i.get('title', '')}** ({i.get('location') or 'no location'})")
            lines.append(f"- Evidence: {i.get('evidence', '').strip()}")
            lines.append(f"- Recommendation: {i.get('recommendation', '').strip()}")
            lines.append("")
    else:
        lines += ["No issues listed.", ""]
    unverified = result.get("unverified", [])
    lines.append("**Unverified:**" if unverified else "**Unverified:** none")
    lines += [f"- {u}" for u in unverified]
    if meta.get("normalization"):
        lines += ["", f"Note: {meta['normalization']}"]
    if meta.get("followupNote"):
        lines += ["", f"Note: {meta['followupNote']}"]
    lines += ["", f"Run folder: {meta.get('runDir')}", f"RESULT_JSON: {meta.get('resultPath')}"]
    return "\n".join(lines)


def cmd_review(args) -> int:
    cfg = load_config()
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise ReviewerError(EXIT_INVALID_INPUT, f"--cwd {args.cwd} is not a directory.")
    brief_path = Path(args.brief).expanduser()
    try:
        brief = brief_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReviewerError(EXIT_INVALID_INPUT, f"Cannot read brief {args.brief}: {exc}")
    if not brief.strip():
        raise ReviewerError(EXIT_INVALID_INPUT, f"Brief {args.brief} is empty.")
    timeout = args.timeout if args.timeout is not None else cfg["codex"].get("timeoutSeconds", DEFAULT_TIMEOUT)
    if timeout <= 0:
        raise ReviewerError(EXIT_INVALID_INPUT, "--timeout must be positive.")
    model = args.model if args.model is not None else cfg["codex"].get("model")
    effort = args.effort if args.effort is not None else cfg["codex"]["effort"]

    bin_path, _ = resolve_codex(args.bin, cfg)
    check_login(bin_path)
    validate_model_effort(load_catalog(bin_path), model, effort)

    slug = project_slug(cwd)
    run_dir = new_run_dir(slug)
    (run_dir / "brief.md").write_text(brief, encoding="utf-8")

    thread_id = None
    followup_note = None
    if args.followup:
        thread_id = load_thread(slug)
        if not thread_id:
            followup_note = "--followup requested but no previous thread exists for this project; ran a fresh review."
    prompt_path = run_dir / "prompt.md"
    prompt_path.write_text(build_prompt(brief, followup=bool(thread_id)), encoding="utf-8")

    schema = load_schema()
    review = None
    ev: dict = {}
    seconds = 0.0
    total_seconds = 0.0
    total_usage: dict | None = None
    runs = 0
    malformed = None
    attempt = 0
    resume_failed_from = None
    while attempt < 2:
        attempt += 1
        runs += 1
        suffix = ("" if attempt == 1 else "-retry") + ("-fresh" if resume_failed_from else "")
        out = run_dir / f"last-message{suffix}.json"
        events = run_dir / f"events{suffix}.jsonl"
        stderr = run_dir / f"stderr{suffix}.txt"
        if thread_id:
            argv = resume_argv(bin_path, thread_id, model, effort, out)
        else:
            argv = exec_argv(bin_path, cwd, model, effort, out, ephemeral=False)
        rc, seconds = run_codex(argv, prompt_path, cwd, timeout, events, stderr)
        total_seconds += seconds
        if rc is None:
            fallback = f" (This was the fresh fallback review. {followup_note})" if resume_failed_from else ""
            raise ReviewerError(
                EXIT_TIMEOUT,
                f"Codex did not finish within {timeout}s and was killed.{fallback} Run folder: {run_dir}",
            )
        ev = parse_events(events)
        if isinstance(ev.get("usage"), dict):
            total_usage = dict(total_usage or {})
            for k, v in ev["usage"].items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    total_usage[k] = total_usage.get(k, 0) + v
        review, malformed = read_output(out, schema) if rc == 0 else (None, None)
        stderr_text = stderr.read_text(encoding="utf-8", errors="replace")
        # A failed turn can still exit 0. Only a real turn.failed is fatal there (no "malformed"
        # retry, which would retry quota errors); a non-fatal `error` event alone still gets the
        # normal malformed-output retry.
        failed_turn = rc == 0 and review is None and bool(ev.get("turn_failed"))
        if rc != 0 or failed_turn:
            err = classify_failure(rc, stderr_text, ev)
            if thread_id and attempt == 1 and err.code == EXIT_CODEX_ERROR and not err.quota:
                # The saved thread could not be resumed (e.g. the Codex session was pruned):
                # run one fresh review instead. The saved thread is only replaced once that
                # fresh review succeeds, so a transient outage doesn't lose it.
                resume_failed_from = thread_id
                thread_id = None
                followup_note = (
                    f"Resuming thread {resume_failed_from} failed ({tail(err.message, 1)}); "
                    "ran a fresh review instead."
                )
                # Keep prompt.md as the follow-up prompt that was actually sent to the resume.
                prompt_path = run_dir / "prompt-fresh.md"
                prompt_path.write_text(build_prompt(brief, followup=False), encoding="utf-8")
                attempt = 0
                continue
            if resume_failed_from:
                err.message += f"\n(This was the fresh fallback review. {followup_note})"
            err.message += f"\nRun folder: {run_dir}"
            raise err
        if review is not None:
            break
    if review is None:
        fallback = f" (This was the fresh fallback review. {followup_note})" if resume_failed_from else ""
        raise ReviewerError(
            EXIT_MALFORMED, f"Codex output was malformed twice ({malformed}).{fallback} Run folder: {run_dir}"
        )

    final_thread = ev.get("thread_id") or thread_id
    if final_thread:
        save_thread(slug, final_thread, cwd)
    review, note = normalize_review(review)
    result_path = run_dir / "result.json"
    result = dict(review)
    result["meta"] = {
        "reviewer": "codex",
        "model": model,
        "effort": effort,
        "threadId": final_thread,
        "followup": bool(thread_id),
        "resumedThreadId": thread_id,
        "resumeFailedThreadId": resume_failed_from,
        "followupNote": followup_note,
        "normalization": note,
        "usage": total_usage,
        "durationSeconds": round(total_seconds, 1),
        "attempts": runs,
        "cwd": str(cwd),
        "runDir": str(run_dir),
        "resultPath": str(result_path),
        "at": utc_now_iso(),
    }
    atomic_write_json(result_path, result)
    print(render(result))
    return EXIT_OK


# ---------------------------------------------------------------------------
# CLI


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # exit 7 instead of argparse's 2 (2 means "not configured")
        self.print_usage(sys.stderr)
        print(f"ERROR: {message}", file=sys.stderr)
        sys.exit(EXIT_INVALID_INPUT)


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="reviewer.py", description="external-reviewer: advisor-style review by Codex.")
    sub = p.add_subparsers(dest="command", parser_class=_Parser)
    sub.required = True

    s = sub.add_parser("setup", help="probe, configure or re-check Codex")
    s.add_argument("--check", action="store_true", help="re-verify the saved config with a smoke test")
    s.add_argument("--probe", action="store_true", help="locate Codex, check login, list models as JSON")
    s.add_argument("--model", help="Codex model slug to save")
    s.add_argument("--default-model", action="store_true", help="use Codex's default model (no -m)")
    s.add_argument("--effort", help="reasoning effort to save")
    s.add_argument("--timeout", type=int, help=f"review timeout in seconds to save (default {DEFAULT_TIMEOUT})")
    s.add_argument("--bin", help="explicit path to the codex executable")
    s.set_defaults(func=cmd_setup)

    r = sub.add_parser("review", help="run a read-only review")
    r.add_argument("--brief", required=True, help="path to the brief (Markdown)")
    r.add_argument("--cwd", required=True, help="project root Codex should inspect")
    r.add_argument("--followup", action="store_true", help="resume this project's last review thread")
    r.add_argument("--model", help="override the configured model for this call")
    r.add_argument("--effort", help="override the configured effort for this call")
    r.add_argument(
        "--timeout", type=int,
        help="override the configured timeout (seconds, per Codex run; a review makes at most 3 runs)",
    )
    r.add_argument("--bin", help="explicit path to the codex executable")
    r.set_defaults(func=cmd_review)
    return p


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    # A non-UTF-8 stdout (e.g. an ASCII locale) must not turn a finished review into a traceback.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    for sig in (signal.SIGTERM, signal.SIGHUP):
        # Keep an inherited SIG_IGN (e.g. under nohup), so a detached review survives a hangup.
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, _interrupt)
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ReviewerError as exc:
        print(f"ERROR: {exc.message}", file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        print("ERROR: interrupted", file=sys.stderr)
        return EXIT_CODEX_ERROR
    except OSError as exc:
        # e.g. an unwritable state/config directory: keep to the exit-code contract (no traceback, no exit 1).
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_CODEX_ERROR


if __name__ == "__main__":
    sys.exit(main())
