"""intern command line: lessons (add, list, show, rm), capture, distill, recall, hook, stats."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from . import __version__, capture, config, events, retrieve, trust
from .entry import HOOK_EVENTS
from .lesson import KINDS, Lesson, Scope, new_id
from .redact import redact
from .store import Store, all_lessons, stores_for


UNTRUSTED_HINT = ("This repository's .intern/ was not created by intern on this machine, so its lessons are not "
                  "recalled. Run `intern trust` here if you trust them.")
GITIGNORE_HINT = "Project lessons are local. Add this line to .gitignore: .intern/"


def _stores(cwd: Optional[Path] = None) -> list:
    return stores_for(cwd, include_untrusted=True)


def _find(lesson_id: str, store_name: Optional[str] = None) -> tuple:
    matches = [s for s in _stores() if (store_name is None or s.name == store_name) and s.has(lesson_id)]
    if len(matches) > 1:
        raise ValueError(f"{lesson_id} exists in both stores; pass --store global or --store project")
    if not matches:
        return None, None
    return matches[0], matches[0].get(lesson_id)


def _unused_id() -> str:
    """An id free in every store, so `show` and `rm` never have to guess."""
    stores = _stores()
    while True:
        candidate = new_id()
        if not any(store.has(candidate) for store in stores):
            return candidate


def _split(values: Optional[Sequence[str]]) -> list:
    out = []
    for value in values or []:
        out.extend(part.strip() for part in value.split(",") if part.strip())
    return out


def cmd_add(args: argparse.Namespace) -> int:
    if args.project:
        home = config.project_home()
        if home is None:
            print("intern: --project needs a git repository", file=sys.stderr)
            return 2
        created = not home.exists()
        if created:
            trust.add(config.global_home(), home.parent)  # intern made this store, so it may read it
        store = Store(home, "project", trust.is_trusted(config.global_home(), home.parent))
    else:
        created, store = False, Store(config.global_home(), "global")
    root = config.project_root()
    scope = Scope(project=root.name if (args.project and root) else "*", tools=_split(args.tool),
                  paths=_split(args.path), intents=_split(args.intent))
    event = events.append(store.events_path, "manual", note=args.title, correction=args.instead,
                          project=root.name if root else None)
    lesson = Lesson(id=_unused_id(), title=redact(args.title), scope=scope, evidence=[{"event": event["id"]}],
                    context=redact(args.context or ""), did=redact(args.did or ""),
                    instead=redact(args.instead or ""), why=redact(args.why or ""),
                    do=redact(args.do or ""), dont=redact(args.dont or ""))
    path = store.save(lesson)
    if args.json:
        print(json.dumps({"id": lesson.id, "store": store.name, "path": str(path)}))
    else:
        print(f"{lesson.id}  {store.name}  {path}")
        if created:
            print(GITIGNORE_HINT, file=sys.stderr)
    if not store.trusted:
        print(UNTRUSTED_HINT, file=sys.stderr)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    rows, errors = [], []
    for store in _stores():
        for lesson, error in store.all():
            if error:
                errors.append(f"{store.name}: {error}")
            elif args.kind is None or lesson.kind == args.kind:
                rows.append((store, lesson))
    if args.json:
        print(json.dumps([{"id": l.id, "store": s.name, "trusted": s.trusted and not l.untrusted, "kind": l.kind,
                           "title": l.title, "scope": l.scope.to_dict(), "exposures": l.exposures,
                           "violations": l.violations} for s, l in rows], ensure_ascii=False))
    else:
        for store, lesson in rows:
            mark = "" if store.trusted else "  (untrusted project store)"
            mark += "  (untrusted: intern approve to recall it)" if lesson.untrusted else ""
            print(f"{lesson.id}  {lesson.kind:13s} {store.name:7s} {lesson.title}{mark}")
        if not rows:
            print("no lessons")
    for error in errors:
        print(f"intern: skipped {error}", file=sys.stderr)
    return 1 if errors else 0


def cmd_show(args: argparse.Namespace) -> int:
    store, lesson = _find(args.id, args.store)
    if lesson is None:
        print(f"intern: no lesson {args.id}", file=sys.stderr)
        return 1
    if args.json:
        data = {"id": lesson.id, "store": store.name, "title": lesson.title, "kind": lesson.kind,
                "source": lesson.source, "scope": lesson.scope.to_dict(), "evidence": lesson.evidence,
                "created": lesson.created, "refreshed": lesson.refreshed, "exposures": lesson.exposures,
                "violations": lesson.violations, "notes": lesson.notes, "context": lesson.context, "did": lesson.did,
                "instead": lesson.instead, "why": lesson.why, "do": lesson.do, "dont": lesson.dont}
        print(json.dumps(data, ensure_ascii=False))
    else:
        sys.stdout.write(lesson.to_text())
    return 0


def cmd_rm(args: argparse.Namespace) -> int:
    store, lesson = _find(args.id, args.store)
    if lesson is None:
        print(f"intern: no lesson {args.id}", file=sys.stderr)
        return 1
    if not args.yes:
        if not sys.stdin.isatty():
            print("intern: refusing to delete without --yes (no terminal to confirm)", file=sys.stderr)
            return 2
        answer = input(f"Delete {lesson.id} ({lesson.title})? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("kept")
            return 1
    store.remove(args.id)
    print(f"removed {args.id}")
    return 0


def _stdin_json() -> dict:
    text = sys.stdin.read()
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise ValueError(f"stdin is not JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError("stdin must hold a JSON object")
    return data


def cmd_capture(args: argparse.Namespace) -> int:
    data = _stdin_json()
    if args.session:
        data["session"] = args.session
    settings = config.load()
    event = capture.capture(Store(config.global_home(), "global").events_path, args.gate, data,
                            settings["detect"]["languages"])
    print(json.dumps(event, ensure_ascii=False) if args.json else event["id"])
    return 0


def cmd_distill(args: argparse.Namespace) -> int:
    from . import distill  # not at the top: it loads the LLM runner, which no other command needs

    since = distill.parse_since(args.since)
    store = Store(config.global_home(), "global")
    try:
        report = distill.distill(store, config.load(), since=since, dry_run=args.dry_run)
    except distill.Busy as exc:
        print(f"intern: {exc}", file=sys.stderr)
        return 0
    if args.json:
        print(json.dumps(report.__dict__, ensure_ascii=False))
    else:
        verb = "would write" if args.dry_run else "wrote"
        print(f"{report.candidates} candidates: {verb} {len(report.lessons)} lessons, "
              f"{len(report.duplicates)} duplicates, {report.rejected} rejected, {report.invalid} invalid, "
              f"{report.pending} pending")
        if args.dry_run and report.prompt_tokens:
            print(f"LLM prompt size: about {report.prompt_tokens} tokens")
    if report.error:
        print(f"intern: distill failed, events kept for the next run: {report.error}", file=sys.stderr)
        return 1
    return 0


def cmd_recall(args: argparse.Namespace) -> int:
    data = _stdin_json()
    cwd = str(data.get("cwd") or Path.cwd())
    files = data.get("files") if isinstance(data.get("files"), list) else []
    query = retrieve.Query(prompt=str(data.get("prompt") or ""), cwd=cwd, tool=data.get("tool") or None,
                           tool_input=data.get("tool_input"), files=[str(f) for f in files],
                           project=capture.project_name(cwd))
    result = retrieve.recall(all_lessons(stores_for(Path(cwd))), query, config.load(), tool_only=args.tool_only)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False))
    else:
        if result.text:
            print(result.text)
        for lesson_id in result.suspect:
            print(f"intern: suspect {lesson_id}: a cited file or line is gone", file=sys.stderr)
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    from .entry import hook

    return hook(args.event)


def cmd_stats(args: argparse.Namespace) -> int:
    store = Store(config.global_home(), "global")
    gates: dict = {}
    for event in events.read(store.events_path):
        gates[event.get("gate")] = gates.get(event.get("gate"), 0) + 1
    outcomes: dict = {}
    for row in events.read(store.stats_path):
        if row.get("type") == "distill":
            per_gate = outcomes.setdefault(row.get("gate"), {})
            per_gate[row.get("outcome")] = per_gate.get(row.get("outcome"), 0) + 1
    corrections = outcomes.get("user-correction", {})
    decided = sum(corrections.values())
    rate = round(corrections.get("rejected", 0) / decided, 3) if decided else None
    lessons = all_lessons(_stores())
    by_store: dict = {}
    for name, lesson in lessons:
        by_store[name] = by_store.get(name, 0) + 1
    data = {"events": gates, "distill": outcomes, "false_positive_rate": rate,
            "lessons": {"total": len(lessons), "by_store": by_store,
                        "untrusted": sum(1 for _, l in lessons if l.untrusted)}}
    if args.json:
        print(json.dumps(data, ensure_ascii=False))
        return 0
    print("events: " + (", ".join(f"{g} {n}" for g, n in sorted(gates.items(), key=lambda i: str(i[0]))) or "none"))
    for gate, counts in sorted(outcomes.items(), key=lambda i: str(i[0])):
        print(f"distill {gate}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if rate is not None:
        print(f"correction false positive rate: {rate:.0%} of {decided} candidates")
    print(f"lessons: {len(lessons)} ({', '.join(f'{k} {v}' for k, v in sorted(by_store.items())) or 'none'}), "
          f"untrusted {data['lessons']['untrusted']}")
    return 0


def cmd_trust(args: argparse.Namespace) -> int:
    root = config.find_root(Path(args.path).expanduser() if args.path else Path.cwd())
    if root is None:
        print("intern: trust needs a git repository", file=sys.stderr)
        return 2
    added = trust.add(config.global_home(), root)
    print(f"{'trusted' if added else 'already trusted'}: {root}")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    store, lesson = _find(args.id, args.store)
    if lesson is None:
        print(f"intern: no lesson {args.id}", file=sys.stderr)
        return 1
    if not lesson.untrusted:
        print(f"{lesson.id} is already trusted")
        return 0
    lesson.untrusted = False
    store.save(lesson)
    print(f"approved {lesson.id}: it will be recalled when it applies")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="intern", description="Lessons a coding agent learns from its mistakes.")
    parser.add_argument("--version", action="version", version=f"intern {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="record a lesson by hand")
    add.add_argument("title", help="one line: the rule in plain words")
    add.add_argument("--context", help="when this applies")
    add.add_argument("--did", help="what the agent did")
    add.add_argument("--instead", help="what it should do")
    add.add_argument("--why", help="why")
    add.add_argument("--do", help="a good example")
    add.add_argument("--dont", help="a bad example")
    add.add_argument("--tool", action="append", help="tool scope, e.g. Bash (repeatable or comma separated)")
    add.add_argument("--path", action="append", help="path glob scope, e.g. 'src/**/*.ts'")
    add.add_argument("--intent", action="append", help="intent tag, e.g. deploy, ui, migration")
    add.add_argument("--project", action="store_true", help="store in this repository's .intern/ (local only)")
    add.add_argument("--json", action="store_true")
    add.set_defaults(func=cmd_add)

    lst = sub.add_parser("list", help="list lessons from the global and project stores")
    lst.add_argument("--kind", choices=KINDS)
    lst.add_argument("--json", action="store_true")
    lst.set_defaults(func=cmd_list)

    show = sub.add_parser("show", help="print one lesson")
    show.add_argument("id")
    show.add_argument("--store", choices=("global", "project"))
    show.add_argument("--json", action="store_true")
    show.set_defaults(func=cmd_show)

    rm = sub.add_parser("rm", help="delete a lesson (the event log keeps a record)")
    rm.add_argument("id")
    rm.add_argument("--store", choices=("global", "project"))
    rm.add_argument("--yes", action="store_true", help="do not ask")
    rm.set_defaults(func=cmd_rm)

    cap = sub.add_parser("capture", help="record an event from stdin JSON (hooks, the agent, scripts)")
    cap.add_argument("--gate", required=True, choices=capture.CAPTURE_GATES)
    cap.add_argument("--session", help="Claude Code session id (default: $CLAUDE_CODE_SESSION_ID)")
    cap.add_argument("--json", action="store_true", help="print the stored event")
    cap.set_defaults(func=cmd_capture)

    dis = sub.add_parser("distill", help="turn new events into lessons (calls the configured LLM command)")
    dis.add_argument("--since", help="only events newer than this, e.g. 7d, 12h, 2w")
    dis.add_argument("--dry-run", action="store_true", help="show what would happen; no LLM call, no writes")
    dis.add_argument("--json", action="store_true")
    dis.set_defaults(func=cmd_distill)

    rec = sub.add_parser("recall", help="lessons for stdin JSON {prompt, cwd, tool, tool_input, files}")
    rec.add_argument("--tool-only", action="store_true", help="only lessons scoped to the given tool")
    rec.add_argument("--json", action="store_true")
    rec.set_defaults(func=cmd_recall)

    hk = sub.add_parser("hook", help="Claude Code hook entry point (reads the hook JSON on stdin)")
    hk.add_argument("event", choices=HOOK_EVENTS)
    hk.set_defaults(func=cmd_hook)

    tr = sub.add_parser("trust", help="recall lessons from this repository's .intern/ (you vouch for them)")
    tr.add_argument("path", nargs="?", help="a folder inside the repository (default: here)")
    tr.set_defaults(func=cmd_trust)

    ap = sub.add_parser("approve", help="mark an untrusted lesson as yours, so it can be recalled")
    ap.add_argument("id")
    ap.add_argument("--store", choices=("global", "project"))
    ap.set_defaults(func=cmd_approve)

    st = sub.add_parser("stats", help="event counts, distill outcomes, false positive rate, lessons")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=cmd_stats)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ValueError as exc:
        print(f"intern: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
