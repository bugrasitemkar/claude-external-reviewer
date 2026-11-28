# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Claude Code plugin (`external-reviewer`) that gives Claude an advisor-style external review by the standalone Codex CLI. There is no build step and there are no dependencies, only stdlib Python 3.

## Commands

```bash
python3 -m unittest discover -s tests                                   # all offline tests (fake codex, no quota)
python3 -m unittest tests.test_reviewer.ReviewTests.test_followup_resumes_last_thread   # one test
claude plugin validate .                                                 # plugin + marketplace manifests
python3 scripts/reviewer.py setup --check                                # live: smoke test with saved config
python3 scripts/reviewer.py review --brief tests/fixtures/planted-bug.brief.md --cwd tests/fixtures/planted-bug --effort low   # live
claude --plugin-dir .                                                    # load the working copy in a session
```

Live commands spend the user's Codex quota. Prefer the offline tests, and use `--effort low` for live checks.

## Architecture

- **Skills orchestrate; `scripts/reviewer.py` does all the deterministic work.** That covers Codex discovery, login and catalog checks, model and effort validation, building the prompt, running `codex exec`, timeouts and kill, schema validation, the one retry on malformed output, verdict normalisation, artifacts and rendering.
  - `skills/external-reviewer/SKILL.md`: model-invocable. Claude writes a brief, runs `reviewer.py review` in the background, then presents and weighs the result.
  - `skills/setup/SKILL.md`: user-only (`disable-model-invocation: true`). It runs `setup --probe`, asks the model family, variant and effort with AskUserQuestion, then runs `setup --model/--default-model --effort`, which smoke-tests and saves.
- **The Codex call:**
  - A fresh review is `codex exec -s read-only --skip-git-repo-check -C <cwd> --json --output-schema scripts/schema/review.schema.json -o <file> -c model_reasoning_effort="<e>" [-m <model>] -`, with the prompt on stdin.
  - `--followup` uses `codex exec resume <thread_id>`. That subcommand has no `-s` or `-C`, so the script passes `-c sandbox_mode="read-only"` and runs it with `cwd=<project>`.
  - Setup smoke tests add `--ephemeral`; reviews don't, so they can be resumed.
- **The prompt:** `scripts/prompts/reviewer-instructions.md` plus the brief. Follow-ups send a short preamble instead, because the instructions are already in the thread.
- **The schema** must stay OpenAI-strict-compatible: every object has `additionalProperties: false`, and every property is listed in `required` (use `["string","null"]` for optional values). `UnitTests.test_schema_is_strict_mode_compatible` guards this.
- **Verdict rule:** `ACCEPTED` iff no issue is `medium`, `major` or `critical`. `normalize_review` enforces it in both directions.
- **Config:** `${XDG_CONFIG_HOME:-~/.config}/external-reviewer/config.json`, written atomically and only after a passing smoke test.
- **State:** `${XDG_STATE_HOME:-~/.local/state}/external-reviewer/`.
  - `runs/<project-slug>/<ts>/` holds `brief.md`, `prompt.md` (as sent), `events*.jsonl`, `stderr*.txt`, `last-message*.json` and `result.json`. The `-retry` suffix marks the malformed-output retry. The `-fresh` suffix and `prompt-fresh.md` mark the fallback after a failed `--followup` resume.
  - `threads/<slug>.json` holds the last thread id, for `--followup`.
- **Codex binary precedence:** `--bin` > `$EXTERNAL_REVIEWER_CODEX_BIN` > config `codex.bin` > `codex` on PATH. A set-but-bogus path is an error, not a fallthrough. Only the standalone CLI is supported.
- **Exit codes** are a contract with the review skill's table: 0 ok, 2 not configured, 3 Codex missing or not logged in, 4 timeout, 5 malformed twice, 6 other Codex error (including quota), 7 invalid input. argparse errors are remapped to 7, because 2 means "not configured". If you change a code, update the review skill, the README and the tests together.

## Tests

`tests/fake_codex.py` stands in for the Codex CLI (`--version`, `login status`, `debug models`, `exec`, `exec resume`), driven by `FAKE_CODEX_*` env vars. Each test runs `reviewer.py` in a subprocess with an isolated `PATH`, `XDG_CONFIG_HOME` and `XDG_STATE_HOME`. `tests/fixtures/planted-bug` and `tests/fixtures/clean`, with their `*.brief.md`, are for live end-to-end checks only.

## Provenance

This repo is derived from TandemKit (MIT). The original copyright line stays in `LICENSE`, and the credit is in the README's Acknowledgements section.
