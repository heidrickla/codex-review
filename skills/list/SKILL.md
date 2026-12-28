---
name: list
description: Show the Codex reviews running on this machine, what each is doing, and the latest that ended. Use when the user asks how a Codex review is going.
---

Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/review_runs.py" list` (add `--all` for every review on record) and tell the user in plain words what is running, for how long, and what ended. A review marked `quiet` has had no news for that many minutes.
