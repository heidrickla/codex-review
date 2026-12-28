#!/usr/bin/env python3
"""Runs a Codex review and checks that it was real.

  python3 review_evidence.py submit --help
  python3 review_evidence.py status <review-id>
  python3 review_evidence.py quotes <review-id>               # every finding's quote at its file:line
  python3 review_evidence.py verdicts <review-id> <ID,ID,...>  # every earlier finding judged once
  python3 review_evidence.py model <review-id>                # the model the review ran on
  python3 review_evidence.py scan <prompt.md>                 # secret shapes in a prompt
  python3 review_evidence.py fingerprint <repo>
  python3 review_evidence.py --selftest

submit runs `codex exec` on one commit range and keeps the event stream, the reply and the exit code. It
prints the checkout's fingerprint before and after; two different ones mean the files changed while Codex
read them, so the review is stale. Rounds are counted per subject and each is checked harder than the last.

quotes checks that each finding's `quote` starts in its `file` within 3 lines of `line`, as the file stands in the
reviewed head commit. One found elsewhere in the file is `moved`; one found nowhere is `not-found`, and so is a
finding with no quote. Exit 1 on any.

verdicts checks that `fix_verdicts` names every earlier finding id once. Each review numbers its findings
afresh, so an earlier finding is named with its review: `login-r1/F1`. Exit 1 on a missing, duplicate or
unknown id, and on a partly_closed or open verdict with no `gap_root_cause`.

scan prints the pattern name and line number of a secret shape, never the matched text. Exit 1 on any.

model reads the stream for `model rerouted: <from> -> <to> (<reason>)`, the only place codex-cli reports a
server-side reroute. Exit 1 when a turn ran on another model than asked, 2 when no turn finished.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import fcntl
import functools
import hashlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TextIO

WINDOW = 3
REASON_LIMIT = 300
SECRETS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("GitHub token", re.compile(r"\b(?:ghs_[A-Za-z0-9._-]{36,}|gh[pousr]_[A-Za-z0-9]{30,})")),
    ("API key (sk-)", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("URL password", re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@", re.I)),
    ("assigned secret", re.compile(
        r"""(?i)['"]?\b(?:[a-z][a-z0-9_]*[_-])?(?:password|passwd|secret|token|key|api[_-]?key)\b['"]?\s*[:=]\s*"""
        r"""(?:"(?![<${])[^"]{8,}"|'(?![<${])[^']{8,}'|['"]?(?![<${])[^\s'"]{8,})""")),
    ("bearer header", re.compile(r"(?i)\bauthorization\s*:\s*bearer\s+(?![<${])[^\s'\"]{8,}")),
    ("api key header", re.compile(r"(?i)\bx-api-key\s*:\s*(?![<${])[^\s'\"]{8,}")),
]


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout


def _untracked(path: Path) -> bytes:
    """What an untracked entry is: a link's target, never what lies behind it; a nested repository's own state."""
    if path.is_symlink():
        return os.fsencode(path.readlink())
    if path.is_dir():
        return _git(path, "status", "--porcelain=v2", "--branch")
    return path.read_bytes()


