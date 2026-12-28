---
name: cancel
description: Stop a running Codex review and everything it started. Use when the user asks to stop or cancel a Codex review.
argument-hint: <review-id>
---

The review to stop: $ARGUMENTS

Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/review_runs.py" cancel <review-id>`. With no id given, run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/review_runs.py" list` first: if one review is running, stop that one; if several are, ask which. Say whether it stopped. A cancelled review does not count as a round.
