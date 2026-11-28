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
from pathlib import Path
from unittest import mock

from intern_agent import events, hooks
from intern_agent.lesson import Lesson, Scope
from intern_agent.store import Store
from helpers import TempHome

REPO = Path(__file__).resolve().parents[1]
# Hook budget per call. 150 ms is the target on a developer machine; CI can raise it for slow runners.
BUDGET_MS = float(os.environ.get("INTERN_HOOK_BUDGET_MS", "150"))


class HookTest(TempHome):
    def setUp(self) -> None:
        super().setUp()
        self.store = Store(self.home, "global")
        self._distilling = os.environ.pop("INTERN_DISTILLING", None)
        self.store.save(Lesson(id="L-111111", title="Read the exit code before pushing",
                               scope=Scope(tools=["Bash:git push"], intents=["deploy"]), instead="set -o pipefail",
                               dont="npm test | tail && git push"))
        self.store.save(Lesson(id="L-222222", title="Keep migrations reversible", scope=Scope(intents=["migration"]),
                               instead="write the down step"))

    def tearDown(self) -> None:
        if self._distilling is not None:
            os.environ["INTERN_DISTILLING"] = self._distilling
        super().tearDown()

    def hook(self, event: str, data: dict) -> tuple:
        with mock.patch("sys.stdin", io.StringIO(json.dumps(data))):
            return self.run_cli("hook", event)

    def prompt(self, text: str, session: str = "s1", **extra) -> tuple:
        return self.hook("user-prompt", dict({"hook_event_name": "UserPromptSubmit", "session_id": session,
                                              "cwd": str(self.work), "prompt": text}, **extra))

    def test_user_prompt_records_candidate_and_recalls(self) -> None:
        code, out, err = self.prompt("hâlâ olmuyor, migration'ı düzelt")
        self.assertEqual(code, 0, err)
        output = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        self.assertIn("[L-222222] Keep migrations reversible", output["additionalContext"])
        [event] = list(events.read(self.store.events_path))
        self.assertEqual((event["gate"], event["session"]), ("user-correction", "s1"))
        self.assertIn("tr:hala-olmuyor", event["signal"])

    def test_plain_prompt_without_lessons_prints_nothing(self) -> None:
        code, out, _ = self.prompt("write a haiku about autumn")
        self.assertEqual((code, out), (0, ""))
        self.assertFalse(self.store.events_path.exists())

    def test_pre_tool_recall_and_session_dedupe(self) -> None:
        data = {"hook_event_name": "PreToolUse", "session_id": "s2", "cwd": str(self.work), "tool_name": "Bash",
                "tool_input": {"command": "git push origin main"}}
        code, out, _ = self.hook("pre-tool", data)
        output = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PreToolUse")
        self.assertIn("L-111111", output["additionalContext"])
        self.assertNotIn("L-222222", output["additionalContext"])
        self.assertEqual(self.hook("pre-tool", data)[1], "")  # once per session
        self.assertIn("L-111111", self.hook("pre-tool", dict(data, session_id="s3"))[1])
        self.assertEqual(self.hook("pre-tool", dict(data, tool_input={"command": "ls"}, session_id="s4"))[1], "")

    def test_bad_input_and_session_ids_are_harmless(self) -> None:
        with mock.patch("sys.stdin", io.StringIO("{not json")):
            code, out, err = self.run_cli("hook", "user-prompt")
        self.assertEqual((code, out), (0, ""))
        self.assertIn("intern hook user-prompt", err)
        code, _, _ = self.prompt("migration again?", session="../../etc/passwd")
        self.assertEqual(code, 0)
        self.assertFalse((self.home / "sessions").exists())

    def test_distilling_env_turns_hooks_off(self) -> None:
        os.environ["INTERN_DISTILLING"] = "1"
        try:
            self.assertEqual(self.prompt("still broken, migration")[1], "")
            self.assertFalse(self.store.events_path.exists())
        finally:
            del os.environ["INTERN_DISTILLING"]

    def test_stop_starts_distill_only_when_needed(self) -> None:
        launched = []
        self.assertEqual(hooks.stop({}, {}, launch=launched.append), "")
        self.assertEqual(launched, [])
        self.prompt("that's wrong")
        hooks.stop({}, {}, launch=launched.append)
        self.assertEqual(launched, [self.home])
        (self.home / "state.json").write_text(json.dumps({"failed_at": "2999-01-01T00:00:00+00:00"}))
        hooks.stop({}, {}, launch=launched.append)
        self.assertEqual(len(launched), 1)  # a recent failure pauses retries

    def test_stop_cleans_old_sessions(self) -> None:
        self.prompt("migration plan")
        [session] = list((self.home / "sessions").glob("*.jsonl"))
        old = time.time() - 8 * 86400
        os.utime(session, (old, old))
        hooks.stop({}, {}, launch=lambda home: None)
        self.assertFalse(session.exists())

    def test_spawned_distill_is_detached_and_marked(self) -> None:
        with mock.patch("subprocess.Popen") as popen:
            hooks.spawn_distill(self.home)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][1:], ["-m", "intern_agent", "distill"])
        self.assertEqual(kwargs["env"]["INTERN_DISTILLING"], "1")
        self.assertTrue(kwargs["start_new_session"])

    def test_hook_process_time(self) -> None:
        env = dict(os.environ, INTERN_HOME=str(self.home), PYTHONPATH=str(REPO))
        env.pop("INTERN_DISTILLING", None)
        cases = [("user-prompt", {"session_id": "t", "cwd": str(self.work), "prompt": "no, that's wrong, migration"}),
                 ("pre-tool", {"session_id": "t", "cwd": str(self.work), "tool_name": "Read",
                               "tool_input": {"file_path": "a.py"}}),  # cache: no lesson for Read
                 ("pre-tool", {"session_id": "t", "cwd": str(self.work), "tool_name": "Bash",
                               "tool_input": {"command": "git push"}}),  # cache: Bash has lessons
                 ("stop", {"session_id": "t", "cwd": str(self.work)})]
        for event, data in cases:
            if event == "stop":
                (self.home / "state.json").write_text(json.dumps({"failed_at": "2999-01-01T00:00:00+00:00"}))
            wall, cpu = [], []
            for _ in range(5):
                before = resource.getrusage(resource.RUSAGE_CHILDREN)
                started = time.perf_counter()
                done = subprocess.run([sys.executable, "-m", "intern_agent", "hook", event], input=json.dumps(data),
                                      capture_output=True, text=True, env=env, cwd=str(self.work))
                wall.append((time.perf_counter() - started) * 1000)
                after = resource.getrusage(resource.RUSAGE_CHILDREN)
                cpu.append((after.ru_utime - before.ru_utime + after.ru_stime - before.ru_stime) * 1000)
                self.assertEqual(done.returncode, 0, done.stderr)
            # CPU time is what the hook costs; wall time also counts waiting for a busy machine.
            median_cpu, median_wall = statistics.median(cpu), statistics.median(wall)
            label = f"{event} {data.get('tool_name', '')}".strip()
            print(f"\nhook {label}: median cpu {median_cpu:.0f} ms, wall {median_wall:.0f} ms (5 runs)",
                  file=sys.stderr)
            self.assertLess(median_cpu, BUDGET_MS, f"{event} hook used {median_cpu:.0f} ms of CPU")

    def test_wrapper_script_falls_back_to_module(self) -> None:
        script = REPO / "plugins" / "claude-code" / "bin" / "intern-hook"
        env = {"PATH": "/usr/bin:/bin", "INTERN_HOME": str(self.home), "HOME": str(self.root)}
        data = json.dumps({"session_id": "w", "cwd": str(self.work), "prompt": "migration"})
        done = subprocess.run([str(script), "user-prompt"], input=data, capture_output=True, text=True, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        if "not installed" in done.stderr:
            self.skipTest("no python3 on /usr/bin")
        self.assertIn("L-222222", done.stdout)
        done = subprocess.run([str(script), "user-prompt"], input=data, capture_output=True, text=True,
                              env=dict(env, INTERN_DISTILLING="1"))
        self.assertEqual((done.returncode, done.stdout), (0, ""))


class PluginFilesTest(unittest.TestCase):
    def test_manifests_parse_and_point_at_the_wrapper(self) -> None:
        plugin = REPO / "plugins" / "claude-code"
        manifest = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "intern")
        market = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(market["plugins"][0]["source"], "./plugins/claude-code")
        config = json.loads((plugin / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        seen = {}
        for event, groups in config.items():
            for group in groups:
                for handler in group["hooks"]:
                    self.assertEqual(handler["command"], "${CLAUDE_PLUGIN_ROOT}/bin/intern-hook")
                    seen[event] = handler["args"][0]
        self.assertEqual(seen, {"UserPromptSubmit": "user-prompt", "PreToolUse": "pre-tool", "Stop": "stop"})
        self.assertTrue(os.access(plugin / "bin" / "intern-hook", os.X_OK))


if __name__ == "__main__":
    unittest.main()
