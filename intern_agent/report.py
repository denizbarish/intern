"""``intern report``: does each lesson hold? (spec 9)

Everything is computed from ``stats.jsonl`` (counters.py) and the lesson and rule files. Per lesson:
exposures, violations, violations after the lesson was shown in that session, compliance
(1 - exposed violations / exposures), blocked calls and when it was last seen. Totals: lessons by kind,
repeat rate (events that joined an existing lesson / every real event distill decided), the five most
broken lessons, rule proposals waiting for a decision, and the correction false positive rate.
Stage 3 adds, from ``events.jsonl`` and ``evals.jsonl``: implicit corrections (rejected tool calls,
changes the user undid), review findings and the lesson they repeat most, the deferred backlog (how
many, how old, how many deferred more than once) and the newest ``intern eval`` result per lesson.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import counters, events
from .lesson import KINDS
from .rules import RuleBook
from .store import Store, all_lessons

TABLE_ROWS = 15
MAX_LINES = 50


def build(stores: List[Store], book: RuleBook, stats_path, since: Optional[datetime] = None) -> Dict[str, Any]:
    data = counters.rows(stats_path, since)
    counts = counters.tally(stats_path, data=data)
    lessons = all_lessons(stores)
    by_kind = {kind: 0 for kind in KINDS}
    per_lesson = []
    for store, lesson in lessons:
        by_kind[lesson.kind] = by_kind.get(lesson.kind, 0) + 1
        c = counts.get(lesson.id, counters.Counts())
        per_lesson.append(dict({"id": lesson.id, "store": store, "kind": lesson.kind, "title": lesson.title},
                               **c.to_dict()))
    decided = [row for row in data if row.get("type") == "distill"]
    real = [row for row in decided if row.get("outcome") in ("lesson", "duplicate")]
    repeats = sum(1 for row in real if row.get("outcome") == "duplicate")
    corrections = [row for row in decided if row.get("gate") == "user-correction"]
    rejected = sum(1 for row in corrections if row.get("outcome") == "rejected")
    rules = book.all()
    top = sorted((row for row in per_lesson if row["violations"]), key=lambda r: (-r["violations"], r["id"]))[:5]
    active = (lambda r: r["exposures"] + r["violations"] + r["blocked"])
    per_lesson.sort(key=lambda r: (-active(r), r["id"]))
    home = Path(stats_path).parent
    gates = _gates(home / "events.jsonl", since)
    titles = {lesson.id: lesson.title for _, lesson in lessons}
    repeats_by = {}
    for row in decided:
        if row.get("gate") == "review-finding" and row.get("outcome") == "duplicate" and row.get("lesson"):
            repeats_by[row["lesson"]] = repeats_by.get(row["lesson"], 0) + 1
    top_review = max(sorted(repeats_by), key=lambda k: repeats_by[k]) if repeats_by else None
    from .evaluate import latest

    evals = [{"lesson": lid, "title": titles.get(lid, ""), "ts": row.get("ts"), "run": row.get("run"),
              "without": (row.get("without") or {}).get("rate"), "with": (row.get("with") or {}).get("rate"),
              "difference": row.get("difference"), "few_cases": row.get("few_cases")}
             for lid, row in sorted(latest(home).items())]
    return {
        "since": since.isoformat(timespec="seconds") if since else None,
        "gates": gates,
        "evals": evals,
        "review_top": ({"lesson": top_review, "title": titles.get(top_review, ""), "repeats": repeats_by[top_review]}
                       if top_review else None),
        "lessons": per_lesson,
        "totals": {
            "lessons": len(lessons), "by_kind": by_kind,
            "exposures": sum(r["exposures"] for r in per_lesson),
            "violations": sum(r["violations"] for r in per_lesson),
            "exposed_violations": sum(r["exposed_violations"] for r in per_lesson),
            "blocked": sum(r["blocked"] for r in per_lesson),
            "real_events": len(real), "repeats": repeats,
            "repeat_rate": round(repeats / len(real), 3) if real else None,
            "false_positive_rate": round(rejected / len(corrections), 3) if corrections else None,
            "rules": {status: sum(1 for r in rules if r.status == status)
                      for status in ("proposed", "active", "disabled", "rejected")},
        },
        "most_broken": [{"id": r["id"], "title": r["title"], "violations": r["violations"]} for r in top],
        "proposals": [{"id": r.id, "lesson": r.lesson, "summary": r.summary()} for r in rules if r.status == "proposed"],
    }


def _gates(path: Path, since: Optional[datetime]) -> Dict[str, Any]:
    """Counts of the stage 3 gates, and the deferred backlog's size and age."""
    now = datetime.now(timezone.utc)
    out: Dict[str, Any] = {"implicit-correction": 0, "rejected-tool": 0, "reverted": 0, "review-finding": 0,
                           "repeated-failure": 0}
    deferred: List[datetime] = []
    items: Dict[str, int] = {}
    for event in events.read(path):
        stamp = counters._when(event.get("ts"))
        if since is not None and (stamp is None or stamp < since):
            continue
        gate = event.get("gate")
        if gate == "implicit-correction":
            out["implicit-correction"] += 1
            signal = event.get("signal") or []
            out["rejected-tool"] += 1 if "rejected-tool" in signal else 0
            out["reverted"] += 1 if "reverted" in signal else 0
        elif gate == "review-finding":
            out["review-finding"] += 1
        elif gate == "papercut" and event.get("kind") == "repeated-failure":
            out["repeated-failure"] += 1
        elif gate == "deferred" and stamp is not None:
            deferred.append(stamp)
            key = " ".join(str(event.get("item") or "").lower().split())
            items[key] = items.get(key, 0) + 1
    ages = sorted((now - stamp).days for stamp in deferred)
    out["deferred"] = {"count": len(deferred), "oldest_days": ages[-1] if ages else None,
                       "median_days": ages[len(ages) // 2] if ages else None,
                       "repeated": sum(1 for n in items.values() if n > 1)}
    return out


def _pct(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.0%}"


def _cut(text: str, size: int) -> str:
    return text if len(text) <= size else text[: size - 3] + "..."


def render(report: Dict[str, Any], markdown: bool = False) -> str:
    t = report["totals"]
    kinds = ", ".join(f"{k} {v}" for k, v in t["by_kind"].items())
    head = ["Lesson", "Kind", "Exp", "Viol", "Shown+viol", "Comply", "Blocked", "Last seen", "Title"]
    rows = [[r["id"], r["kind"], str(r["exposures"]), str(r["violations"]), str(r["exposed_violations"]),
             _pct(r["compliance"]), str(r["blocked"]), (r["last_seen"] or "-")[:10], _cut(r["title"], 40)]
            for r in report["lessons"][:TABLE_ROWS]]
    summary = [
        f"Lessons: {t['lessons']} ({kinds}). Rules: " + ", ".join(f"{k} {v}" for k, v in t["rules"].items()),
        f"Exposures {t['exposures']}, violations {t['violations']} ({t['exposed_violations']} after being shown), "
        f"blocked {t['blocked']}",
        f"Repeat rate: {_pct(t['repeat_rate'])} of {t['real_events']} real events. "
        f"Correction false positive rate: {_pct(t['false_positive_rate'])}",
    ]
    g = report["gates"]
    d = g["deferred"]
    summary.append(f"Implicit corrections {g['implicit-correction']} (rejected tool calls {g['rejected-tool']}, "
                   f"reverted changes {g['reverted']}), repeated failing commands {g['repeated-failure']}, "
                   f"review findings {g['review-finding']}")
    if report["review_top"]:
        top = report["review_top"]
        summary.append(f"Most repeated review finding: {top['lesson']} x{top['repeats']}  {_cut(top['title'], 50)}")
    summary.append(f"Deferred backlog: {d['count']} items" + (
        f", oldest {d['oldest_days']} days, median {d['median_days']} days, {d['repeated']} deferred more than once"
        if d["count"] else ""))
    if report["since"]:
        summary.insert(0, f"Since {report['since']}")
    broken = [f"{b['id']} x{b['violations']}  {_cut(b['title'], 60)}" for b in report["most_broken"]]
    proposals = [f"{p['id']} (lesson {p['lesson']}): {_cut(p['summary'], 80)}  -> intern approve-rule {p['id']}"
                 for p in report["proposals"][:5]]
    evals = [f"{e['lesson']} repeat rate {_pct(e['without'])} without, {_pct(e['with'])} with "
             f"({e['run']} cases, {(e['ts'] or '')[:10]}){' few cases' if e['few_cases'] else ''}  {_cut(e['title'], 40)}"
             for e in report["evals"][:5]]
    if markdown:
        lines = ["# intern report", ""] + [f"- {line}" for line in summary] + ["", "| " + " | ".join(head) + " |",
                                                                              "|" + "---|" * len(head)]
        lines += ["| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |" for row in rows]
        if broken:
            lines += ["", "## Most broken", ""] + [f"- {line}" for line in broken]
        if proposals:
            lines += ["", "## Rule proposals", ""] + [f"- {line}" for line in proposals]
        if evals:
            lines += ["", "## Evals", ""] + [f"- {line}" for line in evals]
        return "\n".join(lines) + "\n"
    widths = [max(len(head[i]), *(len(row[i]) for row in rows)) if rows else len(head[i]) for i in range(len(head))]
    fmt = lambda cells: "  ".join(c.ljust(w) for c, w in zip(cells, widths)).rstrip()  # noqa: E731
    lines = summary + [""] + ([fmt(head)] + [fmt(row) for row in rows] if rows else ["no lessons"])
    if broken:
        lines += ["", "Most broken:"] + [f"  {line}" for line in broken]
    if proposals:
        lines += ["", "Rule proposals (run these yourself):"] + [f"  {line}" for line in proposals]
    if evals:
        lines += ["", "Evals (newest per lesson):"] + [f"  {line}" for line in evals]
    return "\n".join(lines[:MAX_LINES]) + "\n"
