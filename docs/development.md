# Development

The plugin is two Python scripts, for Python 3.10 and later, with no build step.

| Path | What it holds |
|---|---|
| `scripts/review_evidence.py` | starting a review, reading its result, the round rules and the checks on an answer |
| `scripts/review_runs.py` | the running review as a systemd scope, `list` and `cancel` |
| `scripts/*-schema.json` | the shape Codex must answer in |
| `templates/review-prompt.md` | the prompt a review starts from |
| `skills/` | what Claude Code reads |
| `tests/` | the round rules, what counts as a finished review, and the commands in the skills |

## Tests

```bash
python3 -m venv .venv && . .venv/bin/activate && python -m pip install jsonschema
python scripts/review_evidence.py --selftest
python scripts/review_runs.py --selftest
python -m unittest discover tests
claude plugin validate --strict .
```

The tests use a stand-in for Codex and spend nothing. `review_runs.py` needs a systemd user session. To try the plugin from a checkout, start Claude Code with `claude --plugin-dir .`.

## State

Runs, the round counts per subject and the list of runs are under `~/.local/state/claude-codex-review`, which only you can open. `CODEX_REVIEW_STATE` moves them.

## Releases

Raise `version` in `.claude-plugin/plugin.json` and add the change to `CHANGELOG.md`.