def fingerprint(repo: Path) -> str:
    head = _git(repo, "rev-parse", "HEAD").decode().strip()
    tracked = hashlib.sha256(_git(repo, "diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv")).hexdigest()[:16]
    untracked = hashlib.sha256()
    for name in sorted(filter(None, _git(repo, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"))):
        untracked.update(name + b"\0" + _untracked(repo / os.fsdecode(name)))
    return f"head {head} tracked-diff {tracked} untracked {untracked.hexdigest()[:16]}"


def _norm(text: str) -> str:
    return " ".join(text.split())


def committed(repo: Path, head: str, file: str) -> str | None:
    """The file as it stands in a commit; None when the commit has no such file."""
    try:
        return _git(repo, "cat-file", "blob", f"{head}:{file}").decode(errors="replace")
    except (subprocess.CalledProcessError, ValueError):
        return None


def check_quote(finding: dict, source: str | None) -> str:
    """Where the finding's quote starts in the text of the file it names."""
    quote = _norm(finding["quote"])
    if not quote:
        return "not-found (no quote)"
    if source is None:
        return "file-missing"
    # The file as one line of single spaces, and where in it each word's source line begins.
    words = [(word, number) for number, line in enumerate(source.splitlines(), 1) for word in line.split()]
    text = " ".join(word for word, _ in words)
    starts = list(itertools.accumulate((len(word) + 1 for word, _ in words), initial=0))
    found = [words[bisect.bisect_right(starts, at.start()) - 1][1] for at in re.finditer(f"(?={re.escape(quote)})", text)]
    if any(abs(number - finding["line"]) <= WINDOW for number in found):
        return "at-line"
    return f"moved (line {found[0]})" if found else "not-found"


def quotes(findings: list[dict], read: Callable[[str], str | None]) -> int:
    """`read` gives the text of a file as the reviewer saw it, or None."""
    failed = 0
    for f in findings:
        status = check_quote(f, read(f["file"]))
        failed += status != "at-line"
        print(f"{f.get('id', '?'):<6} {f.get('file')}:{f.get('line')}  {status}")
    print(f"{len(findings)} findings, {len(findings) - failed} at their line, {failed} not")
    return 1 if failed else 0


def verdicts(rows: list[dict], expected: list[str]) -> int:
    given = [v["id"] for v in rows]
    missing = [i for i in expected if i not in given]
    duplicate = sorted({i for i in [*expected, *given] if expected.count(i) > 1 or given.count(i) > 1})
    unknown = [i for i in given if i not in expected]
    for label, ids in (("missing", missing), ("duplicate", duplicate), ("unknown", unknown)):
        if ids:
            print(f"{label}: {', '.join(ids)}")
    unrooted = [str(v.get("id")) for v in rows
                if v.get("verdict") in ("partly_closed", "open") and not str(v.get("gap_root_cause") or "").strip()]
    if unrooted:
        print(f"partial with no root cause: {', '.join(unrooted)}")
    partial = [f"{v.get('id')} {v.get('verdict')}" for v in rows if v.get("verdict") in ("partly_closed", "open")]
    if partial:
        print(f"not closed: {', '.join(partial)}")
    print(f"{len(expected)} expected, {len(given)} verdicts")
    return 1 if missing or duplicate or unknown or unrooted else 0


def scan_text(text: str, label: str = "prompt", *, file: TextIO | None = None) -> int:
    hits = 0
    for n, line in enumerate(text.splitlines(), 1):
        line = re.sub(r"<[A-Za-z_][A-Za-z0-9_ -]{0,30}>|\$\{[A-Za-z_][A-Za-z0-9_]*\}|\bREPLACE(?:_[A-Z]+)*\b", "<placeholder>", line)
        for name, pattern in SECRETS:
            if pattern.search(line):
                hits += 1
                print(f"line {n}: {name}", file=file)
    print(f"{hits} secret shape(s) in {label}", file=file)
    return 1 if hits else 0


def scan(path: Path) -> int:
    return scan_text(path.read_text(encoding="utf-8", errors="replace"), path.name)


def artifact_text(path: Path, errors: str = "strict") -> str:
    try:
        return path.read_bytes().decode("utf-8-sig", errors)
    except FileNotFoundError:
        return ""


def parse_events(lines: Iterable[str]) -> Iterator[dict]:
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def sanitized_reason(message: str) -> str:
    first, *_ = message.splitlines() or [""]
    first = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", first)
    first = "".join(char for char in first if char.isprintable() or char.isspace())
    # The PEM header marks the start of a value that may continue on the same line.
    first = first.split("-----BEGIN", 1)[0]
    for _, pattern in reversed(SECRETS):
        first = pattern.sub("[redacted]", first)
    return _norm(first)[:REASON_LIMIT]


RESTRICTION = "this content was flagged for possible cybersecurity risk"
LOGIN_FAILURE = re.compile(
    r"\b(?:refresh_token_(?:expired|revoked|invalidated|reused)|"
    r"(?:(?:access|refresh|auth(?:entication)?) token|login(?: session)?|credentials|your session)\s+"
    r"(?:(?:was|were|is|has|have|been|already)\s+)*(?:expired|revoked|invalidated)|"
    r"refresh token\s+(?:(?:was|has|been)\s+)*already\s+used|"
    r"(?:expired|revoked|invalidated) (?:refresh token|login|credentials))\b",
    re.IGNORECASE,
)


def stderr_diagnostic(stderr: Path) -> tuple[str, bool]:
    try:
        content = artifact_text(stderr, errors="replace")
    except OSError:
        return "", False
    content = re.sub(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
                     "[redacted]", content, flags=re.DOTALL)
    last_reason = ""
    for line in reversed(content.splitlines()):
        reason = sanitized_reason(line)
        if LOGIN_FAILURE.search(reason):
            return reason, True
        if not last_reason and reason != "[redacted]":
            last_reason = reason
    return last_reason, False


REVIEW, CONSULT = "review-schema.json", "decision-schema.json"


def structured_reply(content: str, schema_name: str) -> dict:
    import jsonschema

    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError("Expected a reply object.")
    schema = json.loads(Path(__file__).with_name(schema_name).read_text(encoding="utf-8"))
    try:
        jsonschema.validate(data, schema)
    except (jsonschema.ValidationError, jsonschema.SchemaError) as exc:
        raise ValueError("Invalid structured reply.") from exc
    if schema_name == CONSULT and not data["recommendation"].strip():
        raise ValueError("Empty recommendation.")
    return data


def run_status(run_id: str, events: Path, reply: Path, stderr: Path, exit_code: str, schema: str = REVIEW) -> dict:
    stage = "submission"
    terminal = None
    process_exit = None if exit_code == "unknown" else int(exit_code)
    details = {"run_id": run_id, "exit_code": process_exit, "commands": 0}

    def result(status: str, source: str, reason: str = "") -> dict:
        return {**details, "status": status, "last_proven_stage": stage, "source": source,
                "reason": reason[:REASON_LIMIT]}

    try:
        lines = artifact_text(events, errors="replace").splitlines()
    except OSError as exc:
        return result("unfinished", "events", f"The event stream is unreadable ({type(exc).__name__}).")
    for event in parse_events(lines):
        kind = event.get("type")
        if kind == "thread.started":
            details["thread_id"] = event.get("thread_id")
            stage = kind
        elif kind == "turn.started":
            terminal = None
            stage = kind
        elif kind in ("turn.failed", "turn.completed"):
            terminal = event
            stage = kind
        elif terminal is None and kind == "item.completed" and isinstance(event.get("item"), dict):
            if event["item"].get("type") in ("command_execution", "mcp_tool_call"):
                stage = "command.completed"
                details["commands"] += 1

    if terminal is not None and terminal["type"] == "turn.failed":
        error = terminal.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        reason = sanitized_reason(str(message or "")) or "Codex reported turn.failed without a reason."
        status = "review_restricted" if reason.casefold().removeprefix("error: ").startswith(RESTRICTION) else "turn_failed"
        return result(status, "codex", reason)
    if terminal is None or process_exit != 0:
        if terminal is not None and process_exit is None:
            return result("unfinished", "launcher", "Process exit has not been recorded.")
        reason, auth_revoked = stderr_diagnostic(stderr)
        diagnostic = f" {reason}" if reason else ""
        if terminal is not None:
            return result("unfinished", "launcher", f"Codex recorded turn.completed before exit {process_exit}.{diagnostic}")
        if auth_revoked:
            return result("auth_revoked", "stderr", reason)
        if stage == "submission" and process_exit not in (0, None, 124, 130, -2, -15, 143):
            return result("launch_failed", "launcher", f"Codex exited with {process_exit} before a receipt.{diagnostic}")
        code = f" (exit {process_exit})" if process_exit is not None else ""
        return result("unfinished", "codex" if stage != "submission" else "launcher",
                      f"No terminal turn event was recorded{code}.{diagnostic}")

    try:
        content = artifact_text(reply).strip()
        if not content:
            return result("result_missing", "reply", "The last-message file is missing or empty.")
        data = structured_reply(content, schema)
        if schema == REVIEW:
            details["finding_count"] = len(data["findings"])
            if not details["commands"]:
                return result("read_nothing", "events", "Codex answered without running a command, so it read nothing.")
    except ImportError:
        return result("result_missing", "reply", "The last-message file could not be validated because jsonschema is unavailable.")
    except (ValueError, OSError) as exc:
        return result("result_missing", "reply", f"The last-message file is invalid or unreadable ({type(exc).__name__}).")
    stage = "reply.parsed"
    return result("completed", "reply")


def run_directory(review_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", review_id):
        raise ValueError("Use letters, digits, underscores or hyphens for the review ID.")
    return state_dir().resolve() / "reviews" / review_id


def kept_run(review_id: str) -> tuple[Path, dict]:
    run = run_directory(review_id)
    if not (run / "review.json").is_file():
        raise ValueError(f"No review is called {review_id} in {run.parent}.")
    return run, json.loads(artifact_text(run / "review.json"))


def bound_status(run: Path) -> dict:
    import review_runs  # imports this module, so not at the top

    binding = json.loads(artifact_text(run / "review.json"))
    exit_code = artifact_text(run / "exit-code").strip() or "unknown"
    result = run_status(binding["review_id"], run / "events.jsonl", run / "reply.json", run / "stderr", exit_code,
                        binding["schema"])
    if review_runs.running(run):
        result.update(status="running", reason="")
    elif result["status"] != "completed" and review_runs.cancelled(run):
        result.update(status="cancelled", reason="Cancelled with review_runs.py cancel.")
    after = artifact_text(run / "checkout-after").strip()
    result.update(review_id=binding["review_id"], repository=binding["repository"], base=binding["base"],
                  head=binding["head"], reply=str(run / "reply.json"), uncommitted_changes=binding["uncommitted_changes"],
                  checkout_unchanged=after == binding["checkout"] if after else None)
    if result["status"] == "completed" and result["checkout_unchanged"] is not True:
        result.update(status="stale", reason="The checkout changed while Codex read it.")
    return result


def write_artifact(path: Path, content: str) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(content + "\n", encoding="utf-8")
    temporary.replace(path)


def revision(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()


def codex_command() -> list[str]:
    executable = shutil.which("codex")
    if not executable:
        raise FileNotFoundError("codex")
    return [executable]


def check_requirements() -> None:
    """Refuse before Codex spends anything on a review that could not be stopped or read afterwards."""
    missing = [tool for tool in ("git", "bash") if not shutil.which(tool)]
    if not shutil.which("codex"):
        missing.append("the Codex CLI (npm install -g @openai/codex, then codex login)")
    try:
        import jsonschema  # noqa: F401
    except ImportError as exc:
        missing.append(f"the Python package jsonschema for {sys.executable} ({exc})")
    if not shutil.which("systemd-run") or not shutil.which("systemctl") or subprocess.run(
            ["systemctl", "--user", "show-environment"], check=False, capture_output=True).returncode:
        missing.append("a systemd user session")
    if missing:
        raise ValueError(f"This needs {', '.join(missing)}.")


SUBJECT = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
SWEEP_TIMEOUT = 60
DEFAULT_MODEL = "default"
CODEX_CONFIG = "config"


def state_dir() -> Path:
    return Path(os.environ.get("CODEX_REVIEW_STATE") or Path.home() / ".local/state/claude-codex-review")


def make_state_dir() -> None:
    """Replies and event streams quote private code, so only this user can enter the directory that holds them."""
    state_dir().mkdir(parents=True, exist_ok=True)
    state_dir().chmod(0o700)


def subject_ledger(subject: str) -> Path:
    if not SUBJECT.match(subject):
        raise ValueError("A subject is 2 to 64 of a-z, 0-9 and -, naming the mechanism under review.")
    return state_dir() / "subjects" / f"{subject}.jsonl"


# Statuses of a run whose Codex turn completed; a malformed or stale reply still makes the round count.
TURN_COMPLETED = frozenset({"completed", "stale", "result_missing"})


def round_completed(entry: dict) -> bool:
    """A ledger entry is a round unless the status written when it ended, or its run's own record, shows
    the turn never completed (stopped, failed to launch, refused). One with neither left still counts."""
    if entry.get("status"):
        return entry["status"] in TURN_COMPLETED
    run = Path(entry["run"]) if entry.get("run") else None
    if run is None or not (run / "review.json").is_file():
        return True
    try:
        return bound_status(run)["status"] in TURN_COMPLETED
    except (ValueError, OSError, KeyError):
        return True


@contextlib.contextmanager
def subject_turn(subject: str | None) -> Iterator[None]:
    """One review at a time per subject: the next round is judged on how this one ended."""
    import review_runs

    if subject is None:
        yield
        return
    ledger = subject_ledger(subject)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.with_suffix(".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"Another review of {subject} is running. Wait for it, or cancel it.") from None
        for line in artifact_text(ledger).splitlines():
            entry = json.loads(line) if line.strip() else {}
            if entry.get("run") and review_runs.running(Path(entry["run"])):
                raise ValueError(f"Review {entry['review_id']} of {subject} is running. Wait for it, or cancel it.")
        yield


def earlier_rounds(subject: str) -> list[dict]:
    """Ledger entries of the rounds already completed on this subject, oldest first."""
    seen: dict[str, dict] = {}
    for line in artifact_text(subject_ledger(subject)).splitlines():
        entry = json.loads(line) if line.strip() else {}
        if entry.get("review_id"):
            seen[entry["review_id"]] = entry | seen.get(entry["review_id"], {})
    return [entry for entry in seen.values() if round_completed(entry)]


def _names(site: str, printed: str) -> bool:
    """`src/a.py:12` names the line `src/a.py:12: text`, not `src/a.py:120: text`."""
    return printed.startswith(site) and not re.match(r"\w", printed[len(site):])


def check_sweep(path: Path, repo: Path) -> None:
    """The class sweep: every place its commands print is listed, and each goes through the owner."""
    lines = [l.strip() for l in path.read_text(encoding="utf-8").splitlines()]
    cause = [l for l in lines if l.startswith("Root cause:") and l[11:].strip()]
    commands = [l[8:].strip() for l in lines if l.startswith("Command:") and l[8:].strip()]
    sites = [re.match(r"Site:\s*(.+?)\s+(owner|outside)\b", l) for l in lines if l.startswith("Site:")]
    if not cause or not commands or not sites:
        raise ValueError("The sweep needs a Root cause: line, Command: lines and Site: lines.")
    if None in sites:
        raise ValueError("A Site: line is `Site: <where> owner|outside [note]`.")
    left = sorted((s[1] for s in sites), key=len, reverse=True)
    unlisted = []
    for command in commands:
        try:
            done = subprocess.run(["bash", "-o", "pipefail", "-c", command], cwd=repo, capture_output=True, text=True,
                                  timeout=SWEEP_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise ValueError(f"A sweep command ran past {SWEEP_TIMEOUT} s: {command}") from None
        if done.returncode > 1:
            raise ValueError(f"A sweep command failed ({done.returncode}): {command}")
        for printed in filter(None, map(str.strip, done.stdout.splitlines())):
            site = next((s for s in left if _names(s, printed)), None)
            if site is None:
                unlisted.append(printed)
            else:
                left.remove(site)
    if unlisted or left:
        raise ValueError(f"The sweep's Site: lines do not match what its commands print. {len(unlisted)} not listed"
                         f" ({', '.join(u[:60] for u in unlisted[:3])}), {len(left)} not printed ({', '.join(left[:3])}).")
    outside = [s[1] for s in sites if s[2] == "outside"]
    if outside:
        raise ValueError(f"{len(outside)} sites go around the owner ({', '.join(outside[:3])}): redesign, then sweep again.")


def check_rca(path: Path, earlier: list[str], goal: bool) -> None:
    text = path.read_text(encoding="utf-8")
    missing = [rid for rid in earlier if not re.search(rf"(?<![\w-]){re.escape(rid)}(?![\w-])", text)]
    if missing:
        raise ValueError(f"The RCA covers every earlier round on the subject; it does not name {', '.join(missing)}.")
    starts = [l.strip() for l in text.splitlines()]
    need = ["Redesign:"] + (["Goal:", "Needed:"] if goal else [])
    for label in need:
        if not any(l.startswith(label) and l[len(label):].strip() for l in starts):
            raise ValueError(f"The RCA for this round needs a {label} line"
                             + (" (the request, and why the mechanism is needed for it)." if goal else "."))


STRONG_EFFORT = ("high", "xhigh", "ultra", "max")
SUPPRESSION = re.compile(r"#\[allow\(|#!\[allow\(|\bnoqa\b|type:\s*ignore|eslint-disable|@SuppressWarnings|\bnolint\b|shellcheck disable")
STOP_ROUND = 10


def last_head_here(repo: Path, earlier: list[dict]) -> str | None:
    """The newest earlier round's head this repository holds; a subject can span repositories."""
    for entry in reversed(earlier):
        with contextlib.suppress(subprocess.CalledProcessError):
            return revision(repo, entry["head"])
    return None


def check_shrinks(repo: Path, since: str, head: str) -> None:
    """From round 6 a fix round removes more than it adds and silences no lint."""
    added = deleted = 0
    for line in _git(repo, "diff", "--numstat", since, head).decode(errors="replace").splitlines():
        a, d, _ = line.split("\t", 2)
        if a != "-":
            added, deleted = added + int(a), deleted + int(d)
    if added >= deleted:
        raise ValueError(f"This fix round adds {added} lines and removes {deleted}: past round 5 a fix that does not "
                         "shrink the code is another patch. Find the missing concept and delete what it replaces.")
    diff = _git(repo, "diff", "-U0", since, head).decode(errors="replace")
    hits = [l for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++") and SUPPRESSION.search(l)]
    if hits:
        raise ValueError(f"This fix round adds {len(hits)} lint suppressions ({hits[0][1:].strip()[:80]}): the concept is missing.")


def earlier_findings(earlier: list[dict]) -> str:
    """Every earlier round's findings and partial verdicts, with their root causes, for the reviewer."""
    out = []
    for entry in earlier:
        rid = entry["review_id"]
        out.append(f"- {rid} (round {entry.get('round', '?')}):")
        try:
            data = structured_reply(artifact_text(Path(entry["run"]) / "reply.json"), REVIEW)
        except (ValueError, OSError):
            out.append("  - its answer is not readable")
            continue
        out += [f"  - {rid}/{f['id']}: {f['title']}; root cause: {f['root_cause'] or 'none given'}" for f in data["findings"]]
        out += [f"  - {v['id']} {v['verdict']}: {v['gap_root_cause'] or 'none given'}"
                for v in data["fix_verdicts"] if v["verdict"] != "closed"]
    return "\n".join(out)


def gate_round(args: argparse.Namespace, repo: Path, head: str) -> tuple[int, str]:
    """This submission's round on its subject and the text added to its prompt; refuses a round its
    evidence does not allow. Each tier keeps the ones below it."""
    earlier = earlier_rounds(args.subject)
    n = len(earlier) + 1
    if n >= STOP_ROUND and not args.user_approval:
        raise ValueError(f"Round {n} on {args.subject}: the code is too complicated to fix or the design principles "
                         "are not being followed. Take the RCA to the user; only their words (--user-approval) open another round.")
    if n >= 2 and args.sweep is None:
        raise ValueError(f"Round {n} on {args.subject} (after {', '.join(e['review_id'] for e in earlier)}) needs --sweep FILE.")
    if args.sweep is not None:
        check_sweep(args.sweep, repo)
    if n >= 3:
        if args.rca is None:
            raise ValueError(f"Round {n} on {args.subject} needs --rca FILE over every earlier round.")
        check_rca(args.rca, [e["review_id"] for e in earlier], goal=n >= 4)
    if n >= 4 and args.effort not in STRONG_EFFORT:
        raise ValueError(f"Round {n} on {args.subject} runs at high effort or above, not {args.effort}.")
    since = last_head_here(repo, earlier) if n >= 6 else None
    if since:
        check_shrinks(repo, since, head)
    if n == 1:
        return n, ""
    text = [f"\n\nROUND {n} ON SUBJECT {args.subject}. Earlier rounds, their findings and root causes:",
            earlier_findings(earlier),
            "Judge whether this change closes each root cause above at its one owner, with every reader and path "
            "counted. A fix that moves some readers is partly_closed. A finding that is a new edge of an earlier "
            "root cause names that earlier id. Use the ids as they stand here, the review's name included."]
    if n >= 3:
        text += ["The orchestrator's RCA over those rounds:", args.rca.read_text(encoding="utf-8")]
    if n >= 4:
        text.append(f"STRICT ROUND (round {n}): report every deviation from the design principles (one owner per "
                    "fact, enforcement at the effect, no new special cases, the code shrinking), and every low "
                    "severity nuance, as findings. Check the RCA's Goal: line: say if the mechanism is not needed for it.")
    return n, "\n".join(text)


def submit(args: argparse.Namespace) -> dict:
    check_requirements()
    repo = Path(os.fsdecode(_git(args.repo, "rev-parse", "--show-toplevel").rstrip())).resolve()
    run = run_directory(args.review_id)
    if run.is_relative_to(repo):
        raise ValueError("Keep CODEX_REVIEW_STATE outside the reviewed checkout.")
    prompt = prompt_bytes(args.prompt)
    binding = {
        "review_id": args.review_id,
        "repository": str(repo),
        "base": revision(repo, args.base),
        "head": revision(repo, args.head),
        "schema": CONSULT if args.consult else REVIEW,
        "model": args.model,
        "subject": args.subject,
        "prompt": hashlib.sha256(prompt).hexdigest(),
        "checkout": fingerprint(repo),
        "uncommitted_changes": bool(_git(repo, "status", "--porcelain")),
    }
    make_state_dir()
    if run.exists():
        return existing_submission(run, binding)
    with subject_turn(None if args.consult else args.subject):
        return start(args, repo, run, binding, prompt)


def start(args: argparse.Namespace, repo: Path, run: Path, binding: dict, prompt: bytes) -> dict:
    import review_runs

    if revision(repo, "HEAD") != binding["head"]:
        raise ValueError("The checkout HEAD differs from the requested head.")
    round_no, added = (None, "") if args.consult else gate_round(args, repo, binding["head"])
    if fingerprint(repo) != binding["checkout"]:
        raise ValueError("The checkout changed while this review was being prepared. Submit it again.")
    prompt += added.encode()
    if scan_text(prompt.decode("utf-8-sig"), args.prompt.name, file=sys.stderr):
        raise ValueError("The review prompt failed its secret scan.")
    schema = Path(__file__).with_name(binding["schema"])
    run.parent.mkdir(parents=True, exist_ok=True)
    try:
        run.mkdir()
    except FileExistsError:
        return existing_submission(run, binding)
    write_artifact(run / "review.json", json.dumps(binding))
    if round_no is not None:
        for name, src in (("sweep.txt", args.sweep), ("rca.md", args.rca)):
            if src is not None:
                write_artifact(run / name, src.read_text(encoding="utf-8"))
        ledger = subject_ledger(args.subject)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"review_id": args.review_id, "round": round_no, "head": binding["head"],
                                "run": str(run),
                                "user_approval": args.user_approval}) + "\n")

    with review_runs.launcher(run, {"repository": binding["repository"], "model": args.model, "effort": args.effort}):
        with (run / "events.jsonl").open("wb") as events, (run / "stderr").open("wb") as stderr:
            try:
                command = [*codex_command(), "exec", *([] if args.sandbox == CODEX_CONFIG else ["--sandbox", args.sandbox]), "-C", str(repo),
                           *([] if args.model == DEFAULT_MODEL else ["-m", args.model]), "-c", f"model_reasoning_effort={args.effort}", "--output-schema", str(schema),
                           "--json", "--output-last-message", str(run / "reply.json"), "-"]
                exit_code = review_runs.run(command, prompt, run, events, stderr, args.timeout)
            except OSError as exc:
                stderr.write(f"Could not start Codex ({type(exc).__name__}).\n".encode())
                exit_code = "127"
        try:
            write_artifact(run / "checkout-after", fingerprint(repo))
        except (OSError, subprocess.CalledProcessError):
            print("Could not fingerprint the checkout after the review.", file=sys.stderr)
        finally:
            write_artifact(run / "exit-code", exit_code)
    status = bound_status(run)
    if round_no is not None:
        with subject_ledger(args.subject).open("a", encoding="utf-8") as f:
            f.write(json.dumps({"review_id": args.review_id, "status": status["status"]}) + "\n")
    return status


def existing_submission(run: Path, binding: dict) -> dict:
    existing = artifact_text(run / "review.json")
    if not existing:
        raise ValueError("The review ID is reserved. Wait for its binding or inspect the run directory.")
    observed = ("checkout", "uncommitted_changes")
    if any(json.loads(existing).get(key) != value for key, value in binding.items() if key not in observed):
        raise ValueError("The review ID is already used for a different review. Give this one a new ID.")
    return bound_status(run)


def status_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="review_evidence.py status")
    parser.add_argument("review_id")
    result = bound_status(kept_run(parser.parse_args(argv).review_id)[0])
    print(json.dumps(result))
    return 0


def submit_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="review_evidence.py submit")
    parser.add_argument("review_id")
    parser.add_argument("repo", type=Path)
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("prompt", type=Path)
    parser.add_argument("model", help="a model name, or default for the one Codex is set to")
    parser.add_argument("effort")
    parser.add_argument("--timeout", type=int, default=2400, help="seconds (default 2400)")
    parser.add_argument("--sandbox", choices=["read-only", "workspace-write", CODEX_CONFIG], default="read-only",
                        help="workspace-write lets Codex run tests that write files; config uses the sandbox Codex is set to")
    parser.add_argument("--subject", help="the mechanism under review; rounds count per subject")
    parser.add_argument("--sweep", type=Path, help="the class sweep, required from round 2")
    parser.add_argument("--rca", type=Path, help="the RCA over every earlier round, required from round 3")
    parser.add_argument("--user-approval", help="the user's own words opening a round past the stop (round 10)")
    parser.add_argument("--consult", action="store_true", help="a design consult, which is no review round")
    return parser


def submit_cli(argv: list[str]) -> int:
    parser = submit_parser()
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if not args.consult and not args.subject:
        parser.error("--subject is required for a review round (--consult for a design consult)")
    result = submit(args)
    print(json.dumps(result))
    return 0 if result["status"] == "completed" else 1


REROUTE = re.compile(r"^model rerouted: (\S+) -> (\S+)(?: \((\w+)\))?")


def reroutes(lines: list[str]) -> tuple[list[tuple[str, str, str]], bool]:
    """Reroutes in an exec --json stream, and whether a turn finished in it."""
    found, finished = [], False
    for event in parse_events(lines):
        if event.get("type") in ("turn.completed", "turn.failed"):
            finished = True
        item = event.get("item")
        if event.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "error":
            m = REROUTE.match(str(item.get("message") or ""))
            if m:
                found.append((m.group(1), m.group(2), m.group(3) or "unknown"))
    return found, finished


def model(events: Path, asked: str) -> int:
    found, finished = reroutes(artifact_text(events, errors="replace").splitlines())
    if not finished:
        print(f"ran on: could not read ({events.name} holds no turn.completed or turn.failed)")
        return 2
    if not found:
        print(f"ran on: {asked} (asked {asked}, no reroute in the stream)")
        return 0
    for src, dst, why in found:
        print(f"rerouted: {src} -> {dst} ({why})")
    final = found[-1][1]
    off = [dst for _, dst, _ in found if dst != asked]  # any reroute, when Codex's own default was asked for
    print(f"ran on: {final} (asked {asked})" + ("; a turn ran on another model than asked" if off else ""))
    return 1 if off else 0


def prompt_bytes(path: Path) -> bytes:
    """The prompt file's bytes, read once, so the bytes scanned are the bytes sent."""
    return path.read_bytes()


def _selftest() -> int:
    checks = 0

    def check(ok: bool, what: str) -> None:
        nonlocal checks
        checks += 1
        if not ok:
            raise AssertionError(what)

    try:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "a.py").write_text("def f(x):\n    if x:\n        return x + 1\n    return None\n\n\ndef g():\n    pass\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "t"], check=True)
            before = fingerprint(repo)
            check(fingerprint(repo) == before, "an unchanged tree prints the same fingerprint")
            (repo / "a.py").write_text("changed\n", encoding="utf-8")
            check(fingerprint(repo) != before, "a tracked edit changes the fingerprint")
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "a.py"], check=True)
            (repo / "new.txt").write_text("x", encoding="utf-8")
            check(fingerprint(repo) != before, "an untracked file changes the fingerprint")
            (repo / "new.txt").unlink()
            (repo / "folder").symlink_to(tmp, target_is_directory=True)
            linked = fingerprint(repo)
            (repo / "folder").unlink()
            (repo / "folder").symlink_to("nothing-here")
            check(len({before, linked, fingerprint(repo)}) == 3, "a link counts by its target, to a folder or to nothing")
            (repo / "folder").unlink()
            subprocess.run(["git", "init", "-q", str(repo / "inner")], check=True)
            nested = fingerprint(repo)
            (repo / "inner/x").write_text("x", encoding="utf-8")
            check(len({before, nested, fingerprint(repo)}) == 3, "a repository inside counts by its own state")
            shutil.rmtree(repo / "inner")
            Path(os.fsdecode(os.fsencode(repo) + b"/caf\xe9")).write_text("x", encoding="utf-8")
            check(fingerprint(repo) != before, "a file name that is not UTF-8 is read")
            pr = repo / "prompt.md"
            pr.write_text("Review the token handling in auth.py.\nConfig: api_key = <from vault>\n", encoding="utf-8")
            check(scan(pr) == 0, "prose about tokens and a placeholder pass the scan")
            for placeholder in ("HA_TOKEN=<token>", "HA_TOKEN='\u003ctoken>'", "HA_TOKEN=${VAR}",
                                "HA_TOKEN=REPLACE", "HA_TOKEN=REPLACE_ME"):
                check(scan_text(placeholder) == 0, "credential placeholders pass")
            for sample in ("key: -----BEGIN RSA PRIVATE KEY-----", "ghp_" + "a" * 36,
                           "https://admin:hunter22@10.0.0.1/", "password = s3cr3tvalue",
                           "eyJ" + "hbGciOiJIUzI1NiJ9." + "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0." + "abcdefghijklmn",
                           "HA_TOKEN=" + "a" * 40, "SERVICE_KEY=" + "a" * 40,
                           "APP_SECRET=" + "a" * 40, "DB_PASSWORD=" + "a" * 40,
                           "Authorization: Bearer " + "a" * 40, "x-api-key: " + "a" * 40):
                pr.write_text(sample + "\n", encoding="utf-8")
                check(scan(pr) == 1, f"secret shape caught: {sample[:12]}")
            for body in ("a" * 36, "123456_eyJ" + "a" * 30 + "." + "b_" * 40 + "." + "c-" * 200):
                sample = "Fixture " + "ghs_" + body
                check(scan_text(sample) == 1, "an installation credential blocks the prompt")
                check(sanitized_reason(sample) == "Fixture [redacted]", "the whole installation credential is removed")
        turn = '{"type":"turn.completed","usage":{}}'
        with tempfile.TemporaryDirectory() as tmp:
            ev, out, err = (Path(tmp) / name for name in ("events.jsonl", "reply.json", "stderr"))
            fixture = {"summary": "s", "fix_verdicts": [], "findings": [], "areas_checked_clean": []}
            out.write_text(json.dumps(fixture), encoding="utf-8")
            ev.write_text(turn + "\n", encoding="utf-8")
            check(run_status("r", ev, out, err, "0")["status"] == "read_nothing", "a clean review that opened nothing is no review")
            read = '{"type":"item.completed","item":{"type":"command_execution","command":"cat a"}}'
            ev.write_text(read + "\n" + turn + "\n", encoding="utf-8")
            got = run_status("r", ev, out, err, "0")
            check((got["status"], got["commands"]) == ("completed", 1), f"one that read a file completes: {got}")
        hop = '{"type":"item.completed","item":{"id":"item_2","type":"error","message":"model rerouted: gpt-6-sol -> gpt-6-astra (HighRiskCyberActivity)"}}'
        noise = '{"type":"item.completed","item":{"id":"item_0","type":"error","message":"collab spawn failed"}}'
        check(reroutes([noise, turn]) == ([], True), "an unrelated error item is no reroute")
        check(reroutes([noise, hop, turn])[0] == [("gpt-6-sol", "gpt-6-astra", "HighRiskCyberActivity")], "a reroute item is read with its reason")
        check(reroutes([hop])[1] is False, "a stream with no finished turn says so")
        with tempfile.TemporaryDirectory() as tmp:
            ev = Path(tmp) / "events1.jsonl"
            ev.write_text("\n".join([noise, turn]) + "\n", encoding="utf-8")
            check(model(ev, "gpt-6-sol") == 0, "no reroute exits 0")
            ev.write_text("\n".join([noise, hop, turn]) + "\n", encoding="utf-8")
            check(model(ev, "gpt-6-sol") == 1, "a reroute to another model exits 1")
            check(model(ev, "gpt-6-astra") == 0, "a reroute to the model asked for is not flagged")
            ev.write_text(noise + "\n", encoding="utf-8")
            check(model(ev, "gpt-6-sol") == 2, "no finished turn exits 2, never 0")
    except AssertionError as exc:
        print(f"review_evidence selftest: FAIL after {checks} checks ({exc})")
        return 1
    print(f"review_evidence selftest: PASS ({checks} checks)")
    return 0


def check_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="review_evidence.py")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("quotes", "model", "verdicts"):
        commands.add_parser(name).add_argument("review_id")
    commands.choices["verdicts"].add_argument("ids", help="the earlier findings, as login-r1/F1,login-r1/F2")
    args = parser.parse_args(argv)
    run, binding = kept_run(args.review_id)
    if args.command == "model":
        return model(run / "events.jsonl", binding["model"])
    if binding["schema"] != REVIEW:
        raise ValueError(f"{args.review_id} asked for a recommendation, so it has no findings.")
    reply = structured_reply(artifact_text(run / "reply.json"), REVIEW)
    if args.command == "quotes":
        return quotes(reply["findings"], functools.partial(committed, Path(binding["repository"]), binding["head"]))
    return verdicts(reply["fix_verdicts"], [i for i in args.ids.split(",") if i])


COMMANDS = {"status": status_cli, "submit": submit_cli, "quotes": check_cli, "model": check_cli, "verdicts": check_cli}


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in COMMANDS:
        command = COMMANDS[sys.argv[1]]
        try:
            return command(sys.argv[1:] if command is check_cli else sys.argv[2:])
        except subprocess.CalledProcessError:
            print("Could not resolve or fingerprint the requested Git checkout.", file=sys.stderr)
        except (OSError, ValueError) as exc:
            print(sanitized_reason(str(exc)), file=sys.stderr)
        return 2
    if "--selftest" in sys.argv:
        return _selftest()
    if len(sys.argv) == 3 and sys.argv[1] == "fingerprint":
        print(fingerprint(Path(sys.argv[2])))
        return 0
    if len(sys.argv) == 3 and sys.argv[1] == "scan":
        return scan(Path(sys.argv[2]))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
