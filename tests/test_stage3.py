"""Stage 3: implicit corrections, repeated failures, review findings, deferred backlog, eval, import."""
from __future__ import annotations

import io
import json
import os
import random
import re
import resource
import statistics
import subprocess
import sys
from pathlib import Path
from unittest import mock

from intern_agent import distill, evaluate, events, hooks, implicit, review
from intern_agent.config import load
from test_distill_recall import StageOneCase

REPO = Path(__file__).resolve().parents[1]
FAKE_EVAL = Path(__file__).with_name("fake_eval_llm.py")
STOP_BUDGET_MS = float(os.environ.get("INTERN_STOP_BUDGET_MS", "80"))
REJECTION = ("The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file "
             "edit, the new_string was NOT written to the file). STOP what you are doing and wait for the user to "
             "tell you how to proceed.")


def human(text: str) -> dict:
    return {"type": "user", "origin": {"kind": "human"}, "message": {"content": text}}


def call(tool_id: str, name: str, **tool_input) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tool_id, "name": name,
                                                          "input": tool_input}]}}


def result(tool_id: str, text: str, error: bool = False, use_result=None, extra_text=()) -> dict:
    content = [{"type": "tool_result", "tool_use_id": tool_id, "content": text, "is_error": error}]
    content += [{"type": "text", "text": t} for t in extra_text]
    record = {"type": "user", "message": {"role": "user", "content": content}}
    if use_result is not None:
        record["toolUseResult"] = use_result
    return record


class Stage3Case(StageOneCase):
    def setUp(self) -> None:
        super().setUp()
        self.session = "s-" + os.urandom(4).hex()
        folder = self.claude / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.work))
        folder.mkdir(parents=True, exist_ok=True)
        self.transcript = folder / f"{self.session}.jsonl"
        os.environ["CLAUDE_CODE_SESSION_ID"] = self.session  # as in a hook process

    def tearDown(self) -> None:
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        super().tearDown()

    def write(self, *records: dict) -> None:
        with self.transcript.open("a", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(dict(record, cwd=str(self.work))) + "\n")

    def stop(self) -> dict:
        data = {"session_id": self.session, "transcript_path": str(self.transcript), "cwd": str(self.work)}
        return implicit.scan(self.home, data, self.store.events_path, str(self.claude))

    def stop_hook(self) -> None:
        data = {"session_id": self.session, "transcript_path": str(self.transcript), "cwd": str(self.work)}
        hooks.stop(data, load(), launch=lambda home: None)

    def prompt(self, text: str) -> None:
        self.write(human(text))
        data = {"session_id": self.session, "transcript_path": str(self.transcript), "cwd": str(self.work),
                "prompt": text}
        hooks.user_prompt(data, load())

    def gate(self, gate: str) -> list:
        return [e for e in events.read(self.store.events_path) if e.get("gate") == gate]


