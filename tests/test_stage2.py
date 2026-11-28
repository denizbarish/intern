"""Stage 2: exposure and violation counters, promotion, approval, guard, retirement, report, export."""
from __future__ import annotations

import io
import json
import os
import resource
import statistics
import subprocess
import sys
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from intern_agent import counters, events, guard, integrity, rules
from intern_agent.lesson import Lesson, Scope
from intern_agent.rules import Rule, RuleBook, validate_draft
from intern_agent.store import all_lessons
from helpers import person_types
from test_distill_recall import StageOneCase

REPO = Path(__file__).resolve().parents[1]
GUARD_BUDGET_MS = float(os.environ.get("INTERN_GUARD_BUDGET_MS", "80"))
HOOK_CHECK = {"kind": "hook-check", "tool": "Bash", "pattern": r"git\s+push", "unless": "--dry-run",
              "decision": "ask", "message": "Read the exit code before pushing"}


class Stage2Case(StageOneCase):
    def setUp(self) -> None:
        super().setUp()
        self.book = RuleBook(self.home)
        self.lesson("L-aaaaaa", "Never force push", scope=Scope(tools=["Bash:git push"], intents=["git"]),
                    instead="push without --force")

    def cli(self, *argv: str, stdin: str = "") -> tuple:
        with mock.patch("sys.stdin", io.StringIO(stdin)):  # never a terminal
            return self.run_cli(*argv)

    def pre_tool(self, command: str = "", session: str = "s1", tool: str = "Bash", **tool_input) -> tuple:
        data = {"hook_event_name": "PreToolUse", "session_id": session, "cwd": str(self.work), "tool_name": tool,
                "tool_input": dict({"command": command} if command else {}, **tool_input)}
        return self.cli("hook", "pre-tool", stdin=json.dumps(data))

    def rows(self, kind: str) -> list:
        return [row for row in events.read(self.store.stats_path) if row.get("type") == kind]

    def repeat(self, lesson_id: str = "L-aaaaaa", session: str = "", times: int = 1) -> dict:
        for _ in range(times):
            self.hook_correction("no, that's wrong, again?")
            if session:  # the hook saw this session; tests pin it to match an exposure
                lines = self.store.events_path.read_text(encoding="utf-8").splitlines()
                lines[-1] = json.dumps(dict(json.loads(lines[-1]), session=session))
                self.store.events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return json.loads(self.distill(f"dup:{lesson_id}")[1])

    def active_rule(self, **fields) -> Rule:
        draft = validate_draft(dict(HOOK_CHECK, **fields))
        rule = Rule(id=self.book.unused_id(), lesson="L-aaaaaa", status="active", **{
            k: draft.get(k, "") for k in ("kind", "tool", "pattern", "unless", "decision", "message", "text")})
        self.book.save(rule)
        integrity.record(self.home)  # as approve-rule does
        return self.book.get(rule.id)


