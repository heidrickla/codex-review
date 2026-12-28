"""The round rules, what counts as a finished review, and the commands the skills give."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import review_evidence as ev
import review_runs

FINDING = {"id": "F1", "category": "bug", "severity": "low", "confidence": "confirmed", "title": "t", "file": "a.py", "line": 1,
           "quote": "one", "scenario": "s", "ordinary_trigger": "o", "evidence": "e", "invariant": "i",
           "root_cause": "two owners", "instances": [], "fix": "f"}
REPLY = {"summary": "s", "fix_verdicts": [], "findings": [FINDING], "areas_checked_clean": []}
DECISION = {"framing_wrong": "", "recommendation": "r", "reasoning": "r", "evidence": [], "gives_up": "", "not_yet": ""}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(repo), *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class Case(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        patch = mock.patch.dict(os.environ, {"CODEX_REVIEW_STATE": str(self.tmp / "state")})
        patch.start()
        self.addCleanup(patch.stop)
        self.repo = self.repository("repo")

    def repository(self, name: str) -> Path:
        repo = self.tmp / name
        repo.mkdir()
        git(repo, "init", "-q")
        self.commit(repo, "one\ntwo\nthree\n")
        return repo

    def commit(self, repo: Path, text: str) -> str:
        (repo / "a.py").write_text(text, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "t")
        return git(repo, "rev-parse", "HEAD")

    def kept(self, review_id: str, reply: object, *, schema: str = ev.REVIEW, commands: int = 1, exit_code: str = "0") -> Path:
        run = ev.run_directory(review_id)
        run.mkdir(parents=True)
        checkout = ev.fingerprint(self.repo)
        head = git(self.repo, "rev-parse", "HEAD")
        (run / "review.json").write_text(json.dumps({
            "review_id": review_id, "repository": str(self.repo), "base": head, "head": head, "schema": schema,
            "model": "m", "checkout": checkout, "uncommitted_changes": False}), encoding="utf-8")
        events = [{"type": "item.completed", "item": {"type": "command_execution", "command": "cat a.py"}}] * commands
        (run / "events.jsonl").write_text("\n".join(map(json.dumps, [*events, {"type": "turn.completed"}])), encoding="utf-8")
        (run / "reply.json").write_text(json.dumps(reply), encoding="utf-8")
        (run / "checkout-after").write_text(checkout, encoding="utf-8")
        (run / "exit-code").write_text(exit_code, encoding="utf-8")
        return run


class Sweep(Case):
    def sweep(self, *sites: str, command: str = "grep -n t a.py") -> None:
        path = self.tmp / "sweep"
        path.write_text("\n".join(["Root cause: x", f"Command: {command}", *(f"Site: {s}" for s in sites)]), encoding="utf-8")
        ev.check_sweep(path, self.repo)

    def test_every_printed_place_is_listed(self) -> None:
        self.sweep("2 owner", "3 owner note")

    def test_a_stale_list_of_the_same_length_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "1 not listed .*3:three.*1 not printed .1."):
            self.sweep("1 owner", "2 owner")

    def test_a_line_number_does_not_name_a_longer_one(self) -> None:
        with self.assertRaisesRegex(ValueError, "do not match"):
            self.sweep("a.py:1 owner", command="echo a.py:12: x")

    def test_a_path_with_spaces_is_a_place(self) -> None:
        self.sweep("my file.py:3 owner", command="echo 'my file.py:3: x'")

    def test_a_search_that_fails_before_a_pipe_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "command failed"):
            self.sweep("2 owner", "3 owner", command="grep -n t a.py gone.py | cut -d: -f2- | sort")

    def test_a_place_outside_the_owner_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "go around the owner"):
            self.sweep("2 owner", "3 outside")


class Rounds(Case):
    def test_a_fix_as_long_as_what_it_replaces_does_not_shrink(self) -> None:
        since = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "adds 1 lines and removes 1"):
            ev.check_shrinks(self.repo, since, self.commit(self.repo, "one\ntwo\nfour\n"))
        ev.check_shrinks(self.repo, since, self.commit(self.repo, "one\n"))

    def test_the_last_round_here_is_the_baseline(self) -> None:
        here = git(self.repo, "rev-parse", "HEAD")
        there = self.commit(self.repository("other"), "elsewhere\n")
        self.assertEqual(ev.last_head_here(self.repo, [{"head": here}, {"head": there}]), here)
        self.assertIsNone(ev.last_head_here(self.repo, [{"head": there}]))

    def test_earlier_findings_carry_their_review(self) -> None:
        runs = [self.kept("a-r1", REPLY), self.kept("a-r2", REPLY)]
        text = ev.earlier_findings([{"review_id": run.name, "run": str(run)} for run in runs])
        self.assertIn("a-r1/F1: t; root cause: two owners", text)
        self.assertIn("a-r2/F1", text)

    def test_a_malformed_earlier_answer_is_said(self) -> None:
        for reply in ([], {"findings": ["x"]}, None):
            with self.subTest(reply=reply):
                run = self.kept(f"r{len(str(reply))}", reply)
                self.assertIn("not readable", ev.earlier_findings([{"review_id": "r", "run": str(run)}]))

    def test_the_rca_names_each_review_by_its_whole_name(self) -> None:
        path = self.tmp / "rca"
        path.write_text("login-r10 missed it\nRedesign: x", encoding="utf-8")
        ev.check_rca(path, ["login-r10"], goal=False)
        with self.assertRaisesRegex(ValueError, "does not name login-r1"):
            ev.check_rca(path, ["login-r1"], goal=False)

    def test_one_review_of_a_subject_at_a_time(self) -> None:
        with ev.subject_turn("login"), ev.subject_turn("other"):
            with self.assertRaisesRegex(ValueError, "Another review of login"), ev.subject_turn("login"):
                pass
        with ev.subject_turn("login"):
            pass

    def test_a_review_whose_launcher_died_still_blocks_its_subject(self) -> None:
        ledger = ev.subject_ledger("login")
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({"review_id": "r1", "run": str(self.tmp)}) + "\n", encoding="utf-8")
        with mock.patch.object(review_runs, "running", return_value=True), self.assertRaisesRegex(ValueError, "r1 of login"):
            with ev.subject_turn("login"):
                pass


class Outcome(Case):
    def test_the_answer_must_be_of_the_kind_asked_for(self) -> None:
        for name, reply, schema, status in (("a", REPLY, ev.REVIEW, "completed"), ("b", DECISION, ev.CONSULT, "completed"),
                                            ("c", DECISION, ev.REVIEW, "result_missing"), ("d", REPLY, ev.CONSULT, "result_missing")):
            with self.subTest(name):
                self.assertEqual(ev.bound_status(self.kept(name, reply, schema=schema))["status"], status)

    def test_a_cancelled_review_that_did_not_finish_is_cancelled_whatever_its_exit_code(self) -> None:
        run = self.kept("a", "")
        (run / "events.jsonl").write_text('{"type":"turn.started"}', encoding="utf-8")
        (run / "cancelled").touch()
        self.assertEqual(ev.bound_status(run)["status"], "cancelled")

    def test_an_answer_that_was_already_whole_stays_completed(self) -> None:
        run = self.kept("a", REPLY)
        (run / "cancelled").touch()
        self.assertEqual(ev.bound_status(run)["status"], "completed")

    def test_quotes_are_read_from_the_reviewed_commit(self) -> None:
        self.kept("a", REPLY)
        (self.repo / "a.py").write_text("edited since\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ev.check_cli(["quotes", "a"]), 0)

    def test_a_quote_outside_the_repository_is_not_looked_up(self) -> None:
        outside = self.tmp / "x"
        outside.write_text("one\n", encoding="utf-8")
        for file in (str(outside), "../x", ""):
            self.assertEqual(ev.check_quote(self.repo, "HEAD", {**FINDING, "file": file}), "file-missing")

    def test_one_verdict_does_not_answer_two_findings(self) -> None:
        closed = {"id": "F1", "verdict": "closed", "gap_root_cause": ""}
        partly = {"id": "F1", "verdict": "partly_closed", "gap_root_cause": ""}
        for rows, expected, exit_code in (([closed], ["F1"], 0), ([closed], ["F1", "F1"], 1), ([closed], ["F1", "F2"], 1),
                                          ([closed, closed], ["F1"], 1), ([closed], [], 1), ([partly], ["F1"], 1),
                                          ([{**partly, "gap_root_cause": "a list over an open set"}], ["F1"], 0)):
            with self.subTest(rows=rows, expected=expected), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ev.verdicts(rows, expected), exit_code)

    def test_a_quote_is_found_by_where_it_starts(self) -> None:
        lines = [f"line {n} text" for n in range(1, 41)]
        self.commit(self.repo, "\n".join(lines))
        for line, quote, said in ((3, "line 3 text", "at-line"), (3, "line   3\ttext", "at-line"), (6, "line 3 text", "at-line"),
                                  (7, "line 3 text", "moved (line 3)"), (3, "\n".join(lines[2:30]), "at-line"),
                                  (3, "3 text\nline 4", "at-line"), (3, "line 99", "not-found"), (3, " ", "not-found (no quote)")):
            with self.subTest(line=line, quote=quote[:20]):
                self.assertEqual(ev.check_quote(self.repo, "HEAD", {**FINDING, "line": line, "quote": quote}), said)

    def test_a_consult_has_no_findings_to_check(self) -> None:
        self.kept("a", DECISION, schema=ev.CONSULT)
        with self.assertRaisesRegex(ValueError, "no findings"):
            ev.check_cli(["quotes", "a"])

    def test_an_answer_about_files_that_changed_is_stale_and_still_a_round(self) -> None:
        run = self.kept("a", REPLY)
        (run / "checkout-after").write_text("other", encoding="utf-8")
        self.assertEqual(ev.bound_status(run)["status"], "stale")
        self.assertTrue(ev.round_completed({"run": str(run)}))


class Setup(Case):
    def test_a_missing_package_is_said_before_the_run(self) -> None:
        with mock.patch.dict(sys.modules, {"jsonschema": None}), self.assertRaisesRegex(ValueError, "package jsonschema for "):
            ev.check_requirements()

    def test_only_this_user_can_enter_the_state(self) -> None:
        ev.make_state_dir()
        self.assertEqual(ev.state_dir().stat().st_mode & 0o777, 0o700)


class Submit(Case):
    def submit(self, text: str = "Review it.") -> dict:
        prompt = self.tmp / "p.md"
        prompt.write_text(text, encoding="utf-8")
        args = ev.submit_parser().parse_args(["a", str(self.repo), "HEAD", "HEAD", str(prompt), "default", "low", "--consult"])
        with mock.patch.object(ev, "check_requirements"), mock.patch.object(ev, "codex_command", return_value=["codex"]), \
                mock.patch.object(review_runs, "run", side_effect=self.codex) as self.launched:
            return ev.submit(args)

    def codex(self, command: list[str], prompt: bytes, run: Path, events, _stderr, _timeout) -> str:
        events.write(b'{"type":"turn.completed"}')
        (run / "reply.json").write_text(json.dumps(DECISION), encoding="utf-8")
        return "0"

    def test_a_retry_returns_the_first_answer_and_another_question_needs_a_new_id(self) -> None:
        self.assertEqual(self.submit()["status"], "completed")
        self.assertNotIn("-m", self.launched.call_args.args[0])
        (self.repo / "a.py").write_text("edited since\n", encoding="utf-8")
        self.assertEqual(self.submit()["status"], "completed")
        self.launched.assert_not_called()
        with self.assertRaisesRegex(ValueError, "new ID"):
            self.submit("Something else.")

    def test_a_checkout_that_moves_during_preparation_is_not_sent(self) -> None:
        with mock.patch.object(ev, "fingerprint", side_effect=["before", "after"]), self.assertRaisesRegex(ValueError, "changed while"):
            self.submit()
        self.launched.assert_not_called()


class Skills(unittest.TestCase):
    def test_the_submit_examples_are_accepted(self) -> None:
        for name in ("review", "consult"):
            text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            line = re.search(r'review_evidence.py" submit (.*)', text)[1]
            args = ev.submit_parser().parse_args(re.sub(r"<[^>]*>", "x", line).split())
            self.assertEqual((args.effort, bool(args.subject), args.consult), ("x", name == "review", name == "consult"))

    def test_every_command_in_the_skills_runs_from_the_installed_plugin(self) -> None:
        known = {"review_evidence.py": {*ev.COMMANDS}, "review_runs.py": {"list", "cancel"}}
        seen = 0
        for skill in ROOT.glob("skills/*/SKILL.md"):
            text = skill.read_text(encoding="utf-8")
            for match in re.finditer(r'(\S*\s*\S*)(review_\w+\.py)"? (\w+)', text):
                seen += 1
                with self.subTest(skill=skill.parent.name, command=match[0]):
                    self.assertTrue(match[1].endswith('python3 "${CLAUDE_PLUGIN_ROOT}/scripts/'))
                    self.assertIn(match[3], known[match[2]])
        self.assertGreater(seen, 6)


if __name__ == "__main__":
    unittest.main()
