---
name: consult
description: Put a design or technical decision to the Codex CLI and bring back its recommendation, with evidence from the code. Use when the user asks what Codex thinks, or wants a second opinion on an approach before building it.
---

# Ask Codex about a decision

1. Write the question in a file outside the repository: the situation, what cannot change, the options if there are any, and a request to say so first if the question is framed wrong. Ask for a recommendation with file and line evidence, and what it gives up. "Not yet, and this is missing" is a good answer. Leave out your own preference, so the answer is independent. Put no secret in it: it goes to OpenAI.
2. Run it in the background, with the model and effort chosen as in the `review` skill:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/review_evidence.py" submit <id> <repo> HEAD HEAD <question.md> <model> <effort> --consult
```

3. When `status` is `completed`, read the file `reply` names, check the evidence against the code, and tell the user the recommendation, what it costs, and whether you agree. The decision is the user's.
