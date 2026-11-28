"""A stand-in for `claude -p` in tests: reads the prompt on stdin, answers per FAKE_LLM_MODE.

Modes: real (every candidate is a lesson), false (none is), mixed (c1 lesson, c2 duplicate of c1, c3 not
real), dup:<id> (every candidate duplicates lesson <id>), outside-check (lesson title says whether the
event block was escaped), fail (exit 1), garbage (no JSON), partial (answers c1 only). The reply is wrapped
in the `--output-format json` envelope unless FAKE_LLM_BARE is set. The prompt is saved to FAKE_LLM_DUMP.
FAKE_LLM_RULE (JSON) and FAKE_LLM_CATEGORY are copied into every answer.
"""
import json
import os
import re
import sys

prompt = sys.stdin.read()
if os.environ.get("FAKE_LLM_DUMP"):
    with open(os.environ["FAKE_LLM_DUMP"], "w", encoding="utf-8") as handle:
        handle.write(prompt)
mode = os.environ.get("FAKE_LLM_MODE", "real")
if os.environ.get("FAKE_LLM_REPLY"):  # a raw reply, printed as is (malformed reply tests)
    print(os.environ["FAKE_LLM_REPLY"])
    sys.exit(0)
refs = re.findall(r'<event-[0-9a-f]+ ref="(c\d+)">', prompt)


def lesson(ref):
    return {"title": f"Lesson from {ref}", "context": "ctx", "did": "did", "instead": f"do the right thing {ref}",
            "why": "because", "do": "good", "dont": "bad",
            "scope": {"project": "*", "tools": ["Bash"], "paths": [], "intents": ["git"]}}


if mode == "fail":
    sys.stderr.write("model unavailable\n")
    sys.exit(1)
if mode == "garbage":
    print("I could not do that.")
    sys.exit(0)
answers = []
for index, ref in enumerate(refs):
    if mode == "false":
        answers.append({"ref": ref, "real": False, "duplicate_of": None, "lesson": None})
    elif mode.startswith("dup:"):
        answers.append({"ref": ref, "real": True, "duplicate_of": mode[4:], "lesson": None})
    elif mode == "mixed":
        answers.append([{"ref": ref, "real": True, "duplicate_of": None, "lesson": lesson(ref)},
                        {"ref": ref, "real": True, "duplicate_of": "c1", "lesson": None},
                        {"ref": ref, "real": False, "duplicate_of": None, "lesson": None}][index % 3])
    elif mode == "partial" and index > 0:
        continue
    else:
        answers.append({"ref": ref, "real": True, "duplicate_of": None, "lesson": lesson(ref)})
for answer in answers:  # FAKE_LLM_RULE / FAKE_LLM_CATEGORY: added to every answer as given (JSON / text)
    if os.environ.get("FAKE_LLM_RULE"):
        answer["rule"] = json.loads(os.environ["FAKE_LLM_RULE"])
    if os.environ.get("FAKE_LLM_CATEGORY"):
        answer["category"] = os.environ["FAKE_LLM_CATEGORY"]
reply = {"candidates": answers}
if os.environ.get("FAKE_LLM_BARE"):
    print(json.dumps(reply))
else:
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": "```json\n" + json.dumps(reply) + "\n```"}))