class RejectionTest(Stage3Case):
    def test_rejected_tool_call_with_and_without_reason(self) -> None:
        self.write(human("clean the build"), call("t1", "Bash", command="rm -rf build"),
                   result("t1", REJECTION, True, "User rejected tool use"))
        self.write(call("t2", "Bash", command="rm -rf dist"),
                   result("t2", REJECTION, True, None, ("[Request interrupted by user for tool use]",
                                                        "do not delete dist, use make clean")))
        self.stop_hook()
        first, second = self.gate("implicit-correction")
        self.assertEqual(first["signal"], ["rejected-tool"])
        self.assertEqual((first["tool"], first["rejected"]), ("Bash", "Bash rm -rf build"))
        self.assertNotIn("excerpt", first)
        self.assertEqual(second["excerpt"], "do not delete dist, use make clean")
        self.assertTrue(second["provenance"]["verified"])
        self.assertFalse(distill.untrusted(second))
        self.stop_hook()  # read once: the next Stop starts after it
        self.assertEqual(len(self.gate("implicit-correction")), 2)

    def test_lookalikes_are_not_rejections(self) -> None:
        self.write(human("go"), call("t1", "Bash", command="echo x; exit 1"),
                   result("t1", "Exit code 1\n" + REJECTION, True, "Error: Exit code 1"),
                   call("t2", "mcp__srv__do", q="x"), result("t2", REJECTION, True, "Error: " + REJECTION),
                   call("t3", "Bash", command="echo"), result("t3", REJECTION, False, "User rejected tool use"))
        self.assertEqual(self.stop()["rejections"], 0)
        self.assertEqual(self.gate("implicit-correction"), [])

    def test_unverified_transcript_is_not_read(self) -> None:
        self.write(human("go"), call("t1", "Bash", command="rm x"), result("t1", REJECTION, True, "User rejected tool use"))
        os.environ["CLAUDE_CODE_SESSION_ID"] = "someone-else"
        self.assertEqual(self.stop(), {})
        os.environ["CLAUDE_CODE_SESSION_ID"] = self.session
        data = {"session_id": self.session, "transcript_path": str(self.root / "elsewhere.jsonl"), "cwd": str(self.work)}
        self.assertEqual(implicit.scan(self.home, data, self.store.events_path, str(self.claude)), {})
        self.assertEqual(self.gate("implicit-correction"), [])

    def test_rejection_in_an_interrupted_turn_is_seen_by_the_next_stop(self) -> None:
        self.write(human("one"), call("t0", "Read", file_path="a.py"), result("t0", "ok"))
        self.stop()
        self.write(human("two"), call("t1", "Bash", command="git push --force"),
                   result("t1", REJECTION, True, "User rejected tool use"),  # no Stop after an interrupt
                   human("three"), call("t2", "Read", file_path="b.py"), result("t2", "ok"))
        self.assertEqual(self.stop()["rejections"], 1)


class RepeatedFailureTest(Stage3Case):
    def fail(self, n: int, command: str = "npm run  build") -> None:
        for i in range(n):
            tid = f"f{os.urandom(3).hex()}"
            self.write(call(tid, "Bash", command=command.replace("  ", " " * (i + 1))),
                       result(tid, "Exit code 2\nerror TS2304: cannot find name", True, "Error: Exit code 2"))

    def test_three_failures_make_one_untrusted_papercut(self) -> None:
        self.write(human("build it"))
        self.fail(2)
        self.stop()
        self.assertEqual(self.gate("papercut"), [])
        self.fail(2)  # across Stops: the count is kept per session
        self.stop()
        [event] = self.gate("papercut")
        self.assertEqual((event["kind"], event["target"]), ("repeated-failure", "npm run build"))
        self.assertIn("failed 3 times", event["happened"])
        self.assertTrue(distill.untrusted(event))  # the command and its output are the agent's own text
        self.fail(3)
        self.stop()
        self.assertEqual(len(self.gate("papercut")), 1)  # reported once per session

    def test_different_commands_do_not_add_up(self) -> None:
        self.write(human("x"))
        for command in ("make a", "make b", "make c"):
            self.fail(1, command)
        self.assertEqual(self.stop()["repeated"], 0)


