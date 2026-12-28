#!/usr/bin/env python3
"""The Codex reviews this machine runs: how one is started and stopped, which are running, what they do.

  python3 review_runs.py list [--all]        # running reviews, then the ten latest that ended
  python3 review_runs.py cancel <review-id>  # stop one; it does not count as a round
  python3 review_runs.py --selftest

`review_evidence.py submit` starts every review through `launcher` and `run`. Codex and everything it
starts live in one systemd scope named after the run, so a timeout, a cancel and a stopped launcher end
all of it by that name: no process number is kept, and a helper that leaves Codex's session is still in
the scope. A launcher that is killed outright leaves the scope working; it stays listed as running, can
be cancelled, and ends at the timeout.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import review_evidence as evidence

GRACE = 5
LATEST = 10
QUIET = 5  # minutes without an event before `list` says so


def _name(run: Path) -> str:
    return hashlib.sha256(str(run.resolve()).encode()).hexdigest()[:16]


def _scope(run: Path) -> str:
    return f"codex-review-{_name(run)}.scope"


def _systemctl(verb: str, run: Path) -> int:
    return subprocess.run(["systemctl", "--user", "--quiet", verb, _scope(run)], check=False,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode


def running(run: Path) -> bool:
    """The launcher holds its lock for as long as it lives; without it, the scope says."""
    try:
        with (run / "launcher").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return not (run / "exit-code").is_file() and _systemctl("is-active", run) == 0


@contextlib.contextmanager
def launcher(run: Path, facts: dict) -> Iterator[None]:
    """Hold the run's lock until its record is written, and register the run for `list`."""
    with (run / "launcher").open("w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        known = evidence.state_dir() / "runs"
        known.mkdir(parents=True, exist_ok=True)
        evidence.write_artifact(known / f"{_name(run)}.json",
                                json.dumps({"run": str(run.resolve()), "started": time.time(), **facts}))
        yield


def cancelled(run: Path) -> bool:
    return (run / "cancelled").is_file()


def run(command: list[str], prompt: bytes, run_dir: Path, stdout, stderr, timeout: float) -> str:
    """Codex's exit code; 124 at the timeout, 143 when this launcher was told to stop."""

    def stop(*_: object) -> None:
        raise SystemExit

    scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={_scope(run_dir)}",
             f"--property=RuntimeMaxSec={int(timeout) + 60}", f"--property=TimeoutStopSec={GRACE}", "--"]
    before = signal.signal(signal.SIGTERM, stop)
    try:
        return str(subprocess.run([*scope, *command], input=prompt, stdout=stdout, stderr=stderr,
                                  check=False, timeout=timeout).returncode)
    except subprocess.TimeoutExpired:
        return "124"
    except SystemExit:
        return "143"
    finally:
        signal.signal(signal.SIGTERM, before)
        _systemctl("stop", run_dir)  # a helper can outlive Codex on every one of these paths


def entries() -> list[dict]:
    """The registered runs whose files still exist, oldest first."""
    found = [json.loads(evidence.artifact_text(path)) for path in (evidence.state_dir() / "runs").glob("*.json")]
    return sorted((e for e in found if (Path(e["run"]) / "review.json").is_file()), key=lambda e: e["started"])


def last_command(run_dir: Path) -> str:
    """The last command Codex began."""
    last = ""
    for event in evidence.parse_events(evidence.artifact_text(run_dir / "events.jsonl", errors="replace").splitlines()):
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "command_execution":
            last = str(item.get("command") or last)
    return evidence.sanitized_reason(last)[:100]


def line(entry: dict) -> str:
    now = time.time()
    run_dir = Path(entry["run"])
    live = running(run_dir)
    status = evidence.bound_status(run_dir)
    ended = run_dir / "exit-code"
    until = now if live else ended.stat().st_mtime if ended.is_file() else None
    took = f"{int(until - entry['started']) // 60} min" if until else "?"
    last = last_command(run_dir) if live else ""
    quiet = int(now - (run_dir / "events.jsonl").stat().st_mtime) // 60 if last else 0
    tail = f"quiet {quiet} min, last: {last}" if quiet >= QUIET else f"last: {last}" if last else f"{status['finding_count']} findings" if "finding_count" in status else ""
    parts = [status["status"], took, run_dir.name, Path(entry["repository"]).name, entry["model"], entry["effort"],
             f"{status['commands']} commands", tail]
    return "  ".join(part for part in parts if part)