class CountersTest(Stage2Case):
    def test_recall_records_exposure_without_touching_the_lesson(self) -> None:
        before = (self.home / "lessons" / "L-aaaaaa.md").read_text(encoding="utf-8")
        code, out, err = self.pre_tool("git push origin main", session="s-exp")
        self.assertEqual(code, 0, err)
        self.assertIn("L-aaaaaa", out)
        [row] = self.rows("exposure")
        self.assertEqual((row["lesson"], row["session"], row["hook"]), ("L-aaaaaa", "s-exp", "pre-tool"))
        self.assertEqual((self.home / "lessons" / "L-aaaaaa.md").read_text(encoding="utf-8"), before)

    def test_duplicate_is_a_violation_with_exposed_flag(self) -> None:
        self.pre_tool("git push", session="seen")
        self.repeat(session="seen")
        self.repeat(session="other")
        flags = [row["exposed"] for row in self.rows("violation")]
        self.assertEqual(flags, [True, False])
        lesson = self.store.get("L-aaaaaa")
        self.assertEqual((lesson.exposures, lesson.violations), (1, 2))  # snapshot synced by distill
        self.assertEqual(lesson.refreshed, date.today().isoformat())

    def test_threshold_two_proposes_an_instruction_without_a_draft(self) -> None:
        report = self.repeat()
        self.assertEqual(report["proposed"], [])
        self.assertEqual(self.store.get("L-aaaaaa").kind, "soft")
        report = self.repeat()
        [rule_id] = report["proposed"]
        rule = self.book.get(rule_id)
        self.assertEqual((rule.kind, rule.status, rule.source), ("instruction", "proposed", "fallback"))
        self.assertIn("Never force push", rule.text)
        self.assertEqual(self.store.get("L-aaaaaa").kind, "rule-proposed")
        self.assertEqual(self.repeat()["proposed"], [])  # one proposal per lesson

    def test_critical_category_promotes_after_one_with_the_llm_draft(self) -> None:
        self.lesson("L-dddddd", "Never deploy on Friday", scope=Scope(intents=["deploy"]), instead="wait")
        os.environ["FAKE_LLM_RULE"] = json.dumps(HOOK_CHECK)
        [rule_id] = self.repeat("L-dddddd")["proposed"]
        rule = self.book.get(rule_id)
        self.assertEqual((rule.kind, rule.tool, rule.decision, rule.source), ("hook-check", "Bash", "ask", "llm"))
        self.assertEqual(rule.unless, "--dry-run")

    def test_category_from_llm_sets_the_critical_bar(self) -> None:
        os.environ["FAKE_LLM_CATEGORY"] = "security"
        self.assertEqual(len(self.repeat()["proposed"]), 1)
        self.assertEqual(self.store.get("L-aaaaaa").category, "security")

    def test_bad_llm_draft_falls_back_to_instruction(self) -> None:
        os.environ["FAKE_LLM_RULE"] = json.dumps(dict(HOOK_CHECK, pattern="(a+)+$"))
        self.repeat(times=2)
        [rule] = self.book.all()
        self.assertEqual((rule.kind, rule.source), ("instruction", "fallback"))
        [bad] = self.rows("rule-draft-invalid")
        self.assertIn("backtracking", bad["reason"])

    def test_untrusted_repeats_never_promote(self) -> None:
        for _ in range(3):
            self.capture("user-correction", {"prompt": "no, that's wrong"})  # CLI: never verified
            self.distill("dup:L-aaaaaa")
        self.assertEqual(self.book.all(), [])
        self.assertTrue(all(row.get("untrusted") for row in self.rows("violation")))
        self.assertEqual(self.store.get("L-aaaaaa").violations, 3)  # still counted in the report


class DraftValidationTest(unittest.TestCase):
    def test_rejects_bad_drafts(self) -> None:
        cases = [(dict(HOOK_CHECK, pattern="(unclosed"), "does not compile"),
                 (dict(HOOK_CHECK, pattern="a" * 301), "longer than 300"),
                 (dict(HOOK_CHECK, pattern="(a+)+$"), "backtracking"),
                 (dict(HOOK_CHECK, unless="(x+x+)+y"), "backtracking"),
                 (dict(HOOK_CHECK, decision="allow"), "ask or deny"),
                 (dict(HOOK_CHECK, tool="Bash; rm -rf /"), "tool must be"),
                 (dict(HOOK_CHECK, message=""), "needs a message"),
                 ({"kind": "exec", "text": "x"}, "rule kind"),
                 ({"kind": "instruction"}, "needs text"),
                 ("not a dict", "must be an object")]
        for draft, message in cases:
            with self.assertRaises(ValueError, msg=str(draft)) as caught:
                validate_draft(draft)
            self.assertIn(message, str(caught.exception))

    def test_accepts_and_cleans_a_good_draft(self) -> None:
        draft = validate_draft(dict(HOOK_CHECK, message="Read the code\nfirst, token ghp_" + "a" * 36))
        self.assertEqual(draft["pattern"], r"git\s+push")
        self.assertNotIn("\n", draft["message"])
        self.assertNotIn("ghp_", draft["message"])