class RevertTest(Stage3Case):
    def edit(self, path: Path, old: str, new: str) -> None:
        path.write_text(new, encoding="utf-8")
        tid = "e" + os.urandom(3).hex()
        self.write(call(tid, "Edit", file_path=str(path), old_string=old, new_string=new),
                   result(tid, "updated", False, {"filePath": str(path), "oldString": old, "newString": new,
                                                  "originalFile": old, "structuredPatch": [], "userModified": False,
                                                  "replaceAll": False}))

    def test_user_puts_the_file_back(self) -> None:
        target = self.work / "app.py"
        self.write(human("rename it"))
        self.edit(target, "x = 1\n", "y = 1\n")
        self.assertEqual(self.stop()["edits"], 1)
        target.write_text("x = 1\n", encoding="utf-8")  # the user undoes the agent's change
        self.prompt("leave it as it was and do the other thing")
        [event] = self.gate("implicit-correction")
        self.assertEqual(event["signal"], ["reverted"])
        self.assertEqual(event["reverted"], [str(target)])
        self.assertTrue(event["provenance"]["verified"])
        self.assertEqual(event["provenance"]["source"], "files")
        self.prompt("ok")
        self.assertEqual(len(self.gate("implicit-correction")), 1)  # one change, one event

    def test_created_file_deleted_counts_as_revert(self) -> None:
        target = self.work / "new.txt"
        target.write_text("hello", encoding="utf-8")
        self.write(human("add a file"), call("w1", "Write", file_path=str(target), content="hello"),
                   result("w1", "created", False, {"type": "create", "filePath": str(target), "content": "hello",
                                                   "originalFile": None, "structuredPatch": []}))
        self.stop()
        target.unlink()
        self.prompt("please continue with the plan as discussed earlier today, step two of the list")
        self.assertEqual(self.gate("implicit-correction")[0]["signal"], ["reverted"])

    def test_other_changes_need_a_short_or_correcting_prompt(self) -> None:
        target = self.work / "a.py"
        self.write(human("go"))
        self.edit(target, "a\n", "b\n")
        self.stop()
        target.write_text("c\n", encoding="utf-8")
        self.prompt("Now please write the documentation for the new command line flags, with examples for each "
                    "of them, and keep it short and in the README under the usage section, after the install part.")
        self.assertEqual(self.gate("implicit-correction"), [])
        target.write_text("d\n", encoding="utf-8")
        self.prompt("hmm")  # short, but not a correction: an edit (not a revert) needs a correcting prompt
        self.assertEqual(self.gate("implicit-correction"), [])
        target.write_text("e\n", encoding="utf-8")
        self.prompt("no, that is wrong")
        [event] = self.gate("implicit-correction")
        self.assertEqual(event["signal"], ["edited-after-agent"])

    def test_untouched_files_and_agent_bash_changes_are_quiet(self) -> None:
        target = self.work / "a.py"
        self.write(human("go"))
        self.edit(target, "a\n", "b\n")
        self.stop()
        self.prompt("ok")  # nothing changed
        target.write_text("a\n", encoding="utf-8")  # the agent's own Bash in the next turn
        self.write(call("b1", "Bash", command="git checkout a.py"), result("b1", ""))
        self.stop()  # Stop takes the new state as the baseline
        self.prompt("ok")
        self.assertEqual(self.gate("implicit-correction"), [])

    def test_big_files_and_file_cap(self) -> None:
        big = self.work / "big.bin"
        big.write_bytes(b"x" * (implicit.MAX_HASH_BYTES + 1))
        self.assertIsNone(implicit.file_sha(str(big)))
        fifo = self.work / "pipe"
        os.mkfifo(fifo)
        self.assertIsNone(implicit.file_sha(str(fifo)))  # never opened: it would block
        self.write(human("go"))
        for i in range(implicit.MAX_FILES + 5):
            self.edit(self.work / f"f{i}.txt", "a", "b")
        self.assertEqual(self.stop()["edits"], implicit.MAX_FILES)


