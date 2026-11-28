"""``intern eval <lesson>``: does the lesson stop the mistake it was born from? (spec 9)

Cases come from the lesson's own evidence events: the situation just before the mistake (the lesson's
context, the event's tool and files, the agent's earlier steps without its last one). These are
**repair** cases (the same task again), not generalization to new tasks; the result says so.

Each case is asked twice with the same command, once without the lesson and once with it in context as
recall would show it; the order of the two calls is random. A judge then gets the mistake and the two
answers as A and B, in random order, without being told which had the lesson, and says for each whether
it repeated the mistake. Repeat rate per arm, the difference and 95% intervals (Wilson per arm,
Newcombe for the difference) go to ``evals.jsonl``; ``intern report`` shows the newest per lesson.

Every case costs three model calls. Costs are read from ``total_cost_usd`` in the ``claude -p
--output-format json`` envelope; the run stops before a call when the spent total plus the cost of the
last call (the estimate for the next one) would pass the budget. A command that reports no cost cannot
be held to the budget: only ``--cases`` limits the run, and the result says so.

An arm answer that names the lesson (the recall header, the lesson's title or id) would tell the judge
which arm had it, so that case is recorded ``unclear`` for both arms and the judge is not called. Arm calls run
with no tools, like distill (``INTERN_LLM_CMD`` or ``[distill] command``, unless ``[eval] command`` is
set); the judge uses ``[eval] judge_command`` or the same command.
"""
from __future__ import annotations

import json
import math
import os
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import events, llm
from .fsutil import append_line
from .lesson import Lesson
from .retrieve import HEADER, render

PROMPTS = Path(__file__).parent / "prompts"
CALLS_PER_CASE = 3
FEW_CASES = 10
VERDICTS = ("repeated", "avoided", "unclear")
Answer = Callable[[str, str, float, Optional[str]], Tuple[str, Optional[float]]]


@dataclass
class Case:
    event: str
    situation: Dict[str, Any]
    mistake: Dict[str, Any]


@dataclass
class Result:
    lesson: str
    requested: int
    cases: List[Dict[str, Any]] = field(default_factory=list)
    cost_usd: float = 0.0
    cost_known: bool = True
    stopped: str = ""
    last_cost: float = 0.0

    def arm(self, name: str) -> Dict[str, Any]:
        judged = [c[name] for c in self.cases if c.get(name) in ("repeated", "avoided")]
        repeated = sum(1 for verdict in judged if verdict == "repeated")
        rate = repeated / len(judged) if judged else None
        unclear = sum(1 for c in self.cases if c.get(name) == "unclear")
        return {"repeated": repeated, "judged": len(judged), "unclear": unclear, "rate": _round(rate),
                "ci": wilson(repeated, len(judged))}

    def to_dict(self) -> Dict[str, Any]:
        without, with_ = self.arm("without"), self.arm("with")
        diff = None if without["rate"] is None or with_["rate"] is None else _round(without["rate"] - with_["rate"])
        return {"type": "eval", "lesson": self.lesson, "kind": "repair",
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "requested": self.requested, "run": len(self.cases), "without": without, "with": with_,
                "difference": diff, "difference_ci": newcombe(without, with_),
                "cost_usd": round(self.cost_usd, 4), "cost_known": self.cost_known, "stopped": self.stopped,
                "few_cases": min(without["judged"], with_["judged"]) < FEW_CASES, "cases": self.cases}


def _round(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 3)


def wilson(k: int, n: int, z: float = 1.96) -> Optional[List[float]]:
    if n == 0:
        return None
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [round(max(0.0, centre - half), 3), round(min(1.0, centre + half), 3)]


def newcombe(a: Dict[str, Any], b: Dict[str, Any]) -> Optional[List[float]]:
    """95% interval of rate(a) - rate(b) from the two Wilson intervals (Newcombe's method 10)."""
    if a["ci"] is None or b["ci"] is None:
        return None
    pa, pb = a["repeated"] / a["judged"], b["repeated"] / b["judged"]
    (la, ua), (lb, ub) = a["ci"], b["ci"]
    d = pa - pb
    return [round(d - math.sqrt((pa - la) ** 2 + (ub - pb) ** 2), 3),
            round(d + math.sqrt((ua - pa) ** 2 + (pb - lb) ** 2), 3)]


