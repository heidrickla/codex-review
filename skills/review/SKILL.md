---
name: review
description: Have the Codex CLI review a commit range read-only, check its findings against the code, fix the real ones, and verify the fixes in a later round. Use when the user asks for a Codex review, a second opinion on a change, or a check that earlier findings are closed.
---

# Review with Codex

Codex reads the repository and answers against a JSON schema. You write the prompt, check the answer against the source, and report. The scripts are in `${CLAUDE_PLUGIN_ROOT}/scripts`.

## Before the run

1. Settle the range: base and head commits. The checkout must be at the head. Uncommitted work is not in the range, and Codex may trip over it: ask the user to commit or stash it.
2. Pick the model and effort. Use what the user named. Otherwise pass `default`, the model Codex is set to, at `high` effort, or `low` for a quick look at one small change. A review spends the user's Codex limit, so do not start several without being asked.
3. Copy `${CLAUDE_PLUGIN_ROOT}/templates/review-prompt.md` to a scratch folder outside the repository and fill every `<...>`. Name the files to skip, the behavior that only looks wrong, and the decisions already made, or the review spends itself on them. The prompt goes to OpenAI: put no password, key or private data in it.

## Run it

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/review_evidence.py" submit <review-id> <repo> <base> <head> <prompt.md> <model> <effort> --subject <mechanism>
```

- Run it in the background and wait for it to finish. It takes from a few minutes to about 20, and stops at 40 (`--timeout <seconds>`).
- `<review-id>` is new for each run, such as `login-r1`. `<mechanism>` names the code under review, such as `login`, and stays the same across rounds.
- Codex runs in a read-only sandbox. `--sandbox workspace-write` lets it run tests that write files; use it only when the user agrees. `--sandbox config` uses the sandbox the user has set in Codex's own config, which may be none; use it only when the user asks for it.
- If it refuses, it says why. A secret shape in the prompt is named by line: remove the secret, do not work around the scan.

## Check the answer

1. Read `status` in the output, or later with `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/review_evidence.py" status <review-id>`:

| Status | Meaning |
|---|---|
| `completed` | a valid answer |
| `stale` | the files changed while Codex read them: run it again under a new id |
| `read_nothing` | Codex answered without running a single command: no review, run it again under a new id |
| `result_missing` | the answer was missing or malformed |
| `turn_failed`, `unfinished`, `launch_failed`, `cancelled` | it did not finish; `reason` says why |
| `auth_revoked` | the user has to run `codex login` |
| `review_restricted` | OpenAI declined it: tell the user, and do not resend it or send it elsewhere |

   If `uncommitted_changes` is true, say that Codex may have read them.
2. `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/review_evidence.py" quotes <review-id>` checks each finding's quoted code against the reviewed commit. Drop a finding whose code is not there, and say so.
3. `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/review_evidence.py" model <review-id>` shows whether OpenAI switched the model. Tell the user if it did.
4. On a later round, `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/review_evidence.py" verdicts <review-id> <ID,ID,...>` checks that every earlier finding got a verdict. An earlier finding is named with its review, as `login-r1/F1`.
5. Read the code at each finding yourself. The answer is in the file `reply` names.

## Act on it

- A finding whose `ordinary_trigger` is `none` is a known limit: list it in one line and leave it, unless the code's job is to face attackers.
- Report the rest in plain words, most serious first, with what you confirmed and what you dropped. Fix them if the user asked for fixes; otherwise ask.
- Fix the cause, at the one place that owns it, not the single input Codex named. Give each fix a test, and check that the test fails without the fix.
- Run another round only when real findings were fixed. When a round finds only limits, stop.

## Later rounds

Rounds count per `--subject`, and each asks for more, because a third review of the same code usually means the design is wrong. Only a round Codex finished counts.

| Round | Also needed |
|---|---|
| 2 | `--sweep <file>`: `Root cause: <text>`, one or more `Command: <shell command that prints every place this could happen>`, and for each line those commands print, a `Site: <where> owner` or `Site: <where> outside` line, `<where>` being how the printed line starts (`src/a.py:12`). Any `outside` site is refused: it still goes around the fix |
| 3 | `--rca <file>`: names every earlier review id and has a `Redesign:` line |
| 4 | high effort or above; the file also has `Goal:` and `Needed:` lines, saying what the code is for and why this mechanism is needed |
| 6 | the fix removes more lines than it adds and silences no lint |
| 10 | stops. Only the user's own words, in `--user-approval`, open another |

The sweep's commands run in the repository. Write them yourself from the diff, and keep them read-only. The script adds the earlier findings to the prompt. One review runs per subject at a time.