class ReviewFindingTest(Stage3Case):
    def test_capture_validates_and_marks_agent(self) -> None:
        event = self.capture("review-finding", {"reviewer": "code-reviewer", "file": "src/a.py", "line": 12,
                                                "severity": "Yüksek", "finding": "N+1 query in loop",
                                                "fix": "batch the query"})
        self.assertEqual((event["severity"], event["line"], event["paths"]), ("high", "12", ["src/a.py"]))
        self.assertTrue(distill.untrusted(event))  # written from an agent session (this test's env)
        for bad in ({"file": "a"}, {"finding": "x", "severity": "huge"}, {"finding": "x", "line": "ten"}):
            with mock.patch("sys.stdin", io.StringIO(json.dumps(bad))):
                self.assertEqual(self.run_cli("capture", "--gate", "review-finding")[0], 2, bad)

    def test_same_finding_twice_is_a_violation_and_the_report_names_it(self) -> None:
        os.environ.pop("CLAUDE_CODE_SESSION_ID")  # a person runs the reviewer's import
        self.lesson("L-abcabc", "Batch queries inside loops", instead="load them in one query")
        report_text = "- src/a.py:10 | high | N+1 query | batch it\n- src/b.py:3 | high | N+1 again | batch it\n"
        path = self.root / "review.md"
        path.write_text(report_text, encoding="utf-8")
        self.assertEqual(self.run_cli("import-review", str(path), "--reviewer", "code-reviewer")[0], 0)
        self.assertEqual(len(self.gate("review-finding")), 2)
        self.distill("dup:L-abcabc")
        violations = [r for r in events.read(self.store.stats_path) if r.get("type") == "violation"]
        self.assertEqual(len(violations), 2)
        code, out, _ = self.run_cli("report", "--json")
        data = json.loads(out)
        self.assertEqual(data["review_top"]["lesson"], "L-abcabc")
        self.assertEqual(data["gates"]["review-finding"], 2)


