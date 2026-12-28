# codex-review

A Claude Code plugin that has OpenAI's Codex CLI review your commits, checks every finding against the code, and gets stricter each time the same code comes back for review.

A second model catches things the first one missed, but its answers need checking too: it can cite code that is not there, answer without reading anything, or find one more edge case for as long as you keep asking. This plugin handles those three problems. Claude writes the prompt and reads the answer. The scripts check what can be checked without a model.

## Install

In Claude Code:

```
/plugin marketplace add heidrickla/codex-review
/plugin install codex-review@codex-review
```

You need:

- Linux with a systemd user session, which a normal login has on most distributions
- the [Codex CLI](https://github.com/openai/codex), signed in with `codex login`
- Python 3.10 or later with the `jsonschema` package
- git

Reviews run on your own Codex account and count against its limits. The prompt and the code Codex reads go to OpenAI.

## Use

Ask in your own words, or use a command:

| Command | What it does |
|---|---|
| `/codex-review:review` | reviews a range of commits and checks the findings |
| `/codex-review:consult` | asks Codex about a design decision and brings back its recommendation |
| `/codex-review:list` | shows running reviews, what each is doing, and the latest that ended |
| `/codex-review:cancel <review-id>` | stops a review and everything it started |

For example:

> /codex-review:review the last three commits, they change how sessions expire

Claude fills in the prompt, starts Codex in the background and carries on. When the answer arrives it checks the findings and tells you which ones hold. While it runs, `/codex-review:list` shows a line like this:

```
running  6 min  sessions-r1  shop  gpt-6.2-sol  high  31 commands  last: rg -n "expires_at" src
```

Prompts, answers and round counts stay on your computer, in `~/.local/state/claude-codex-review`, until you delete them.

## What it checks

- Each finding has to quote the code it is about. A quote that is not within three lines of where it says is flagged.
- An answer from a review that ran no command, and so read nothing, is not accepted.
- The files are fingerprinted before and after. If they changed while Codex was reading, the review is marked stale.
- If Codex reports that OpenAI switched to another model, you are told.
- The prompt is scanned for passwords, keys and tokens before it is sent.
- Codex runs in a read-only sandbox unless you choose another.

## Rounds

Fix one finding at a time and a reviewer will keep finding the next one. So each round on the same piece of code asks for more before it will start:

| Round | Asks for |
|---|---|
| 2 | a list of every place the same mistake could be, each going through the fix |
| 3 | an explanation of why the earlier fixes missed, and a redesign |
| 4 | what the code is for, and why it is needed at all |
| 6 | a fix that removes more code than it adds |
| 10 | your own say-so |

Findings that no ordinary use would reach are listed as known limits and do not start another round. Cancelled and failed reviews do not count, and only one review of a subject runs at a time.

## OpenAI's plugin

OpenAI has its own [Codex plugin for Claude Code](https://github.com/openai/codex-plugin-cc). It also hands coding tasks to Codex and runs on macOS and Windows. Choose that one for delegation. This one only reviews, and concentrates on whether the review can be trusted. They can be installed together.

This project is not affiliated with OpenAI or Anthropic.

## More

- [Development](docs/development.md)
- [Changelog](CHANGELOG.md)
- [MIT license](LICENSE)
