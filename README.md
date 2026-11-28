# external-reviewer

**A second pair of eyes for Claude Code.** Before Claude commits to an approach, and again before it calls the work done, it asks a reviewer from a different model family, [OpenAI Codex](https://developers.openai.com/codex/cli), to check it.

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3 stdlib](https://img.shields.io/badge/python-3%20stdlib%20only-informational)
![Claude Code plugin](https://img.shields.io/badge/Claude%20Code-plugin-orange)

A single agent tends to anchor on its own work and stop early. external-reviewer gives Claude an advisor-style reviewer:
- It is **independent**: a different model, with no access to Claude's reasoning.
- It is **grounded**: it reads your actual project, read-only.
- It is **structured**: it returns a verdict you can act on.

```
 Claude  ──writes a brief──▶  reviewer.py  ──codex exec (read-only)──▶  Codex
   ▲      (goal, what changed,              (schema-validated JSON,       │
   │       what to verify)                   timeout, retry, cleanup)     │
   └──── ACCEPTED / ISSUES + comment + minor·medium·major·critical ◀──────┘
```

What comes back:
- **`ACCEPTED`** or **`ISSUES`**. The verdict is `ISSUES` whenever anything is medium or worse.
- **The reviewer's own comment**, its opinion of the work, not a recap.
- **Issues**, each classified **minor**, **medium**, **major** or **critical**, with a `path:line` location, the evidence it saw and a recommendation.
- **Unverified items**: what it couldn't check, and why. A gap is reported, never quietly passed.

## Requirements

- **Claude Code**
- **The standalone Codex CLI**, with `codex` on your `PATH`, logged in (`codex login`). The Codex bundled inside the ChatGPT desktop app is not supported.
- **python3** (standard library only; nothing to `pip install`)

## Install

Inside Claude Code:

```
/plugin marketplace add bugrasitemkar/claude-external-reviewer
/plugin install external-reviewer@claude-external-reviewer
/external-reviewer:setup
```

From a local clone instead:

```
/plugin marketplace add /path/to/claude-external-reviewer
/plugin install external-reviewer@claude-external-reviewer
```

Or load it for a single session without installing:

```bash
claude --plugin-dir /path/to/claude-external-reviewer
```

## Setup

```
/external-reviewer:setup
```

Setup does the following:

1. Finds Codex and prints its path and version.
2. Checks that you are logged in.
3. Reads the live model catalog (`codex debug models`) and asks for the model family, then the variant, then the reasoning effort. It offers only the levels that model supports; `high` is recommended.
4. Runs a **real** read-only test review. The config is saved only if the test passes.

To re-verify a saved setup at any time:

```
/external-reviewer:setup --check
```

or, from a shell:

```bash
python3 scripts/reviewer.py setup --check
```

## Usage

Claude can call the `external-reviewer` skill on its own, like an advisor. It does this for non-trivial work before committing to an approach and before declaring the work done. You can also ask for a review yourself:

```
/external-reviewer:external-reviewer focus on the error handling in the new upload path
/external-reviewer:external-reviewer --followup
```

`--followup` resumes the previous Codex thread for the same project, so the reviewer keeps the context of its earlier review. It still re-reads the source before concluding. If that thread can no longer be resumed (for example, the Codex session was pruned), it falls back to a fresh review and says so. A recognised quota or rate-limit error is not retried. Recognition is best-effort, so an unrecognised one can cost one extra fresh run (a review never makes more than 3 Codex runs).

Claude treats the result as advice. It checks each medium-or-higher finding against the source, fixes what holds up, and says so explicitly, with evidence, when it disagrees.

### Example output

```
## External review: ISSUES

Reviewer: codex (gpt-6-luna, effort high) · 48.2s · thread 01a2…

**Reviewer's comment:** The overdraft guard is inverted, so valid withdrawals fail and overdrafts succeed.

| Severity | ID | Issue | Location |
|---|---|---|---|
| critical | R1 | Insufficient-funds check is inverted | bank.py:12 |

**Unverified:** none
```

The full result is saved as JSON:

```json
{
  "verdict": "ISSUES",
  "summary": "The overdraft guard is inverted ...",
  "issues": [
    {
      "id": "R1",
      "severity": "critical",
      "title": "Insufficient-funds check is inverted",
      "location": "bank.py:12",
      "evidence": "`if amount < balance: raise ValueError(...)` rejects normal withdrawals and lets amount > balance through.",
      "recommendation": "Use `if amount > balance:`."
    }
  ],
  "unverified": [],
  "meta": { "model": "gpt-6-luna", "effort": "high", "threadId": "…", "runDir": "…" }
}
```

### Severity and verdict

| Severity | Meaning |
|---|---|
| **critical** | Security hole, data loss, crash or broken core path, or a fundamentally wrong plan |
| **major** | Incorrect behaviour, unmet requirement, or regression in realistic use |
| **medium** | Edge-case bug, missing error handling, overclaim, or risky assumption |
| **minor** | Style, naming, clarity, or a nice-to-have |

The verdict is **`ACCEPTED` if and only if no issue is medium or higher**; minor issues may still be listed. The script enforces this. If Codex says `ACCEPTED` but lists a major issue, the verdict is normalised to `ISSUES` and the change is noted.

## Configuration

The config lives at `~/.config/external-reviewer/config.json`, or under `$XDG_CONFIG_HOME` if that is set:

```json
{
  "version": 1,
  "reviewer": "codex",
  "codex": {
    "bin": "/Users/you/.local/bin/codex",
    "model": "gpt-6-luna",
    "effort": "high",
    "timeoutSeconds": 900
  },
  "verified": {
    "at": "2026-11-28T10:00:00Z",
    "codexVersion": "codex-cli 0.172.0",
    "smokeLatencySeconds": 6.1
  }
}
```

- `"model": null` means Codex's own default model.
- **Per-call overrides:** `review --model <slug> --effort <level> --timeout <seconds>`. The timeout applies to each Codex run. A review makes at most 3 runs: a failed follow-up resume, a fresh review, and one retry on malformed output.
- **Codex binary:** set `EXTERNAL_REVIEWER_CODEX_BIN` to use a different one. Precedence is `--bin` > `EXTERNAL_REVIEWER_CODEX_BIN` > config `codex.bin` > `codex` on `PATH`. An explicitly set path that doesn't exist is an error, not a silent fallback.
- **Run artifacts:** each review's brief, the prompt sent, the raw events, stderr and `result.json` are kept under `~/.local/state/external-reviewer/runs/<project>/<timestamp>/` (or under `$XDG_STATE_HOME`). Nothing is written inside the reviewed project.
- **`~/.codex/config.toml` is never modified.**

### Exit codes (`scripts/reviewer.py`)

| Code | Meaning |
|---|---|
| 0 | Review produced (either verdict), or setup succeeded |
| 2 | Not configured: run `/external-reviewer:setup` |
| 3 | Codex missing or not logged in |
| 4 | Timeout (Codex is killed) |
| 5 | Malformed output after one retry |
| 6 | Other Codex error, including quota or rate limits (stderr tail included) |
| 7 | Invalid input: bad arguments, unknown model, unsupported effort, or missing brief |

A failure is never reported as `ACCEPTED`.

## Troubleshooting

- **`Codex CLI not found on PATH`:** install the standalone Codex CLI and make sure `command -v codex` finds it. Alternatively, set `EXTERNAL_REVIEWER_CODEX_BIN` to its absolute path.
- **`Codex is not logged in`:** run `codex login` (in Claude Code: `! codex login`), then `/external-reviewer:setup --check`.
- **Timeouts (exit 4):** high efforts on large briefs can take many minutes. Narrow the brief, pass `--timeout`, or choose a lower effort in setup.
- **Quota or rate limit (exit 6):** wait for the limit to reset. The plugin does not retry these.
- **"Effort 'x' is not supported by <model>":** each model supports its own set of levels, so pick one of the levels listed in the message.

## Known limitations

These only matter when a Codex run fails. The normal review path is unaffected.

- **Failure classification is best-effort.** The script decides between "not logged in" (exit 3), "quota or rate limit" and "other error" (both exit 6) by matching the last error event and the last lines of stderr. An unrelated warning printed just before the real error (for example an MCP server reporting its own 401 or rate limit) can lead to the wrong label. A rate-limit failure preceded by other stderr output may be reported as a plain error. On `--followup` that means a fallback can be skipped or run when it should not. Either way a review makes at most 3 Codex runs. The raw output is always in the run folder.
- **A non-zero Codex exit discards the result.** If Codex writes a valid review and then exits with an error, the review is treated as failed.
- **Setup resets the review timeout.** Re-running setup writes `timeoutSeconds` back to 900 unless `--timeout` is passed.
- **Interrupts exit 6.** Cancelling a background review reports exit 6, the same as a Codex error.

Reports with real Codex error output are welcome. They are the best way to tighten the classification.

## Privacy

The brief and any project files Codex reads are sent to OpenAI under your Codex account. Claude is instructed never to put secrets or credentials in a brief. Review what's in the repository before asking for a review of sensitive code.

## Development

```bash
python3 -m unittest discover -s tests              # offline tests, using a fake codex (no quota)
claude plugin validate .                           # validate plugin + marketplace manifests
python3 scripts/reviewer.py setup --check          # live: re-verify against the real Codex
python3 scripts/reviewer.py review --brief tests/fixtures/planted-bug.brief.md --cwd tests/fixtures/planted-bug --effort low
```

## Acknowledgements

Derived from [TandemKit](https://github.com/FlineDev/TandemKit) by Cihat Gündüz (FlineDev), MIT licensed. external-reviewer keeps TandemKit's hardened, evidence-first evaluator rules and its severity-based review idea, and reduces them to a single on-demand external review.

## License

MIT. See [LICENSE](LICENSE).
