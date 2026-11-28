---
name: setup
description: >
  Set up the external reviewer. Finds the standalone Codex CLI, checks that it is logged in, lets
  the user choose the Codex model (family, then variant) and reasoning effort, runs a real test
  review, and saves the config. Pass --check to re-verify an existing setup.
disable-model-invocation: true
argument-hint: "[--check]"
---

# External Reviewer: Setup

The script is `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/reviewer.py"`; call it `REVIEWER` below. Keep the user-facing text short. One question at a time.

## If `$ARGUMENTS` contains `--check`

Run `REVIEWER setup --check` and report its output. On a non-zero exit, relay the one-line error and its fix. Stop there.

## Otherwise

### 1. Probe

Run `REVIEWER setup --probe`. On success it prints JSON with these fields:
- `bin`, `source`, `version` and `login`
- `families`: family → a list of `{slug, displayName, efforts, defaultEffort}`
- `recommendedEffort`
- `slowEfforts`
- `existingConfig`

On failure, relay the error and stop:
- **Exit 3, Codex not found:** tell the user to install the standalone Codex CLI (https://developers.openai.com/codex/cli) so that `codex` is on PATH, then run `/external-reviewer:setup` again.
- **Exit 3, not logged in:** tell the user to run `! codex login` (use the path from the message), then rerun setup.
- **Any other code:** relay the message.

Tell the user, in one line, which Codex was found (path and version) and that it is logged in.

### 2. Choose the model family

Use AskUserQuestion. Offer one option per family from `families`, at most 3, newest-looking first. Add **"Codex default"** as the last option: no `-m` flag, so Codex picks its own default model. Offer it only when every model in `families` has a non-empty `efforts` list and at least one level appears in all of them. Codex picks the model, so only those levels are safe. If there is no such level, leave Codex default out and say why in one line. If there are more than 3 families, the user can type another via "Other". If `families` is empty (the catalog lists no models), skip the questions. Tell the user, then go straight to step 5 with Codex default and `medium`. If that smoke test fails, relay the message and stop, since there is no model to fall back to.

### 3. Choose the variant

If the chosen family has more than one model, ask again, showing each slug with its display name. At most 4 options; the rest go via "Other". Skip this step for "Codex default", or when the family has a single model.

### 4. Choose the effort

Ask with the chosen model's `efforts` list. If that list is empty (the catalog reports no levels for the model), don't ask. Use the model's `defaultEffort` if it has one, otherwise `medium`, and tell the user. If the smoke test then rejects it, tell the user to pick another model. With "Codex default", offer only the levels that appear in the `efforts` list of every model in `families` (Codex picks the model, so only those are safe), in the order `high`, `medium`, `low`, `xhigh`, then any others. Step 2 only offers Codex default when this set is not empty. Mark `recommendedEffort` (`high`) as "(Recommended)" only when it is among the offered levels; otherwise mark the first offered level. Mention that `xhigh`, `max` and `ultra` are slow and use quota faster, and that `ultra` also delegates work to sub-agents. With more than 4 levels, show `high`, `medium`, `low` and `xhigh`, and leave the rest to "Other".

### 5. Test and save

Run one of:

```bash
REVIEWER setup --model "<slug>" --effort "<effort>"
REVIEWER setup --default-model --effort "<effort>"
```

This runs a **real** read-only smoke test with the real review schema, and writes `${XDG_CONFIG_HOME:-~/.config}/external-reviewer/config.json` only if the test passes. A failure leaves any existing config untouched.

- **Success:** show the printed summary (path, version, login, model, effort, smoke latency, config path). Then tell the user that Claude can now call the `external-reviewer` skill on its own at plan and done checkpoints, or they can invoke `/external-reviewer:external-reviewer` themselves.
- **Exit 7, unsupported effort, with a concrete model:** ask again with the supported levels from the message.
- **Codex default fails with exit 7, or with exit 6 that is not a quota or rate-limit error:** relay the message, then go back to step 2 without Codex default and have the user pick a concrete model. The common efforts are a best guess, because the probe can't tell which model Codex picks.
- **Exit 4, 5 or 6:** relay the message. On a quota or rate-limit error, tell the user to retry later.