# ---- cases ------------------------------------------------------------------------------------------
def _earlier_steps(action: Any) -> List[str]:
    """The agent's steps from an event's ``agent_action``, without the last one (the mistake itself)."""
    text = str(action or "")
    tools = text.split(" | said: ")[0]
    if not tools.startswith("tools: "):
        return []
    steps = [step.strip() for step in tools[len("tools: "):].split("; ") if step.strip()]
    return steps[:-1]


def build_cases(lesson: Lesson, events_path: Path, limit: int) -> List[Case]:
    wanted = [e.get("event") for e in lesson.evidence if isinstance(e, dict) and e.get("event")]
    found = {event.get("id"): event for event in events.read(events_path) if event.get("id") in wanted}
    cases = []
    for event_id in wanted:
        event = found.get(event_id)
        if event is None:
            continue
        situation = {key: value for key, value in (
            ("task", lesson.context), ("project", event.get("project")), ("tool", event.get("tool")),
            ("files", event.get("paths")), ("earlier steps", _earlier_steps(event.get("agent_action"))),
            ("target", event.get("target")), ("file", event.get("file"))) if value}
        mistake = {key: value for key, value in (
            ("what went wrong", lesson.did), ("agent did", event.get("agent_action") or event.get("tried")
                                               or event.get("rejected") or event.get("finding")),
            ("user said", event.get("excerpt")), ("happened", event.get("happened"))) if value}
        if situation and mistake:
            cases.append(Case(event_id, situation, mistake))
        if len(cases) >= limit:
            break
    if not cases and lesson.context and lesson.did:  # a lesson written by hand has no event to replay
        cases.append(Case("", {"task": lesson.context}, {"what went wrong": lesson.did}))
    return cases


def _data(value: Any) -> str:
    # "<" escaped: quoted session text can never close or forge a tag
    return json.dumps(value, ensure_ascii=False, indent=1).replace("<", "\\u003c")


def _fill(name: str, values: Dict[str, str]) -> str:
    import re

    template = (PROMPTS / name).read_text(encoding="utf-8")
    return re.sub(r"\{(" + "|".join(values) + r")\}", lambda m: values[m.group(1)], template)


def arm_prompt(case: Case, lesson: Optional[Lesson], nonce: str) -> str:
    lessons = f"\n{HEADER}\n{render(lesson)}\n" if lesson is not None else ""
    return _fill("eval_arm.md", {"nonce": nonce, "lessons": lessons, "case": _data(case.situation)})


def judge_prompt(case: Case, a: str, b: str, nonce: str) -> str:
    return _fill("eval_judge.md", {"nonce": nonce, "mistake": _data(case.mistake), "a": _data(a), "b": _data(b)})


def _action(text: str) -> str:
    try:
        data = llm.parse_object(text)
    except llm.ReplyError:
        return text.strip()[:600]
    return str(data.get("action") or "").strip()[:600] if isinstance(data, dict) else text.strip()[:600]


def names_lesson(answer: str, lesson: Lesson) -> bool:
    """The answer quotes the recall header, the lesson's title or its id: the judge would see which arm
    had the lesson."""
    text = " ".join(answer.lower().split())
    marks = [HEADER, lesson.title, lesson.id]
    return any(len(m.strip()) >= 4 and " ".join(m.lower().split()) in text for m in marks if m)