class ApprovalTest(Stage2Case):
    def propose(self) -> str:
        code, out, err = self.cli("promote", "L-aaaaaa", "--pattern", r"git\s+push", "--unless=--dry-run")
        self.assertEqual(code, 0, err)
        return out.split()[1]

    def test_approve_needs_a_person_at_the_terminal(self) -> None:
        rule_id = self.propose()
        self.assertEqual(self.store.get("L-aaaaaa").kind, "rule-proposed")
        self.assertIn(rule_id, self.cli("rules")[1])
        code, _, err = self.cli("approve-rule", rule_id)  # no terminal at all
        self.assertEqual(code, 2)
        self.assertIn("no terminal", err)
        self.assertEqual(self.cli("approve-rule", rule_id, "--yes")[0], 2)  # the flag is gone
        with person_types("y"):
            self.assertEqual(self.cli("approve-rule", rule_id)[0], 2)  # the id, not "y"
        for name in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_SANDBOX", "GEMINI_CLI"):
            with mock.patch.dict(os.environ, {name: ""}), person_types(rule_id):  # empty still counts
                for command in ("approve-rule", "reject", "disable-rule"):
                    code, _, err = self.cli(command, rule_id)
                    self.assertEqual(code, 2, (name, command))
                    self.assertIn("run this yourself in a separate terminal", err)
        self.assertEqual(self.book.get(rule_id).status, "proposed")
        with person_types(rule_id):
            self.assertEqual(self.cli("approve-rule", rule_id)[0], 0)
        rule = self.book.get(rule_id)
        self.assertEqual(rule.status, "active")
        self.assertTrue(rule.approved)
        self.assertEqual(self.store.get("L-aaaaaa").kind, "rule")
        text = (self.home / "rules" / f"{rule_id}.md").read_text(encoding="utf-8")
        for key in ("id:", "lesson:", "kind:", "tool:", "pattern:", "decision:", "message:", "approved:"):
            self.assertIn(key, text)
        self.assertNotIn("hits:", text)  # counted from stats.jsonl, never stored
        self.assertEqual(integrity.load(self.home)["rules"], {rule_id: rule.sha})

    def test_rejected_rule_is_never_proposed_again(self) -> None:
        rule_id = self.propose()
        with person_types(rule_id):
            self.assertEqual(self.cli("reject", rule_id)[0], 0)
        self.assertEqual(self.store.get("L-aaaaaa").kind, "soft")
        self.repeat(times=3)
        self.assertEqual([r.status for r in self.book.all()], ["rejected"])
        self.assertIn(rule_id, self.cli("rules", "--all")[1])
        self.assertNotIn(rule_id, self.cli("rules")[1])

    def test_disable_turns_the_guard_off(self) -> None:
        rule_id = self.propose()
        with person_types(rule_id):
            self.cli("approve-rule", rule_id)
        self.assertIn('"ask"', self.pre_tool("git push")[1])
        with person_types(rule_id):
            self.assertEqual(self.cli("disable-rule", rule_id)[0], 0)
        self.assertNotIn("permissionDecision", self.pre_tool("git push", session="s9")[1])
        self.assertEqual(self.store.get("L-aaaaaa").kind, "soft")

    def test_rm_turns_the_lessons_rule_off(self) -> None:
        rule_id = self.propose()
        with person_types(rule_id):
            self.cli("approve-rule", rule_id)
        with person_types("L-aaaaaa"):
            code, out, _ = self.cli("rm", "L-aaaaaa", "--yes")
        self.assertEqual(code, 0)
        self.assertIn(rule_id, out)
        self.assertEqual(self.book.get(rule_id).status, "disabled")
        self.assertEqual(self.pre_tool("git push")[1], "")  # integrity recorded: no tamper ask either

    def test_rm_with_a_rule_needs_a_person_even_with_yes(self) -> None:
        rule_id = self.propose()
        with person_types(rule_id):
            self.cli("approve-rule", rule_id)
        os.environ["CLAUDE_CODE_SESSION_ID"] = "agent"
        try:
            with person_types("L-aaaaaa"):  # the agent cannot answer for a person
                code, _, err = self.cli("rm", "L-aaaaaa", "--yes")
        finally:
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        self.assertEqual(code, 2)
        self.assertIn("nothing was removed", err)
        self.assertTrue(self.store.has("L-aaaaaa"))
        self.assertEqual(self.book.get(rule_id).status, "active")
        with person_types("wrong"):
            self.assertEqual(self.cli("rm", "L-aaaaaa", "--yes")[0], 2)
        self.assertEqual(self.book.get(rule_id).status, "active")
        self.assertEqual(self.cli("rm", "L-bbbbbb", "--yes")[0], 1)  # no such lesson

    def test_promote_refuses_untrusted_and_bad_patterns(self) -> None:
        self.lesson("L-eeeeee", "From a web page", untrusted=True, instead="x")
        self.assertEqual(self.cli("promote", "L-eeeeee", "--pattern", "x")[0], 2)
        code, _, err = self.cli("promote", "L-aaaaaa", "--pattern", "(a+)+$")
        self.assertEqual(code, 2)
        self.assertIn("backtracking", err)
        code, _, err = self.cli("promote", "L-aaaaaa", "--tool", "*", "--pattern", "push")
        self.assertEqual(code, 0)
        self.assertIn("warning: tool * matches every tool", err)