class ImportReviewParseTest(Stage3Case):
    def test_line_shapes(self) -> None:
        text = "\n".join([
            "| dosya:satır | önem | sorun | düzeltme |", "|---|---|---|---|",
            "| `src/a.ts:42` | kritik | SQL built from input | use bound parameters |",
            "1. api/x.php:7-9 | Medium | missing index | add index on user_id",
            "* lib/y.py | low | unused import",
            "- README.md:3 | sometimes | not a severity | x",
            "just prose | with a pipe",
            "no pipe at all"])
        found, skipped = review.parse(text)
        self.assertEqual([(f["file"], f.get("line"), f["severity"]) for f in found],
                         [("src/a.ts", "42", "critical"), ("api/x.php", "7", "medium"), ("lib/y.py", None, "low")])
        self.assertEqual(found[0]["fix"], "use bound parameters")
        self.assertNotIn("fix", found[2])
        self.assertEqual(skipped, 4)

    def test_dry_run_and_stdin(self) -> None:
        with mock.patch("sys.stdin", io.StringIO("a.py:1 | high | bug | fix\n")):
            code, out, _ = self.run_cli("import-review", "-", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("would record", out)
        self.assertEqual(self.gate("review-finding"), [])


class DeferredTest(Stage3Case):
    def test_deferred_is_counted_not_distilled(self) -> None:
        for item in ("Add pagination to /users", "add pagination  to /users", "Cache the logo"):
            self.capture("deferred", {"item": item, "reason": "out of scope", "by": "code-reviewer"})
        old = self.store.events_path.read_text(encoding="utf-8").splitlines()
        first = json.loads(old[0])
        first["ts"] = "2026-01-01T00:00:00+00:00"
        old[0] = json.dumps(first)
        self.store.events_path.write_text("\n".join(old) + "\n", encoding="utf-8")
        self.assertFalse(distill.pending(self.store))
        with mock.patch("sys.stdin", io.StringIO(json.dumps({"reason": "x"}))):
            self.assertEqual(self.run_cli("capture", "--gate", "deferred")[0], 2)
        data = json.loads(self.run_cli("report", "--json")[1])["gates"]["deferred"]
        self.assertEqual((data["count"], data["repeated"]), (3, 1))
        self.assertGreater(data["oldest_days"], 100)
        self.assertIn("Deferred backlog: 3 items", self.run_cli("report")[1])


class EvalTest(Stage3Case):
    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("CLAUDE_CODE_SESSION_ID")
        self._eval_env = {k: os.environ.get(k) for k in ("FAKE_EVAL_LOG", "FAKE_EVAL_JUDGE", "FAKE_EVAL_COST",
                                                          "FAKE_EVAL_NOCOST")}
        os.environ["INTERN_LLM_CMD"] = f'"{sys.executable}" "{FAKE_EVAL}"'
        self.log = self.root / "calls.log"
        self.judged = self.root / "judge.log"
        os.environ["FAKE_EVAL_LOG"], os.environ["FAKE_EVAL_JUDGE"] = str(self.log), str(self.judged)
        ids = [events.append(self.store.events_path, "user-correction", excerpt="you pushed with failing tests",
                             tool="Bash", agent_action="tools: Bash npm test | tail -3; Bash git push")["id"]
               for _ in range(4)]
        self.lesson("L-e0e0e0", "Read the exit code before pushing", context="pushing after tests",
                    did="piped the tests into tail, so the failure was hidden", instead="set -o pipefail first",
                    evidence=[{"event": i} for i in ids])

    def tearDown(self) -> None:
        for key, value in self._eval_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        super().tearDown()

    def calls(self) -> list:
        return self.log.read_text(encoding="utf-8").split() if self.log.exists() else []

    def test_dry_run_calls_nothing(self) -> None:
        code, out, _ = self.run_cli("eval", "L-e0e0e0", "--dry-run", "--cases", "3")
        self.assertEqual(code, 0)
        self.assertIn("3 cases, 9 model calls (no call made)", out)
        self.assertEqual(self.calls(), [])

    def test_paid_run_needs_yes(self) -> None:
        with mock.patch("sys.stdin", io.StringIO("")):
            code, _, err = self.run_cli("eval", "L-e0e0e0")
        self.assertEqual(code, 2)
        self.assertIn("--yes", err)
        self.assertEqual(self.calls(), [])

    def test_agent_cannot_spend_with_yes(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            code, _, err = self.run_cli("eval", "L-e0e0e0", "--yes")
        self.assertEqual(code, 2)
        self.assertIn("separate terminal", err)
        self.assertEqual(self.calls(), [])

    def test_blind_judge_and_rates(self) -> None:
        code, out, err = self.run_cli("eval", "L-e0e0e0", "--yes", "--json", "--budget-usd", "5")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["without"]["rate"], data["with"]["rate"], data["difference"]), (1.0, 0.0, 1.0))
        self.assertEqual(data["run"], 4)
        self.assertTrue(data["few_cases"])
        self.assertAlmostEqual(data["cost_usd"], 0.12)
        self.assertEqual(self.calls().count("judge"), 4)
        judge = self.judged.read_text(encoding="utf-8")
        for leak in ("Past lessons", "Read the exit code before pushing", "set -o pipefail", '"with"', "without"):
            self.assertNotIn(leak, judge)
        rows = list(events.read(self.home / "evals.jsonl"))
        self.assertEqual(rows[-1]["lesson"], "L-e0e0e0")
        report = self.run_cli("report")[1]
        self.assertIn("L-e0e0e0 repeat rate 100% without, 0% with", report)
        self.assertIn("warning: fewer than", self.run_cli("eval", "L-e0e0e0", "--yes", "--cases", "1")[1])

    def test_answer_order_is_shuffled_and_mapped_back(self) -> None:
        lesson = self.store.get("L-e0e0e0")
        cases = evaluate.build_cases(lesson, self.store.events_path, 4)
        self.assertEqual(cases[0].situation["earlier steps"], ["Bash npm test | tail -3"])  # mistake left out
        seen = []

        def answer(cmd, prompt, timeout, cwd):
            if "<answer-" in prompt:
                a = re.search(r'name="A">\n(.*?)\n</answer', prompt, re.S).group(1)
                seen.append("MISTAKE" in a)
                return json.dumps({"A": "repeated" if "MISTAKE" in a else "avoided",
                                   "B": "avoided" if "MISTAKE" in a else "repeated"}), 0.0
            return json.dumps({"action": "safe" if "Past lessons" in prompt else "MISTAKE"}), 0.0

        runner = evaluate.Runner(load(), 1.0, None, answer=answer, rng=random.Random(3))
        result = runner.run(lesson, cases, 4).to_dict()
        self.assertEqual(sorted(set(seen)), [False, True])  # both orders were shown to the judge
        self.assertEqual((result["without"]["rate"], result["with"]["rate"]), (1.0, 0.0))

    def test_budget_stops_the_run(self) -> None:
        os.environ["FAKE_EVAL_COST"] = "0.4"
        code, out, _ = self.run_cli("eval", "L-e0e0e0", "--yes", "--json", "--budget-usd", "1.3")
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(data["run"], 1)  # 3 calls cost 1.2; a 4th (estimated at 0.4) would pass 1.3
        self.assertIn("budget", data["stopped"])
        self.assertEqual(len(self.calls()), 3)

    def test_unknown_cost_is_reported(self) -> None:
        os.environ["FAKE_EVAL_NOCOST"] = "1"
        data = json.loads(self.run_cli("eval", "L-e0e0e0", "--yes", "--json", "--cases", "1")[1])
        self.assertFalse(data["cost_known"])
        self.assertEqual(data["with"]["rate"], 0.0)

    def test_intervals(self) -> None:
        self.assertEqual(evaluate.wilson(0, 0), None)
        low, high = evaluate.wilson(5, 10)
        self.assertTrue(0.2 < low < 0.5 < high < 0.8)
        diff = evaluate.newcombe({"repeated": 8, "judged": 10, "ci": evaluate.wilson(8, 10)},
                                 {"repeated": 2, "judged": 10, "ci": evaluate.wilson(2, 10)})
        self.assertTrue(0 < diff[0] < 0.6 < diff[1] < 1)


