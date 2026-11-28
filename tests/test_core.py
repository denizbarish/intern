from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from intern_agent import events, frontmatter
from intern_agent.lesson import Lesson, Scope
from intern_agent.redact import MASK, redact


class FrontmatterTest(unittest.TestCase):
    def test_round_trip_keeps_types_and_unicode(self) -> None:
        meta = {"id": "L-abc123", "scope": {"tools": ["Bash"], "paths": []}, "n": 3, "ok": True, "none": None,
                "title": "Push öncesi testler: çıkış kodu"}
        text = frontmatter.dumps(meta, "body\n")
        self.assertEqual(frontmatter.loads(text), (meta, "body\n"))

    def test_hand_edited_bare_word_is_a_string(self) -> None:
        meta, _ = frontmatter.loads("---\nkind: soft\n---\n")
        self.assertEqual(meta["kind"], "soft")

    def test_missing_fences_fail(self) -> None:
        for text in ("kind: soft\n", "---\nkind: soft\n"):
            with self.assertRaises(frontmatter.FrontmatterError):
                frontmatter.loads(text)

    def test_value_with_fence_text_stays_inside(self) -> None:
        meta = {"title": "a\n---\nb"}
        self.assertEqual(frontmatter.loads(frontmatter.dumps(meta, ""))[0], meta)


class LessonTest(unittest.TestCase):
    def lesson(self, **kw) -> Lesson:
        base = dict(id="L-0a1b2c", title="Read the exit code before pushing",
                    scope=Scope(tools=["Bash"], intents=["git"]), context="tests run before push",
                    did="npm test | tail && git push", instead="set -o pipefail", why="the pipe hides the code",
                    do="npm test; [ $? -eq 0 ] && git push", dont="npm test | tail -5 && git push")
        base.update(kw)
        return Lesson(**base)

    def test_text_round_trip(self) -> None:
        lesson = self.lesson(context="line one\nline two")
        again = Lesson.from_text(lesson.to_text())
        self.assertEqual(again, lesson)

    def test_body_is_readable(self) -> None:
        text = self.lesson().to_text()
        self.assertIn("**Instead:** set -o pipefail", text)
        self.assertIn("Don't: npm test | tail -5 && git push", text)

    def test_validation(self) -> None:
        for bad in ({"id": "x"}, {"kind": "hard"}, {"source": ["web"]}, {"title": " "}):
            with self.assertRaises(ValueError):
                self.lesson(**bad)

    def test_edited_body_is_read_back(self) -> None:
        text = self.lesson().to_text().replace("**Why:** the pipe hides the code", "**Why:** grep wins")
        self.assertEqual(Lesson.from_text(text).why, "grep wins")


class RedactTest(unittest.TestCase):
    def test_masks_secrets_and_personal_data(self) -> None:
        cases = [
            "key sk-ant-api03-AbCdEfGhIjKlMnOpQrSt",
            "token ghp_" + "a" * 36,
            "AKIAABCDEFGHIJKLMNOP",
            "mail me at someone@example.com",
            "card 4111 1111 1111 1111",
            "call +90 532 123 45 67",
            "call 05321234567",
            "call (212) 555-0123 x",
            "password = hunter2",
            "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertIn(MASK, redact(text))
        self.assertEqual(redact("password = hunter2"), f"password = {MASK}")

    def test_keeps_ordinary_text(self) -> None:
        for text in ("released 2026-11-28 as v1.2.3", "run 3 tests on port 3000", "1234 5678",
                     "order 4111 1111 1111 1112",  # fails Luhn
                     "artifact version 1795861146", "id 20261128093540"):
            with self.subTest(text=text):
                self.assertEqual(redact(text), text)


class EventsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "events.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_append_masks_and_caps_text(self) -> None:
        events.append(self.path, "manual", note="token ghp_" + "b" * 40 + " " + "x" * 1000, empty="")
        [event] = list(events.read(self.path))
        self.assertIn(MASK, event["note"])
        self.assertLessEqual(len(event["note"]), events.MAX_TEXT)
        self.assertNotIn("empty", event)

    def test_unknown_gate_rejected(self) -> None:
        with self.assertRaises(ValueError):
            events.append(self.path, "web")

    def test_parallel_appends_do_not_interleave(self) -> None:
        def worker() -> None:
            for _ in range(50):
                events.append(self.path, "papercut", note="x" * 400)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 400)
        for line in lines:
            json.loads(line)

    def test_torn_last_line_is_skipped(self) -> None:
        events.append(self.path, "manual", note="ok")
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write('{"id": "E-1", "ga')
        self.assertEqual(len(list(events.read(self.path))), 1)

    def test_file_is_private(self) -> None:
        events.append(self.path, "manual", note="ok")
        self.assertEqual(os.stat(self.path).st_mode & 0o077, 0)