class GuardTest(Stage2Case):
    def decision(self, out: str) -> dict:
        return json.loads(out)["hookSpecificOutput"] if out else {}

    def test_ask_deny_and_unless(self) -> None:
        ask = self.active_rule()
        deny = self.active_rule(tool="Write", pattern=r"(^|/)\.env$", unless="", decision="deny",
                                message="Never write .env files")
        out = self.decision(self.pre_tool("cat log | tail -3 && git push", session="g1")[1])
        self.assertEqual(out, {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                               "permissionDecisionReason": f"intern rule {ask.id}: Read the exit code before "
                                                           f"pushing (lesson L-aaaaaa)"})
        out = self.decision(self.pre_tool("git push --dry-run", session="g2")[1])
        self.assertNotIn("permissionDecision", out)  # unless matched: plain recall instead
        self.assertIn("L-aaaaaa", out.get("additionalContext", ""))
        out = self.decision(self.pre_tool(tool="Write", file_path=str(self.work / ".env"), content="A=1")[1])
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn(deny.id, out["permissionDecisionReason"])
        self.assertEqual(self.pre_tool(tool="Read", file_path=".env")[1], "")
        blocked = self.rows("blocked")
        self.assertEqual([(r["rule"], r["decision"]) for r in blocked], [(ask.id, "ask"), (deny.id, "deny")])
        self.assertEqual(blocked[0]["session"], "g1")

    def test_unless_counts_only_in_the_same_command_and_not_in_comments(self) -> None:
        self.active_rule()
        for command in ("git push; echo --dry-run", "git push # --dry-run", "echo --dry-run && git push"):
            self.assertEqual(self.decision(self.pre_tool(command)[1]).get("permissionDecision"), "ask", command)
        self.assertEqual(self.pre_tool("echo '# not a comment' ; ls")[1], "")

    def test_shell_mcp_tools_count_as_bash(self) -> None:
        self.active_rule()
        out = self.decision(self.pre_tool("git push", tool="mcp__box__run_command")[1])
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertEqual(self.pre_tool(tool="mcp__docs__search", query="git push")[1], "")

    def test_star_rule_sees_only_command_and_path(self) -> None:
        self.active_rule(tool="*", pattern=r"^git\s+push", unless="")
        out = self.pre_tool(tool="Write", file_path=str(self.work / "README.md"), content="Docs:\ngit push origin\n")
        self.assertNotIn("permissionDecision", out[1])
        self.assertEqual(self.decision(self.pre_tool("git push")[1])["permissionDecision"], "ask")

    def test_oversized_input_is_asked_about(self) -> None:
        self.active_rule(decision="deny", unless="")
        out = self.decision(self.pre_tool(": '" + "#" * 50_001 + "'; git push --force")[1])
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("too long to check", out["permissionDecisionReason"])

    def test_deny_wins_over_ask(self) -> None:
        self.active_rule()
        deny = self.active_rule(pattern=r"push\s+--force", unless="", decision="deny", message="No force push")
        out = self.decision(self.pre_tool("git push --force")[1])
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn(deny.id, out["permissionDecisionReason"])

    def test_rules_cache_follows_rule_files(self) -> None:
        rule = self.active_rule()
        self.assertEqual([r["id"] for r in guard.read_cache(self.home)["rules"]], [rule.id])
        path = self.home / "rules" / f"{rule.id}.md"
        path.write_text(path.read_text(encoding="utf-8").replace('"ask"', '"deny"'), encoding="utf-8")
        earlier = time.time() - 10
        os.utime(self.home / guard.CACHE, (earlier, earlier))
        self.assertIsNone(guard.read_cache(self.home))  # stale
        out = self.decision(self.pre_tool("git push")[1])  # the file changed outside intern: ask, not deny
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("changed outside intern", out["permissionDecisionReason"])
        self.assertEqual(guard.read_cache(self.home)["rules"][0]["decision"], "deny")  # rebuilt by the hook

    def _edit_cache(self, change) -> None:
        path = self.home / guard.CACHE
        stamp = path.stat().st_mtime
        data = json.loads(path.read_text(encoding="utf-8"))
        change(data)
        path.write_text(json.dumps(data), encoding="utf-8")
        os.utime(path, (stamp + 1, stamp + 1))  # still newer than the rule files: not stale

    def test_cache_entry_edited_or_removed_is_rebuilt_from_rule_files(self) -> None:
        rule = self.active_rule()
        for change in (lambda d: d["rules"][0].update(pattern="never-matches"),
                       lambda d: d["rules"][0].update(decision="allow"),
                       lambda d: d["rules"].clear()):
            self._edit_cache(change)
            out = self.decision(self.pre_tool("git push")[1])
            self.assertEqual(out["permissionDecision"], "ask")
            self.assertIn(rule.id, out["permissionDecisionReason"])  # the real rule, from its file
            self.assertEqual(guard.read_cache(self.home)["rules"][0]["pattern"], rule.pattern)

    def test_cache_and_rule_file_both_edited_asks(self) -> None:
        rule = self.active_rule()
        path = self.home / "rules" / f"{rule.id}.md"
        path.write_text(path.read_text(encoding="utf-8").replace("git", "gat"), encoding="utf-8")
        self.book.refresh_cache()  # cache and file agree, integrity.json does not
        out = self.decision(self.pre_tool("ls")[1])
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("changed outside intern", out["permissionDecisionReason"])

    def test_forged_entries_in_integrity_ask(self) -> None:
        self.active_rule()
        data = integrity.load(self.home)
        data["entries"] = {k: "0" * 64 for k in data["entries"]}
        (self.home / integrity.NAME).write_text(json.dumps(data), encoding="utf-8")
        out = self.decision(self.pre_tool("ls")[1])
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("changed outside intern", out["permissionDecisionReason"])

    def test_cache_stamp_is_the_newest_source(self) -> None:
        rule = self.active_rule()
        from intern_agent.fsutil import max_mtime

        stamp = (self.home / guard.CACHE).stat().st_mtime
        self.assertEqual(stamp, max_mtime(self.home / "rules", ".md"))  # not the cache's own write time
        self.assertGreaterEqual(stamp, (self.home / "rules" / f"{rule.id}.md").stat().st_mtime)

    def test_guard_test_command(self) -> None:
        rule = self.active_rule()
        code, out, _ = self.cli("guard", "--test", rule.id, "cat x | grep ok && git push")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(f"ask: intern rule {rule.id}"))
        self.assertEqual(self.cli("guard", "--test", rule.id, "git push --dry-run")[1:2], ("unless matched\n",))
        self.assertEqual(self.cli("guard", "--test", rule.id, "ls")[0], 1)

    def hook_cpu(self, command: str, expect: str) -> float:
        env = dict(os.environ, INTERN_HOME=str(self.home), PYTHONPATH=str(REPO))
        env.pop("INTERN_DISTILLING", None)
        data = json.dumps({"session_id": "t", "cwd": str(self.work), "tool_name": "Bash",
                           "tool_input": {"command": command}})
        cpu = []
        for _ in range(5):
            before = resource.getrusage(resource.RUSAGE_CHILDREN)
            done = subprocess.run([sys.executable, "-m", "intern_agent", "hook", "pre-tool"], input=data,
                                  capture_output=True, text=True, env=env, cwd=str(self.work))
            after = resource.getrusage(resource.RUSAGE_CHILDREN)
            cpu.append((after.ru_utime - before.ru_utime + after.ru_stime - before.ru_stime) * 1000)
            self.assertIn(expect, done.stdout, done.stderr)
        return statistics.median(cpu)

    def test_rule_hook_cpu_time(self) -> None:
        self.active_rule()
        for label, command, expect in (("matching rule", "cat log | tail && git push", '"ask"'),
                                       ("built-in protection", f"echo x > {self.home}/rules.cache", '"deny"')):
            median = self.hook_cpu(command, expect)
            print(f"\nhook pre-tool, {label}: median cpu {median:.0f} ms (5 runs)", file=sys.stderr)
            self.assertLess(median, GUARD_BUDGET_MS)


