from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from intern_agent import config, toml_lite
from intern_agent.detect import detect
from intern_agent.transcript import is_outside, last_agent_turn


class DetectTest(unittest.TestCase):
    def assertCandidate(self, text: str, expected: bool = True) -> None:
        self.assertEqual(detect(text).candidate, expected, f"{text!r}: {detect(text)}")

    def test_turkish_corrections(self) -> None:
        for text in ("yine olmadı", "Hâlâ olmuyor", "hala olmadı", "böyle olmamalı", "bunu söylemiştim",
                     "neden böyle yaptın?", "YANLIŞ", "geri al şunu", "olmamış", "kaç kere söyleyeceğim",
                     "dikkat et, yine aynı hata"):
            self.assertCandidate(text)

    def test_english_corrections(self) -> None:
        for text in ("No, use pnpm here", "that's wrong", "not like that", "again?", "I told you to keep it",
                     "don't do that", "why did you delete the file", "still broken after your fix",
                     "please revert, that is wrong"):
            self.assertCandidate(text)

    def test_not_corrections(self) -> None:
        for text in ("add a login page", "evet", "tamam", "thanks", "ok go ahead", "evet tamam devam et",
                     "yanlış anlamadıysam şunu yap", "yine de güzel olmuş", ""):
            self.assertCandidate(text, False)

    def test_code_and_quotes_do_not_count(self) -> None:
        self.assertCandidate("look at this log:\n```\nthat's wrong, still broken\n```", False)
        self.assertCandidate("the test prints `that is wrong`", False)
        self.assertCandidate("> I told you\nnice work", False)
        self.assertCandidate("```\nlog\n```\nno, that's wrong")

    def test_reports_matches_and_languages(self) -> None:
        found = detect("yine olmadı")
        self.assertIn("tr:yine-olmadi", found.matched)
        self.assertGreaterEqual(found.score, 1.0)
        self.assertFalse(detect("yine olmadı", languages=["en"]).candidate)


def _write(path: Path, records: list) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write((record if isinstance(record, str) else json.dumps(record)) + "\n")


def human(text: str) -> dict:
    return {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": text}}


def assistant(*blocks: dict) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}}


def tool_use(name: str, **tool_input: str) -> dict:
    return {"type": "tool_use", "id": "t", "name": name, "input": tool_input}


def tool_result() -> dict:
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}}


class TranscriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "t.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_last_turn_stops_at_human_message(self) -> None:
        _write(self.path, [
            human("first"), assistant(tool_use("Read", file_path="old.py")),
            human("deploy it"),
            assistant({"type": "thinking", "thinking": "x"}, tool_use("Bash", command="cat log | tail -5 && git status")),
            tool_result(),
            {"type": "user", "isMeta": True, "message": {"content": "meta"}},
            {"type": "user", "origin": {"kind": "task-notification"}, "message": {"content": "bg done"}},
            assistant(tool_use("Edit", file_path="src/app.ts"), {"type": "text", "text": "Pushed."}),
        ])
        turn = last_agent_turn(self.path)
        self.assertEqual(turn.tools, ["Bash", "Edit"])
        self.assertEqual(turn.paths, ["src/app.ts"])
        self.assertIn("git status", turn.action)
        self.assertIn("said: Pushed.", turn.action)
        self.assertNotIn("old.py", turn.action)
        self.assertFalse(turn.outside)

    def test_new_prompt_already_written_is_skipped(self) -> None:
        _write(self.path, [human("go"), assistant(tool_use("Bash", command="ls")), human("again?")])
        self.assertEqual(last_agent_turn(self.path).tools, ["Bash"])

    def test_broken_lines_are_skipped(self) -> None:
        _write(self.path, [human("go"), "{not json", assistant(tool_use("Write", file_path="a.md")), "[1, 2]",
                           '{"type": "assistant", "message": {"content": [{"type": "text"'])
        self.assertEqual(last_agent_turn(self.path).tools, ["Write"])

    def test_large_file_reads_only_the_tail(self) -> None:
        filler = assistant({"type": "text", "text": "x" * 2000})
        with self.path.open("w", encoding="utf-8") as handle:
            line = json.dumps(filler) + "\n"
            handle.write(json.dumps(human("old")) + "\n")
            handle.write(line * 12000)  # about 24 MB
            handle.write(json.dumps(human("go")) + "\n")
            handle.write(json.dumps(assistant(tool_use("WebFetch", url="https://example.com"))) + "\n")
        started = time.perf_counter()
        turn = last_agent_turn(self.path)
        self.assertLess(time.perf_counter() - started, 0.5)
        self.assertEqual(turn.tools, ["WebFetch"])
        self.assertTrue(turn.outside)

    def test_huge_single_line_is_cheap_and_skipped(self) -> None:
        import resource

        with self.path.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(human("go")) + "\n")
            handle.write(json.dumps(assistant(tool_use("Bash", command="ls"))) + "\n")
            handle.write('{"type": "assistant", "message": {"content": [{"type": "text", "text": "'
                         + "y" * (20 * 1024 * 1024) + '"}]}}\n')
        before = resource.getrusage(resource.RUSAGE_SELF)
        turn = last_agent_turn(self.path)
        after = resource.getrusage(resource.RUSAGE_SELF)
        self.assertLess(after.ru_utime - before.ru_utime + after.ru_stime - before.ru_stime, 0.5)
        self.assertEqual(turn.tools, [])  # the 20 MB line is past the scan limit and the line limit

    def test_long_line_under_limit_is_read(self) -> None:
        _write(self.path, [human("go"), assistant(tool_use("Bash", command="ls"), {"type": "text", "text": "z" * 300000})])
        turn = last_agent_turn(self.path)
        self.assertEqual(turn.tools, ["Bash"])
        line = assistant({"type": "text", "text": "w" * (3 * 1024 * 1024)})
        _write(self.path, [human("go"), assistant(tool_use("Edit", file_path="a")), line])
        self.assertEqual(last_agent_turn(self.path).tools, ["Edit"])  # the 3 MB record is dropped

    def test_turns_reach_back(self) -> None:
        _write(self.path, [human("a"), assistant(tool_use("WebFetch", url="https://x.org")), human("b"),
                           assistant(tool_use("Bash", command="ls"))])
        self.assertFalse(last_agent_turn(self.path).outside)
        self.assertTrue(last_agent_turn(self.path, turns=2).outside)

    def test_outside_content(self) -> None:
        self.assertTrue(is_outside("WebSearch", {}))
        self.assertTrue(is_outside("mcp__claude_ai_Gmail__search", {}))
        self.assertTrue(is_outside("mcp__playwright__browser_snapshot", {}))
        self.assertTrue(is_outside("Bash", {"command": "curl -s https://example.com/x"}))
        self.assertTrue(is_outside("Bash", {"command": "gh issue view 12"}))
        self.assertTrue(is_outside("Bash", {"command": "gh pr view 3 --comments"}))
        self.assertTrue(is_outside("Bash", {"command": "curl localhost:3000/health"}))  # curl is not local
        self.assertTrue(is_outside("Bash", {"command": "echo https://example.com"}))
        self.assertTrue(is_outside("Bash", {"command": "wget example.com/x"}))
        for command in ("git clone x", "git pull", "git fetch origin", "npx create-app", "pip install foo",
                        "gh api repos/a/b"):
            self.assertTrue(is_outside("Bash", {"command": command}), command)
        for command in ("ls -la", "cat log | tail", "git status && git diff"):
            self.assertFalse(is_outside("Bash", {"command": command}), command)
        for name in ("Agent", "Task", "mcp__memory__read", "SomeNewTool"):
            self.assertTrue(is_outside(name, {}), name)
        for name in ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "Grep", "Glob", "LS", "TodoWrite",
                     "Skill"):
            self.assertFalse(is_outside(name, {"file_path": "a.py"}), name)


class TomlTest(unittest.TestCase):
    SAMPLE = '''
# intern settings
[recall]
max_lessons = 5          # more lessons
token_budget = 1_000
[distill]
command = "my-llm --flag \\"x\\" # not a comment"
timeout_seconds = 12.5
[detect]
languages = ["en",
  'tr',  # Turkish
]
[future.section]
enabled = true
'''

    def test_subset_parser(self) -> None:
        data = toml_lite._Parser(self.SAMPLE).parse()
        self.assertEqual(data["recall"], {"max_lessons": 5, "token_budget": 1000})
        self.assertEqual(data["distill"]["command"], 'my-llm --flag "x" # not a comment')
        self.assertEqual(data["distill"]["timeout_seconds"], 12.5)
        self.assertEqual(data["detect"]["languages"], ["en", "tr"])
        self.assertIs(data["future"]["section"]["enabled"], True)

    def test_same_result_as_tomllib_when_available(self) -> None:
        if toml_lite._tomllib is None:
            self.skipTest("tomllib needs Python 3.11")
        self.assertEqual(toml_lite._Parser(self.SAMPLE).parse(), toml_lite._tomllib.loads(self.SAMPLE))

    def test_errors_name_the_line(self) -> None:
        for text in ("[recall]\nmax_lessons = ", "a = 'open", "a = 1\na = 2", "a = 1 2", "[[x]]", "a = nope"):
            with self.assertRaises(toml_lite.TomlError) as caught:
                toml_lite._Parser(text).parse()
            self.assertIn("line", str(caught.exception))

    def test_config_load_merges_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertEqual(config.load(home), config.DEFAULTS)
            (home / "config.toml").write_text(self.SAMPLE, encoding="utf-8")
            settings = config.load(home)
            self.assertEqual(settings["recall"]["max_lessons"], 5)
            self.assertEqual(settings["decay"]["half_life_days"], 365)
            (home / "config.toml").write_text('[recall]\nmax_lessons = "many"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                config.load(home)
            (home / "config.toml").write_text("[recall\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                config.load(home)


if __name__ == "__main__":
    unittest.main()