class HardeningTest(unittest.TestCase):
    """Cases from the stage 0 review (2026-11-28)."""

    def test_env_style_and_url_secrets(self) -> None:
        for text in ("DB_PASSWORD=hunter2", "GITHUB_TOKEN=abc123def456", "OPENAI_API_KEY=xyz-123",
                     "aws_secret_access_key = wJalrXUtnFEMI", '"client_secret": "s3cr3t"',
                     "mysql://root:secret@localhost/db", "glpat-" + "a" * 20, "npm_" + "b" * 36,
                     "hf_" + "c" * 34, "Authorization: Bearer abcdefgh12345678"):
            with self.subTest(text=text):
                self.assertIn(MASK, redact(text))
        self.assertEqual(redact("DB_PASSWORD=hunter2"), f"DB_PASSWORD={MASK}")
        self.assertEqual(redact("mysql://root:secret@localhost/db"), f"mysql://root:{MASK}@localhost/db")

    def test_prose_and_code_survive(self) -> None:
        for text in ("the token was expired", "const token = getToken()", "token = get_token(user)",
                     "2026-11-28 10:00", "commit 3d43065 on port 8080", "uuid 123e4567-e89b-12d3-a456-426614174000"):
            with self.subTest(text=text):
                self.assertEqual(redact(text), text)

    def test_grouped_phone_is_masked_whole(self) -> None:
        self.assertEqual(redact("call (0212) 555-1234 now"), f"call {MASK} now")

    def test_linear_time_on_hostile_input(self) -> None:
        import time
        for text in ("-" * 200_000, "x" * 200_000, "a@" * 50_000,
                     "-----BEGIN RSA PRIVATE KEY-----" * 2_000 + "x" * 100_000, "token=" * 30_000):
            started = time.perf_counter()
            redact(text)
            self.assertLess(time.perf_counter() - started, 2.0, text[:20])

    def test_bad_field_types_raise_value_error(self) -> None:
        base = Lesson(id="L-0a1b2c", title="t").to_text()
        for key, value in (("stats", '"bad"'), ("scope", '["a"]'), ("evidence", "5"), ("source", "{}")):
            text = "\n".join(f"{key}: {value}" if line.startswith(f"{key}:") else line for line in base.split("\n"))
            with self.subTest(key=key), self.assertRaises(ValueError):
                Lesson.from_text(text)

    def test_body_with_label_like_lines_round_trips(self) -> None:
        lesson = Lesson(id="L-0a1b2c", title="t", instead="first\nDo: not a label\n\n  indented", do="x")
        self.assertEqual(Lesson.from_text(lesson.to_text()), lesson)

    def test_unlabelled_text_and_repeated_labels_are_kept(self) -> None:
        text = Lesson(id="L-0a1b2c", title="t").to_text() + "a note\n**Why:** one\n**Why:** two\ndo: prose\n"
        lesson = Lesson.from_text(text)
        self.assertEqual(lesson.notes, "a note")
        self.assertEqual(lesson.why, "one\n\ntwo\ndo: prose")

    def test_id_with_newline_is_invalid(self) -> None:
        from intern_agent.lesson import valid_id
        self.assertFalse(valid_id("L-abcdef\n"))
        self.assertTrue(valid_id("L-abcdef"))


if __name__ == "__main__":
    unittest.main()