class RetireTest(Stage2Case):
    def old_lesson(self, lesson_id: str, kind: str = "soft", exposed: bool = True) -> None:
        old = (date.today() - timedelta(days=100)).isoformat()
        self.lesson(lesson_id, f"Old lesson {lesson_id}", kind=kind, created=old, instead="x")
        if exposed:
            counters.record_exposures(self.store.stats_path, [lesson_id], "s", "user-prompt")

    def test_retire_and_restore(self) -> None:
        self.old_lesson("L-111aaa")
        self.old_lesson("L-222bbb", exposed=False)
        self.old_lesson("L-333ccc", kind="rule")
        code, out, _ = self.cli("retire", "--dry-run")
        self.assertIn("would retire L-111aaa", out)
        self.assertNotIn("L-222bbb", out)
        self.assertNotIn("L-333ccc", out)
        self.assertTrue(self.store.has("L-111aaa"))
        self.assertIn("retired L-111aaa", self.cli("retire")[1])
        self.assertFalse(self.store.has("L-111aaa"))
        self.assertTrue((self.home / "archive" / "L-111aaa.md").exists())
        self.assertNotIn("L-111aaa", self.cli("list")[1])
        self.assertEqual(self.cli("restore", "L-111aaa")[0], 0)
        self.assertEqual(self.store.get("L-111aaa").refreshed, date.today().isoformat())
        self.assertIn("nothing to retire", self.cli("retire")[1])

    def test_distill_retires_at_the_end(self) -> None:
        self.old_lesson("L-444ddd")
        self.assertEqual(json.loads(self.distill("real")[1])["retired"], ["L-444ddd"])


