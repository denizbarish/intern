from __future__ import annotations

import json
import unittest

from intern_agent import events
from helpers import TempHome


class CliTest(TempHome):
    def add(self, *extra: str) -> str:
        code, out, err = self.run_cli("add", "Read the exit code before pushing", "--instead", "set -o pipefail",
                                      "--tool", "Bash", "--intent", "git,deploy", "--json", *extra)
        self.assertEqual(code, 0, err)
        return json.loads(out)["id"]

    def test_add_list_show_rm(self) -> None:
        lesson_id = self.add()
        code, out, _ = self.run_cli("list", "--json")
        self.assertEqual(code, 0)
        [row] = json.loads(out)
        self.assertEqual((row["id"], row["store"], row["kind"]), (lesson_id, "global", "soft"))
        self.assertEqual(row["scope"]["intents"], ["git", "deploy"])

        code, out, _ = self.run_cli("show", lesson_id, "--json")
        self.assertEqual(json.loads(out)["instead"], "set -o pipefail")

        code, out, _ = self.run_cli("rm", lesson_id, "--yes")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.run_cli("list", "--json")[1]), [])
        gates = [e["gate"] for e in events.read(self.home / "events.jsonl")]
        self.assertEqual(gates, ["manual", "removed"])

    def test_add_links_its_event_and_masks_secrets(self) -> None:
        code, out, _ = self.run_cli("add", "Never paste ghp_" + "c" * 36, "--json")
        lesson = json.loads(self.run_cli("show", json.loads(out)["id"], "--json")[1])
        self.assertNotIn("ghp_", lesson["title"])
        [event] = list(events.read(self.home / "events.jsonl"))
        self.assertEqual(lesson["evidence"], [{"event": event["id"]}])
        self.assertNotIn("ghp_", event["note"])

    def test_project_store_needs_git_and_hints_gitignore(self) -> None:
        code, _, err = self.run_cli("add", "x", "--project")
        self.assertEqual(code, 2)
        self.assertIn("git repository", err)

        self.git_init()
        code, out, err = self.run_cli("add", "Use the repo's formatter", "--project")
        self.assertEqual(code, 0)
        self.assertIn(".intern/", err)
        self.assertTrue((self.work / ".intern" / "lessons").is_dir())
        stores = {row["store"] for row in json.loads(self.run_cli("list", "--json")[1])}
        self.assertEqual(stores, {"project"})

    def test_rm_without_yes_off_terminal_refuses(self) -> None:
        lesson_id = self.add()
        code, _, err = self.run_cli("rm", lesson_id)
        self.assertEqual(code, 2)
        self.assertIn("--yes", err)
        self.assertEqual(len(json.loads(self.run_cli("list", "--json")[1])), 1)

    def test_bad_and_unknown_ids(self) -> None:
        self.assertEqual(self.run_cli("show", "../../etc/passwd")[0], 2)
        self.assertEqual(self.run_cli("show", "L-ffffff")[0], 1)
        self.assertEqual(self.run_cli("rm", "L-ffffff", "--yes")[0], 1)

    def test_broken_lesson_file_is_reported_not_fatal(self) -> None:
        self.add()
        (self.home / "lessons" / "L-badbad.md").write_text("no frontmatter", encoding="utf-8")
        code, out, err = self.run_cli("list")
        self.assertEqual(code, 1)
        self.assertIn("Read the exit code", out)
        self.assertIn("L-badbad.md", err)

    def test_list_filters_by_kind(self) -> None:
        self.add()
        self.assertEqual(json.loads(self.run_cli("list", "--kind", "rule", "--json")[1]), [])


if __name__ == "__main__":
    unittest.main()