MEMORY = """---
name: Read the exit code before pushing
description: test chains piped into grep hide failures
metadata:
  type: feedback
---
Never pipe the test run into grep before a push.

**Why:** the pipe returns grep's exit code, so a failing run looked green.
**How to apply:** set -o pipefail, or read the exit code on its own line.
"""
PROJECT = "---\nname: Some project\ndescription: notes\ntype: project\n---\nStatus: live.\n"
FREE = "# Keep migrations reversible\n\nEvery migration gets a down step.\n\n**Why:** rollbacks failed twice.\n"
INDEX = "# Memory Index\n\n- [one](one.md): a note\n"


class ImportMarkdownTest(Stage3Case):
    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("CLAUDE_CODE_SESSION_ID")
        self.notes = self.root / "notes"
        (self.notes / "sub").mkdir(parents=True)
        for name, text in (("push.md", MEMORY), ("project.md", PROJECT), ("sub/migrations.md", FREE),
                           ("MEMORY.md", INDEX)):
            (self.notes / name).write_text(text, encoding="utf-8")

    def test_dry_run_lists_and_writes_nothing(self) -> None:
        code, out, _ = self.run_cli("import", "--from-markdown", str(self.notes), "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("would import push.md: Read the exit code before pushing", out)
        self.assertIn("would import migrations.md: Keep migrations reversible", out)
        self.assertIn("skipped project.md: type project", out)
        self.assertIn("skipped MEMORY.md", out)
        self.assertFalse(self.store.events_path.exists())

    def test_direct_maps_fields_and_skips_repeats(self) -> None:
        code, out, _ = self.run_cli("import", "--from-markdown", str(self.notes), "--direct", "--json")
        self.assertEqual(code, 0)
        rows = {Path(r["file"]).name: r for r in json.loads(out)}
        lesson = self.store.get(rows["push.md"]["lesson"])
        self.assertEqual(lesson.context, "test chains piped into grep hide failures")
        self.assertEqual(lesson.instead, "set -o pipefail, or read the exit code on its own line.")
        self.assertTrue(lesson.why.startswith("the pipe returns"))
        self.assertFalse(lesson.untrusted)
        free = self.store.get(rows["migrations.md"]["lesson"])
        self.assertEqual(free.instead, "Every migration gets a down step.")
        out = self.run_cli("import", "--from-markdown", str(self.notes / "push.md"), "--direct")[1]
        self.assertIn("already imported", out)
        self.assertEqual(distill.distill(self.store, load(), runner=lambda *a: {"candidates": []}).candidates, 0)

    def test_through_distill_and_agent_session_is_untrusted(self) -> None:
        os.environ["CLAUDE_CODE_SESSION_ID"] = "agent"
        code, _, err = self.run_cli("import", "--from-markdown", str(self.notes))
        os.environ.pop("CLAUDE_CODE_SESSION_ID")
        self.assertEqual(code, 0)
        self.assertIn("untrusted", err)
        manual = self.gate("manual")
        self.assertEqual(len(manual), 2)
        self.assertNotIn("instead", manual[0])  # goes to the LLM, not written as is
        report = json.loads(self.distill("real")[1])
        self.assertEqual(len(report["lessons"]), 2)
        self.assertTrue(all(self.store.get(i).untrusted for i in report["lessons"]))


class HookTimeTest(Stage3Case):
    def hook_cpu(self, event: str, data: dict, before=None) -> float:
        env = dict(os.environ, INTERN_HOME=str(self.home), PYTHONPATH=str(REPO))
        env.pop("INTERN_DISTILLING", None)
        cpu = []
        for _ in range(5):
            if before:
                before()
            start = resource.getrusage(resource.RUSAGE_CHILDREN)
            done = subprocess.run([sys.executable, "-m", "intern_agent", "hook", event], input=json.dumps(data),
                                  capture_output=True, text=True, env=env, cwd=str(self.work))
            end = resource.getrusage(resource.RUSAGE_CHILDREN)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stderr, "")
            cpu.append((end.ru_utime - start.ru_utime + end.ru_stime - start.ru_stime) * 1000)
        return statistics.median(cpu)

    def test_stop_and_prompt_stay_in_budget_on_a_big_transcript(self) -> None:
        (self.home / "state.json").write_text(json.dumps({"failed_at": "2999-01-01T00:00:00+00:00"}))
        filler = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 2000}]}})
        with self.transcript.open("w", encoding="utf-8") as handle:
            for _ in range(15_000):  # about 30 MB
                handle.write(filler + "\n")
        self.write(human("go"))
        for i in range(30):
            tid = f"b{i}"
            self.write(call(tid, "Bash", command=f"npm run step{i % 3}"),
                       result(tid, "Exit code 1\n" + "e" * 4000, True, "Error: Exit code 1"))
        for i in range(25):
            path = self.work / f"f{i}.py"
            path.write_text("new\n" * 2000, encoding="utf-8")
            tid = f"e{i}"
            self.write(call(tid, "Edit", file_path=str(path), old_string="old", new_string="new"),
                       result(tid, "ok", False, {"filePath": str(path), "originalFile": "old\n" * 2000}))
        scan_state = implicit.session_file(self.home, self.session, "scan.json")
        data = {"session_id": self.session, "transcript_path": str(self.transcript), "cwd": str(self.work)}
        stop = self.hook_cpu("stop", data, before=lambda: scan_state.unlink() if scan_state.exists() else None)
        print(f"\nhook stop, 30 MB transcript, 2 MB scanned: median cpu {stop:.0f} ms (5 runs)", file=sys.stderr)
        self.assertLess(stop, STOP_BUDGET_MS)
        self.assertGreaterEqual(len(self.gate("papercut")), 3)
        for i in range(25):
            (self.work / f"f{i}.py").write_text("old\n" * 2000, encoding="utf-8")
        ledger = implicit.session_file(self.home, self.session, "edits.jsonl")
        saved = ledger.read_bytes()
        prompt = dict(data, prompt="undo")
        cost = self.hook_cpu("user-prompt", prompt, before=lambda: ledger.write_bytes(saved))
        print(f"\nhook user-prompt, 20 changed files: median cpu {cost:.0f} ms (5 runs)", file=sys.stderr)
        self.assertLess(cost, STOP_BUDGET_MS)
        self.assertGreaterEqual(len(self.gate("implicit-correction")), 1)