class ReportTest(Stage2Case):
    def test_numbers(self) -> None:
        stats = self.store.stats_path
        counters.record_exposures(stats, ["L-aaaaaa"] * 4, "s1", "pre-tool")
        counters.record(stats, "violation", lesson="L-aaaaaa", event="E-1", session="s1", exposed=True)
        counters.record(stats, "violation", lesson="L-aaaaaa", event="E-2", session="s2", exposed=False)
        counters.record(stats, "blocked", lesson="L-aaaaaa", rule="R-abcdef", decision="ask")
        for outcome, gate in (("lesson", "papercut"), ("duplicate", "user-correction"),
                              ("duplicate", "user-correction"), ("rejected", "user-correction")):
            counters.record(stats, "distill", event="E-x", gate=gate, outcome=outcome)
        self.cli("promote", "L-aaaaaa", "--text", "Never force push")
        code, out, _ = self.cli("report", "--json")
        data = json.loads(out)
        [row] = [r for r in data["lessons"] if r["id"] == "L-aaaaaa"]
        self.assertEqual((row["exposures"], row["violations"], row["exposed_violations"], row["blocked"]),
                         (4, 2, 1, 1))
        self.assertEqual(row["compliance"], 0.75)
        t = data["totals"]
        self.assertEqual((t["real_events"], t["repeats"], t["repeat_rate"]), (3, 2, 0.667))
        self.assertEqual(t["false_positive_rate"], 0.333)
        self.assertEqual(t["by_kind"]["rule-proposed"], 1)
        self.assertEqual(data["most_broken"][0]["id"], "L-aaaaaa")
        self.assertEqual(len(data["proposals"]), 1)
        text = self.cli("report")[1]
        self.assertLessEqual(len(text.splitlines()), 40)
        self.assertIn("75%", text)
        self.assertIn("intern approve-rule", text)
        self.assertIn("| Lesson | Kind |", self.cli("report", "--markdown")[1])
        self.assertEqual(json.loads(self.cli("report", "--since", "1d", "--json")[1])["totals"]["exposures"], 4)

    def test_table_stays_short(self) -> None:
        for number in range(60):
            self.lesson(f"L-{number:06x}", f"Lesson {number}", instead="x")
        self.assertLessEqual(len(self.cli("report")[1].splitlines()), 40)


class ExportTest(Stage2Case):
    def test_block_is_idempotent_and_local(self) -> None:
        rule = self.active_rule()
        target = self.work / "AGENTS.md"
        target.write_text("# Project\n\nKeep this.\n", encoding="utf-8")
        os.chmod(target, 0o644)
        out = self.cli("export", "--agents-md")[1]
        self.assertTrue(out.startswith("<!-- intern:begin -->"))
        self.assertIn(rule.id, out)
        self.assertIn("Never force push", out)
        self.assertEqual(self.cli("export", "--agents-md", "--write", str(target))[1], f"updated: {target}\n")
        first = target.read_text(encoding="utf-8")
        self.assertEqual(self.cli("export", "--agents-md", "--write", str(target))[1], f"unchanged: {target}\n")
        self.lesson("L-ffffff", "Use pnpm --> not npm", instead="pnpm install")
        self.cli("export", "--agents-md", "--write", str(target))
        second = target.read_text(encoding="utf-8")
        self.assertTrue(second.startswith("# Project\n\nKeep this.\n"))
        self.assertEqual(second.count("<!-- intern:begin -->"), 1)
        self.assertEqual(second.count("-->"), 2)  # lesson text cannot close the block early
        self.assertNotEqual(first, second)
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)


if __name__ == "__main__":
    unittest.main()
