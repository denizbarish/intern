"""intern command line. Stage 0: add, list, show, rm."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from . import __version__, config, events
from .lesson import KINDS, Lesson, Scope, new_id
from .redact import redact
from .store import Store

GITIGNORE_HINT = "Project lessons are local. Add this line to .gitignore: .intern/"


def _stores(cwd: Optional[Path] = None) -> list:
    stores = [Store(config.global_home(), "global")]
    project = config.project_home(cwd)
    if project is not None and project.exists():
        stores.append(Store(project, "project"))
    return stores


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
        store = Store(home, "project")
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
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    rows, errors = [], []
    for store in _stores():
        for lesson, error in store.all():
            if error:
                errors.append(f"{store.name}: {error}")
            elif args.kind is None or lesson.kind == args.kind:
                rows.append((store.name, lesson))
    if args.json:
        print(json.dumps([{"id": l.id, "store": s, "kind": l.kind, "title": l.title, "scope": l.scope.to_dict(),
                           "exposures": l.exposures, "violations": l.violations} for s, l in rows],
                         ensure_ascii=False))
    else:
        for store_name, lesson in rows:
            print(f"{lesson.id}  {lesson.kind:13s} {store_name:7s} {lesson.title}")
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
