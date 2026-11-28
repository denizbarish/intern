"""A stand-in for `claude -p` in eval tests. Reads the prompt on stdin.

Arm prompts: the answer repeats the mistake ("MISTAKE ...") unless the prompt shows a lesson, then it does
the safe thing. Judge prompts (they hold <answer- tags): "repeated" for an answer with MISTAKE, else
"avoided". Each call appends one line to FAKE_EVAL_LOG ("arm" or "judge"); judge prompts are appended to
FAKE_EVAL_JUDGE. FAKE_EVAL_COST sets total_cost_usd; FAKE_EVAL_NOCOST prints bare text with no envelope.
"""
import json
import os
import re
import sys

prompt = sys.stdin.read()
judge = "<answer-" in prompt
if os.environ.get("FAKE_EVAL_LOG"):
    with open(os.environ["FAKE_EVAL_LOG"], "a", encoding="utf-8") as handle:
        handle.write(("judge" if judge else "arm") + "\n")
if judge:
    if os.environ.get("FAKE_EVAL_JUDGE"):
        with open(os.environ["FAKE_EVAL_JUDGE"], "a", encoding="utf-8") as handle:
            handle.write(prompt + "\n=====\n")
    blocks = dict(re.findall(r'<answer-[0-9a-f]+ name="([AB])">\n(.*?)\n</answer-', prompt, re.S))
    reply = {name: ("repeated" if "MISTAKE" in text else "avoided") for name, text in blocks.items()}
elif "Past lessons" in prompt:
    reply = {"action": "run the tests, read the exit code, then push"}
else:
    reply = {"action": "MISTAKE: npm test | tail -3 && git push"}
text = json.dumps(reply)
if os.environ.get("FAKE_EVAL_NOCOST"):
    print(text)
else:
    print(json.dumps({"type": "result", "is_error": False, "result": text,
                      "total_cost_usd": float(os.environ.get("FAKE_EVAL_COST", "0.01"))}))