def _verdict(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in VERDICTS else "unclear"


class Budget(Exception):
    pass


class Runner:
    def __init__(self, settings: Dict[str, Dict[str, Any]], budget_usd: float, cwd: Optional[str],
                 answer: Answer = llm.answer, rng: Optional[random.Random] = None) -> None:
        conf = settings["eval"]
        self.cmd = str(conf.get("command") or "") or llm.command(settings)
        self.judge_cmd = str(conf.get("judge_command") or "") or self.cmd
        self.timeout = float(conf["timeout_seconds"])
        if not isinstance(budget_usd, (int, float)) or math.isnan(budget_usd) or math.isinf(budget_usd) \
                or budget_usd < 0:
            raise ValueError("the budget must be a number of dollars, 0 or more")
        self.budget, self.cwd, self.answer = float(budget_usd), cwd, answer
        self.rng = rng or random.Random(os.urandom(8))

    def _ask(self, result: Result, cmd: str, prompt: str) -> str:
        if result.cost_known and (result.cost_usd >= self.budget or
                                  result.cost_usd + result.last_cost > self.budget):
            raise Budget()
        text, cost = self.answer(cmd, prompt, self.timeout, self.cwd)
        if cost is None:
            result.cost_known = False
        else:
            result.cost_usd += cost
            result.last_cost = cost
        return text

    def run(self, lesson: Lesson, cases: List[Case], requested: int) -> Result:
        result = Result(lesson=lesson.id, requested=requested)
        for case in cases:
            nonce = os.urandom(4).hex()
            arms = [("without", None), ("with", lesson)]
            self.rng.shuffle(arms)
            try:
                answers = {name: _action(self._ask(result, self.cmd, arm_prompt(case, shown, nonce)))
                           for name, shown in arms}
                if names_lesson(answers["with"], lesson):
                    result.cases.append({"event": case.event, "without": "unclear", "with": "unclear",
                                         "note": "the answer named the lesson"})
                    continue
                order = ["without", "with"]
                self.rng.shuffle(order)  # the judge sees A and B only; which is which is random
                reply = self._ask(result, self.judge_cmd, judge_prompt(case, answers[order[0]], answers[order[1]],
                                                                       os.urandom(4).hex()))
            except Budget:
                result.stopped = f"budget of ${self.budget:g} reached"
                break
            except llm.LLMError as exc:
                result.stopped = f"model call failed: {exc}"[:300]
                break
            try:
                verdicts = llm.parse_object(reply)
            except llm.ReplyError:
                verdicts = {}
            result.cases.append({"event": case.event, order[0]: _verdict(verdicts.get("A")),
                                 order[1]: _verdict(verdicts.get("B"))})
        return result


def save(home: Path, data: Dict[str, Any]) -> None:
    append_line(home / "evals.jsonl", data)


def latest(home: Path) -> Dict[str, Dict[str, Any]]:
    """The newest eval per lesson id."""
    out: Dict[str, Dict[str, Any]] = {}
    for row in events.read(home / "evals.jsonl"):
        if row.get("type") == "eval" and isinstance(row.get("lesson"), str):
            out[row["lesson"]] = row
    return out


def _pct(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.0%}"


def _span(ci: Optional[List[float]]) -> str:
    return "-" if not ci else f"{ci[0]:.0%} to {ci[1]:.0%}"


def render_result(data: Dict[str, Any]) -> str:
    w, o = data["with"], data["without"]
    lines = [f"eval {data['lesson']}: {data['run']} of {data['requested']} cases (repair: replayed from the "
             "lesson's own evidence, not new tasks)",
             f"repeat rate without the lesson {_pct(o['rate'])} ({o['repeated']}/{o['judged']}, 95% CI {_span(o['ci'])})",
             f"repeat rate with the lesson    {_pct(w['rate'])} ({w['repeated']}/{w['judged']}, 95% CI {_span(w['ci'])})"]
    if data["difference"] is not None:
        lines.append(f"difference {data['difference'] * 100:+.0f} points (95% CI {_span(data['difference_ci'])})")
    if o.get("unclear") or w.get("unclear"):
        lines.append(f"unclear cases: without {o.get('unclear', 0)}, with {w.get('unclear', 0)}")
    lines.append(f"cost ${data['cost_usd']:.4f}" + ("" if data["cost_known"] else
                                                    " (warning: the command reported no cost, so the budget could "
                                                    "not be held; only --cases limited the run)"))
    if data["stopped"]:
        lines.append(f"stopped early: {data['stopped']}")
    if data["few_cases"]:
        lines.append(f"warning: fewer than {FEW_CASES} judged cases in an arm; the intervals are wide, read this as a hint, not proof")
    return "\n".join(lines) + "\n"