def list_runs(everything: bool) -> int:
    known = entries()
    live = [entry for entry in known if running(Path(entry["run"]))]
    ended = [entry for entry in known if entry not in live]
    for entry in live + (ended if everything else ended[-LATEST:])[::-1]:
        print(line(entry))
    if not known:
        print("No Codex review is on record.")
    return 0


def cancel(review_id: str) -> int:
    live = [Path(e["run"]) for e in entries() if Path(e["run"]).name == review_id and running(Path(e["run"]))]
    if len(live) != 1:
        print(f"{len(live)} running reviews are called {review_id}.", *live, sep="\n", file=sys.stderr)
        return 2
    run_dir = live[0]
    evidence.write_artifact(run_dir / "cancelled", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    deadline = time.monotonic() + 4 * GRACE
    while running(run_dir) and time.monotonic() < deadline:  # asked again, for a scope that was only starting
        _systemctl("stop", run_dir)
        time.sleep(0.1)
    status = evidence.bound_status(run_dir)
    print(json.dumps(status))
    return 0 if status["status"] == "cancelled" else 1


# Stands in for codex: a first process that passes no signal on, a worker, and a helper in a session of its own.
FAKE = """#!/bin/sh
trap 'exit 143' TERM
cat > /dev/null
echo '{"type":"thread.started","thread_id":"t"}'
echo '{"type":"turn.started"}'
echo '{"type":"item.completed","item":{"type":"command_execution","command":"rg -n first"}}'
echo '{"type":"item.started","item":{"type":"command_execution","command":"rg -n second"}}'
[ -z "$FAKE_FAILS" ] || echo '{"type":"turn.failed","error":{"message":"no"}}'
setsid sleep 120 &
a=$!
sleep 120 &
echo "$a $!" > "$FAKE_PID.tmp" && mv "$FAKE_PID.tmp" "$FAKE_PID"
wait
"""


def _selftest() -> int:
    checks = 0

    def check(ok: bool, what: str) -> None:
        nonlocal checks
        checks += 1
        if not ok:
            raise AssertionError(what)

    def until(test, seconds: float = 15) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if test():
                return True
            time.sleep(0.05)
        return False

    here = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        repo, art, pid_file = t / "repo", t / "state/reviews", t / "pid"
        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        subprocess.run([*git, "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run([*git, "-C", str(repo), "commit", "-qm", "t"], check=True)
        (t / "bin").mkdir()
        (t / "bin/codex").write_text(FAKE, encoding="utf-8")
        (t / "bin/codex").chmod(0o755)
        (t / "p.md").write_text("Review it.\n", encoding="utf-8")
        env = {**os.environ, "PATH": f"{t / 'bin'}:{os.environ['PATH']}", "FAKE_PID": str(pid_file),
               "CODEX_REVIEW_STATE": str(t / "state")}

        def start(review_id: str, *more: str, **extra: str) -> subprocess.Popen:
            pid_file.unlink(missing_ok=True)
            return subprocess.Popen(
                [sys.executable, str(here / "review_evidence.py"), "submit", review_id, str(repo), "HEAD", "HEAD",
                 str(t / "p.md"), "m", "low", *more],
                env={**env, **extra}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def workers() -> list[int]:
            check(until(pid_file.is_file), "the fake Codex starts")
            return [int(pid) for pid in pid_file.read_text().split()]

        def gone(pids: list[int]) -> bool:
            return until(lambda: not any(Path(f"/proc/{pid}").exists() for pid in pids))

        def ask(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, str(here / "review_runs.py"), *args], check=False, env=env,
                                  capture_output=True, text=True)

        def status(review_id: str) -> str:
            return evidence.bound_status(art / review_id)["status"]

        def rounds() -> list[str]:
            code = "import review_evidence as e; print(*[r['review_id'] for r in e.earlier_rounds('thing')])"
            return subprocess.run([sys.executable, "-c", code], cwd=here, env=env, check=True,
                                  capture_output=True, text=True).stdout.split()

        try:
            check("No Codex review" in ask("list").stdout, "an empty record is said")

            bare = t / "bare"
            bare.mkdir()
            for tool in ("git", "systemctl", "systemd-run"):
                (bare / tool).symlink_to(shutil.which(tool))
            refused = start("none", "--subject", "thing", PATH=str(bare))
            said = refused.communicate(timeout=30)[1]
            check(refused.returncode == 2 and "Codex CLI" in said and not (art / "none").exists(),
                  f"a missing Codex is said before anything is recorded: {said}")

            submit = start("one", "--subject", "thing")
            pids = workers()
            check(status("one") == "running", "a working review reads as running")
            shown = ask("list").stdout
            check(shown.startswith("running") and "1 commands" in shown and "last: rg -n second" in shown,
                  f"the list shows what a running review does: {shown}")
            os.utime(art / "one/events.jsonl", (time.time() - 420,) * 2)
            check("quiet 7 min, last: rg -n second" in ask("list").stdout, "a review with no news for minutes says so")
            check(ask("cancel", "two").returncode == 2, "an unknown review is not cancelled")
            stopped = ask("cancel", "one")
            check(stopped.returncode == 0 and json.loads(stopped.stdout)["status"] == "cancelled", f"cancel says so: {stopped}")
            submit.communicate(timeout=30)
            check(gone(pids), "a cancel ends the worker and the helper")
            check((art / "one/checkout-after").is_file(), "a cancelled run records the checkout")
            check(ask("cancel", "one").returncode == 2, "an ended review is not cancelled again")
            check(ask("list").stdout.startswith("cancelled"), "the list keeps the cancelled run")
            (art / "one").rename(t / "moved")
            check(rounds() == [], "a cancelled run whose files are gone is still no round")

            submit = start("early", "--subject", "thing")
            check(until(lambda: running(art / "early")), "the launcher holds its lock")
            check(ask("cancel", "early").returncode == 0, "a review cancelled while it starts is cancelled")
            submit.communicate(timeout=30)
            check(not running(art / "early") and status("early") == "cancelled", "and stays so")

            submit = start("failed", "--subject", "thing", FAKE_FAILS="1")
            pids = workers()
            check(status("failed") == "running", "a review still ending reads as running")
            check(ask("cancel", "failed").returncode == 0, "a cancel wins over a failed turn")
            submit.communicate(timeout=30)

            submit = start("two", "--subject", "thing", "--timeout", "2")
            pids = workers()
            result = json.loads(submit.communicate(timeout=30)[0])
            check(result["exit_code"] == 124 and result["status"] == "unfinished", "a timeout stays unfinished")
            check(gone(pids), "a timeout ends the worker and the helper")

            submit = start("three", "--consult")
            pids = workers()
            submit.terminate()
            submit.communicate(timeout=30)
            check(gone(pids) and status("three") == "unfinished", "a stopped launcher ends the review")

            submit = start("four", "--consult")
            pids = workers()
            submit.kill()
            submit.communicate(timeout=30)
            check(status("four") == "running", "a review whose launcher was killed is still listed as running")
            check(ask("cancel", "four").returncode == 0 and gone(pids), "and can be cancelled")
        except AssertionError as exc:
            print(f"review_runs selftest: FAIL after {checks} checks ({exc})")
            return 1
        finally:
            for left in art.iterdir() if art.is_dir() else ():
                _systemctl("stop", left)
    print(f"review_runs selftest: PASS ({checks} checks)")
    return 0


def main() -> int:
    if sys.argv[1:] == ["--selftest"]:
        return _selftest()
    parser = argparse.ArgumentParser(prog="review_runs.py", description="Codex reviews on this machine")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="running reviews, then the latest that ended").add_argument("--all", action="store_true")
    commands.add_parser("cancel", help="stop a running review").add_argument("review_id")
    args = parser.parse_args()
    return list_runs(args.all) if args.command == "list" else cancel(args.review_id)


if __name__ == "__main__":
    sys.exit(main())
