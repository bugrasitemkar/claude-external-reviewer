---
name: external-reviewer
description: >
  Get an independent, advisor-style second opinion from an external reviewer model (OpenAI Codex
  via the standalone Codex CLI). Codex inspects the project read-only and returns ACCEPTED or
  ISSUES, its own comment, and issues classified minor, medium, major or critical. Use it for
  non-trivial work at two checkpoints: before committing to an approach, and before declaring
  the work done. Also use it whenever the user asks for an external review, a second opinion,
  or "ask Codex". Do not use it for trivial or mechanical edits.
argument-hint: "[what to focus on] [--followup]"
---

# External Reviewer

You are asking an external reviewer (Codex) for a second opinion, the way you would consult an advisor. Codex **cannot see this conversation**. It sees only the brief you write and the files in the project, which it reads read-only. A good brief is the whole game.

## 1. Write the brief

Write a Markdown file at an absolute path outside the project. Use your scratchpad directory if you have one; otherwise use `${TMPDIR:-/tmp}/external-reviewer-brief-<timestamp>.md`. Use exactly these sections:

```markdown
# Goal
<the user's goal, verbatim where possible>

# What I did / plan to do
<the approach, the decisions taken, and the current state. Say whether this is a PLAN (nothing built yet) or WORK (already changed).>

# What to inspect
<exact commands and paths, e.g. `git diff main...HEAD`, `git diff` for uncommitted changes, `src/foo.py`, `tests/test_foo.py`>

# Questions / claims to verify
<numbered, specific: "Does X handle Y?", "I claim the tests cover Z; check it.">

# Constraints and things already ruled out
<requirements, non-goals, approaches already rejected and why>
```

Rules for the brief:
- Make it self-contained. Name files and commands instead of pasting large code.
- **Never include secrets**, tokens, credentials or private personal data. The brief and any file Codex reads are sent to OpenAI.
- If the user gave a focus in the arguments (`$ARGUMENTS`), put it first under "Questions / claims to verify".
- Don't tell the reviewer what verdict you expect.

## 2. Run the review

Run this with the Bash tool and `run_in_background: true`. Reviews can take several minutes, longer than a foreground call allows.

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/reviewer.py" review --brief "<brief path>" --cwd "<project root>"
```

- Add `--followup` when this is a second look at the same work after you addressed earlier findings (for example the "before done" checkpoint after a "before approach" review). It resumes the previous Codex thread for this project, so the reviewer keeps its context. If the old thread can't be resumed, the script runs a fresh review instead and notes it in the output. Pass `--followup` when the user's arguments include it.
- Optional per-call overrides: `--model <slug>`, `--effort <level>`, `--timeout <seconds>`.
- Then **wait for the completion notification**. Don't poll with `sleep`. Keep doing other independent work meanwhile if there is any, but don't act on the matter under review until the result arrives.

## 3. Handle the exit code

| Exit | Meaning | What to do |
|---|---|---|
| 0 | Review produced | Present it (step 4) |
| 2 | Not configured | Tell the user to run `/external-reviewer:setup` |
| 3 | Codex missing or not logged in | Relay the message (it names the fix, e.g. `! codex login`) |
| 4 | Timeout | Report it; offer a retry with a narrower brief or higher `--timeout` |
| 5 | Malformed output after one retry | Report it with the run folder |
| 6 | Other Codex error (incl. quota or rate limit) | Relay the stderr tail; don't retry quota errors |
| 7 | Invalid input | Fix the brief path, model or effort, and rerun |

**On any non-zero exit, say "external review unavailable" and give the reason. Never present a failure as ACCEPTED, and never invent a review.**

## 4. Present the result

On exit 0, show the user:
- the verdict, `ACCEPTED` or `ISSUES`
- the reviewer's comment
- the issues table, critical first
- the `Unverified` list
- the run folder

The script's stdout already has this in Markdown; relay it faithfully and keep it concise. `RESULT_JSON:` points at the full JSON.

Then treat it like advisor advice:
- **Weigh it seriously.** Check every medium, major or critical issue against the actual source before acting. The reviewer can be wrong.
- **If you agree**, fix it, or put it in your plan.
- **If you disagree**, say so explicitly with your evidence (file, line, command output). Don't silently drop a finding.
- **Unverified items** are gaps, not passes. Close them yourself if you can.
- After significant fixes at the "before done" checkpoint, a `--followup` review is appropriate.
