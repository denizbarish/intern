"""intern command line: lessons (add, list, show, rm), capture, distill, recall, hook, stats, rules
(promote, rules, approve-rule, reject, disable-rule, guard), retire, restore, report, export, doctor,
import-review, eval, import, config.

Commands that grant trust or change what is enforced (approve, trust, approve-rule, reject, disable-rule,
config)
ask a person on /dev/tty to type the id and refuse inside an agent session (agentenv.py); they record the
new state in integrity.json. Commands that write lessons or rules hold the store lock (lock.py)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from . import __version__, agentenv, capture, config, events, retrieve, trust
from .adapters import AGENTS
from .entry import HOOK_EVENTS
from .lesson import KINDS, Lesson, Scope, new_id
from .redact import redact
from .store import Store, all_lessons, stores_for


UNTRUSTED_HINT = ("This repository's .intern/ was not created by intern on this machine, so its lessons are not "
                  "recalled. Run `intern trust` here if you trust them.")
GITIGNORE_HINT = "Project lessons are local. Add this line to .gitignore: .intern/"
AGENT_HINT = ("Written from inside an agent session, so it is stored as untrusted and not recalled. "
              "Run `intern approve {id}` in your own terminal to keep it.")


def _person(what: str, question: str, token: str) -> Optional[int]:
    """None when a person typed ``token`` on /dev/tty, else the exit code (2). There is no --yes: a flag
    is something an agent can pass. See agentenv.py for why this is a speed bump, not a boundary."""
    ok, why = agentenv.person_confirms(question, token)
    if ok:
        return None
    print(f"intern: {what}: {why}", file=sys.stderr)
    return 2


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
                          project=root.name if root else None, provenance={"agent": agentenv.in_agent()})
    agent = agentenv.in_agent()
    lesson = Lesson(id=_unused_id(), title=redact(args.title), scope=scope, evidence=[{"event": event["id"]}],
                    untrusted=agent, context=redact(args.context or ""), did=redact(args.did or ""),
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
    if agent:
        print(AGENT_HINT.format(id=lesson.id), file=sys.stderr)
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
    """A lesson with an open rule is removed only after a person confirms on /dev/tty (``--yes`` does
    not count: removing it turns the guard rule off). Confirmation comes first, then the deletion."""
    from . import lifecycle

    store, lesson = _find(args.id, args.store)
    if lesson is None:
        print(f"intern: no lesson {args.id}", file=sys.stderr)
        return 1
    book = _book()
    if lifecycle.open_rules(book, args.id):
        try:
            closed = lifecycle.close_rules_for(book, args.id)
        except lifecycle.NotConfirmed as exc:
            print(f"intern: rm: {exc}; nothing was removed", file=sys.stderr)
            return 2
    else:
        closed = []
        if not args.yes:
            if not sys.stdin.isatty():
                print("intern: refusing to delete without --yes (no terminal to confirm)", file=sys.stderr)
                return 2
            answer = input(f"Delete {lesson.id} ({lesson.title})? [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                print("kept")
                return 1
    store.remove(args.id)
    print(f"removed {args.id}" + (f"; turned off its rules {', '.join(r.id for r in closed)}" if closed else ""))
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
        if report.proposed:
            print(f"proposed rules: {', '.join(report.proposed)} (see `intern rules`; you approve or reject them)")
        if report.retired:
            print(f"retired: {', '.join(report.retired)} (`intern restore <id>` brings one back)")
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
    from . import integrity

    held = integrity.withheld(config.global_home())
    lessons = [(name, lesson) for name, lesson in all_lessons(stores_for(Path(cwd))) if lesson.id not in held]
    result = retrieve.recall(lessons, query, config.load(), tool_only=args.tool_only)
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

    return hook(args.event, args.agent)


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
    refused = _person("trust", f"Recall the lessons in {root}/.intern?", root.name)
    if refused is not None:
        return refused
    added = trust.add(config.global_home(), root)
    print(f"{'trusted' if added else 'already trusted'}: {root}")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    store, lesson = _find(args.id, args.store)
    if lesson is None:
        print(f"intern: no lesson {args.id}", file=sys.stderr)
        return 1
    from . import integrity

    if not lesson.untrusted and lesson.id not in integrity.withheld(config.global_home()):
        print(f"{lesson.id} is already trusted")
        return 0
    refused = _person("approve", f"Recall {lesson.id} ({lesson.title})?", lesson.id)
    if refused is not None:
        return refused
    lesson = store.get(lesson.id) or lesson
    lesson.untrusted = False
    store.save(lesson)
    integrity.record(config.global_home(), approved=[lesson.id])
    print(f"approved {lesson.id}: it will be recalled when it applies")
    return 0


# ---- rules, retirement, report, export (stage 2) ----------------------------------------------------
def _book():
    from .rules import RuleBook

    return RuleBook(config.global_home())


def _stats_path() -> Path:
    return Store(config.global_home(), "global").stats_path


def _rule(rule_id: str):
    rule = _book().get(rule_id)
    if rule is None:
        print(f"intern: no rule {rule_id}", file=sys.stderr)
    return rule


def cmd_promote(args: argparse.Namespace) -> int:
    from . import lifecycle
    from .rules import validate_draft

    store, lesson = _find(args.id, args.store)
    if lesson is None:
        print(f"intern: no lesson {args.id}", file=sys.stderr)
        return 1
    if lesson.untrusted or not store.trusted:
        print(f"intern: {lesson.id} is untrusted; run `intern approve {lesson.id}` first", file=sys.stderr)
        return 2
    book = _book()
    open_rules = [r for r in book.for_lesson(lesson.id) if r.status in ("proposed", "active")]
    if open_rules:
        print(f"intern: {lesson.id} already has rule {open_rules[0].id} ({open_rules[0].status})", file=sys.stderr)
        return 1
    kind = args.kind or ("hook-check" if args.pattern else "instruction")
    draft = validate_draft({"kind": kind, "tool": args.tool, "pattern": args.pattern, "unless": args.unless,
                            "decision": args.decision, "message": args.message or lesson.title,
                            "text": args.text or (lesson.title if kind != "hook-check" else "")})
    if draft.get("warning"):
        print(f"intern: warning: {draft.pop('warning')}", file=sys.stderr)
    rule = lifecycle.propose(book, store, lesson, draft, "manual")
    print(f"proposed {rule.id} for {lesson.id}: {rule.summary()}")
    print(f"Approve it in your own terminal: intern approve-rule {rule.id}")
    return 0


def cmd_rules(args: argparse.Namespace) -> int:
    from . import counters

    rules = [r for r in _book().all() if args.all or r.status in ("proposed", "active")]
    hits = counters.rule_hits(_stats_path())
    if args.json:
        print(json.dumps([dict(r.__dict__, hits=hits.get(r.id, 0)) for r in rules], ensure_ascii=False))
        return 0
    for rule in rules:
        print(f"{rule.id}  {rule.status:9s} {rule.kind:11s} {rule.lesson}  {rule.summary()}  hits {hits.get(rule.id, 0)}")
    if not rules:
        print("no rules")
    if any(r.status == "proposed" for r in rules):
        print("Approve or reject in your own terminal: intern approve-rule <id> | intern reject <id>",
              file=sys.stderr)
    return 0


def _change_rule(args: argparse.Namespace, status: str, verb: str) -> int:
    from . import lifecycle

    rule = _rule(args.id)
    if rule is None:
        return 1
    refused = _person(f"{verb} a rule", f"{verb.capitalize()} {rule.id}: {rule.summary()}", rule.id)
    if refused is not None:
        return refused
    lifecycle.set_status(_book(), _stores(), rule, status)
    print(f"{status} {rule.id} (lesson {rule.lesson})")
    return 0


def cmd_approve_rule(args: argparse.Namespace) -> int:
    return _change_rule(args, "active", "approve")


def cmd_reject(args: argparse.Namespace) -> int:
    return _change_rule(args, "rejected", "reject")


def cmd_disable_rule(args: argparse.Namespace) -> int:
    return _change_rule(args, "disabled", "disable")


def cmd_guard(args: argparse.Namespace) -> int:
    from . import guard

    rule = _rule(args.test)
    if rule is None:
        return 1
    if rule.kind != "hook-check":
        print(f"{rule.id} is a {rule.kind} rule; only hook-check rules are checked by guard")
        return 1
    entry = rule.cache_entry()
    tool = args.tool or (rule.tool if rule.tool != "*" else "Bash")
    tool_input = {"command": args.text} if guard.shell_tool(tool) else {"file_path": args.text}
    if guard.matches(entry, tool, tool_input):
        print(f"{rule.decision}: {guard.reason(entry)}" + ("" if rule.runs else f" (rule is {rule.status})"))
        return 0
    plain = guard.matches(dict(entry, unless=""), tool, tool_input)
    print("unless matched" if rule.unless and plain else "no match")
    return 1


def cmd_retire(args: argparse.Namespace) -> int:
    from . import counters, lifecycle

    days = int(config.load()["retire"]["days"])
    done = lifecycle.retire(_stores(), counters.tally(_stats_path()), days, dry_run=args.dry_run)
    verb = "would retire" if args.dry_run else "retired"
    for store, lesson in done:
        print(f"{verb} {lesson.id}  {store.name}  {lesson.title}")
    if not done:
        print(f"nothing to retire (soft lessons shown at least once and unbroken for {days} days)")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    from . import lifecycle

    found = lifecycle.restore(_stores(), args.id)
    if found is None:
        print(f"intern: no archived lesson {args.id}", file=sys.stderr)
        return 1
    print(f"restored {args.id} to {found[0].name}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from . import lifecycle, report
    from .distill import parse_since

    data = report.build(_stores(), _book(), _stats_path(), lifecycle.since_cutoff(parse_since(args.since)))
    if args.json:
        print(json.dumps(data, ensure_ascii=False))
    else:
        sys.stdout.write(report.render(data, markdown=args.markdown))
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from . import counters, export

    if not (args.agents_md or args.format):
        print("intern: export needs --agents-md or --format agents|claude|cursor", file=sys.stderr)
        return 2
    fmt = args.format or "agents"
    project = None
    if args.project:
        root = config.find_root(Path.cwd())
        if root is None:
            raise ValueError("--project needs to run inside a repository")
        project = root.name
    text = export.block(stores_for(Path.cwd()), _book(), counters.tally(_stats_path()), project)
    preamble = export.CURSOR_FRONTMATTER if fmt == "cursor" else ""
    if not args.write:
        sys.stdout.write(preamble + text)
        return 0
    target = Path(args.write).expanduser()
    if fmt == "cursor" and target.suffix != ".mdc":
        raise ValueError("Cursor reads project rules only from .mdc files, e.g. .cursor/rules/intern.mdc")
    if fmt == "cursor":
        target.parent.mkdir(parents=True, exist_ok=True)
    changed = export.write(target, text, preamble)
    print(f"{'updated' if changed else 'unchanged'}: {args.write}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from . import doctor

    problems, notes, add = doctor.check(Path.cwd())
    if args.json:
        print(json.dumps({"problems": problems, "notes": notes, "add": add}, ensure_ascii=False))
    else:
        sys.stdout.write(doctor.render(problems, notes, add, Path.cwd()))
    return 1 if problems else 0


# ---- review findings, eval, import (stage 3) --------------------------------------------------------
def cmd_import_review(args: argparse.Namespace) -> int:
    from . import review

    try:
        text = sys.stdin.read() if args.file == "-" else Path(args.file).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{args.file}: {exc}") from None
    findings, skipped = review.parse(text)
    path = Store(config.global_home(), "global").events_path
    languages = config.load()["detect"]["languages"]
    seen = review.recorded_keys(path)
    fresh, duplicates = [], 0
    for finding in findings:
        key = review.key(finding)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        fresh.append(finding)
    findings = fresh
    ids = []
    for finding in findings:
        if not args.dry_run:
            ids.append(capture.capture(path, "review-finding", dict(finding, reviewer=args.reviewer), languages)["id"])
    if args.json:
        print(json.dumps({"findings": findings, "events": ids, "skipped": skipped, "duplicates": duplicates},
                         ensure_ascii=False))
    else:
        if duplicates:
            print(f"{duplicates} findings already recorded, left out")
        for finding in findings:
            where = (finding.get("file") or "-") + (f":{finding['line']}" if finding.get("line") else "")
            print(f"{'would record' if args.dry_run else 'recorded'} {finding['severity']:8s} {where}  "
                  f"{finding['finding'][:80]}")
        print(f"{len(findings)} findings, {skipped} lines with | skipped")
    return 0 if findings or duplicates or not skipped else 1


def _confirm_spend(calls: int, budget: float) -> Optional[int]:
    if not sys.stdin.isatty():
        print(f"intern: eval makes up to {calls} paid model calls (budget ${budget:g}); pass --yes to run it",
              file=sys.stderr)
        return 2
    answer = input(f"Make up to {calls} paid model calls (budget ${budget:g})? [y/N] ")
    return None if answer.strip().lower() in ("y", "yes") else 1


def cmd_eval(args: argparse.Namespace) -> int:
    from . import evaluate

    store, lesson = _find(args.id, args.store)
    if lesson is None:
        print(f"intern: no lesson {args.id}", file=sys.stderr)
        return 1
    settings = config.load()
    wanted = args.cases if args.cases is not None else int(settings["eval"]["cases"])
    if wanted < 1:
        raise ValueError("--cases must be at least 1")
    budget = args.budget_usd if args.budget_usd is not None else float(settings["eval"]["budget_usd"])
    cases = evaluate.build_cases(lesson, Store(config.global_home(), "global").events_path, wanted)
    if store.home != config.global_home() and not cases:
        cases = evaluate.build_cases(lesson, store.events_path, wanted)
    if not cases:
        print(f"intern: {lesson.id} has no evidence event to replay and no context and did to build a case from",
              file=sys.stderr)
        return 1
    calls = len(cases) * evaluate.CALLS_PER_CASE
    if args.dry_run:
        payload = {"lesson": lesson.id, "cases": len(cases), "calls": calls, "budget_usd": budget}
        print(json.dumps(payload) if args.json else
              f"eval {lesson.id}: {len(cases)} cases, {calls} model calls (no call made), budget ${budget:g}")
        return 0
    if agentenv.in_agent():
        # An agent must not spend the user's money on its own say-so: --yes is ignored in agent sessions.
        ok, why = agentenv.person_confirms(
            f"intern eval {lesson.id} makes up to {calls} paid model calls (budget ${budget:g}).", lesson.id)
        if not ok:
            print(f"intern: {why}; run this yourself in a separate terminal", file=sys.stderr)
            return 2
    elif not args.yes:
        refused = _confirm_spend(calls, budget)
        if refused is not None:
            return refused
    result = evaluate.Runner(settings, budget, str(config.global_home())).run(lesson, cases, wanted).to_dict()
    evaluate.save(config.global_home(), result)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        sys.stdout.write(evaluate.render_result(result))
    return 0 if result["cases"] else 1


def cmd_import(args: argparse.Namespace) -> int:
    from . import migrate

    store = Store(config.global_home(), "global")
    titles = {migrate._norm(l.title): l.id for _, l in all_lessons(_stores())} if args.direct else None
    notes = migrate.plan(Path(args.from_markdown).expanduser(), store.events_path, titles)
    agent = agentenv.in_agent()
    done = []
    for note in notes:
        if note.skip:
            continue
        if args.dry_run:
            done.append((note, None))
            continue
        event = events.append(store.events_path, "manual", provenance={"agent": agent, "imported": True},
                              **migrate.event_fields(note, args.source))
        lesson_id = None
        if args.direct:
            lesson = Lesson(id=_unused_id(), title=redact(note.title), evidence=[{"event": event["id"]}],
                            source=["papercut" if args.source == "papercut" else "manual"], untrusted=agent,
                            context=redact(note.context), instead=redact(note.instead), why=redact(note.why))
            store.save(lesson)
            titles[migrate._norm(note.title)] = lesson.id  # type: ignore[index]
            lesson_id = lesson.id
        done.append((note, lesson_id))
    if args.json:
        print(json.dumps([{"file": str(n.path), "title": n.title, "skip": n.skip,
                           "lesson": next((lid for d, lid in done if d is n), None)} for n in notes], ensure_ascii=False))
    else:
        verb = "would import" if args.dry_run else "imported"
        for note, lesson_id in done:
            print(f"{verb} {note.path.name}: {note.title}" + (f" -> {lesson_id}" if lesson_id else ""))
        for note in notes:
            if note.skip:
                print(f"skipped {note.path.name}: {note.skip}")
        print(f"{len(done)} {verb}, {sum(1 for n in notes if n.skip)} skipped")
        if done and not args.direct and not args.dry_run:
            print("Run `intern distill` to turn them into lessons (an LLM call).")
        if done and agent and not args.dry_run:
            print("Imported from inside an agent session: the lessons stay untrusted until you run "
                  "`intern approve <id>` in your own terminal.", file=sys.stderr)
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    if args.key != "guard.ask":
        print(f"intern: unknown setting {args.key} (settable: guard.ask)", file=sys.stderr)
        return 1
    if args.value not in config.GUARD_ASK_VALUES:
        print(f"intern: guard.ask must be one of {', '.join(config.GUARD_ASK_VALUES)}", file=sys.stderr)
        return 1
    effect = ("ask rules let the call through without a question; built-in asks and deny stay"
              if args.value == "allow" else "the guard asks again")
    refused = _person("change a setting", f"Set guard.ask = {args.value}: {effect}", args.value)
    if refused is not None:
        return refused
    path = config.set_guard_ask(args.value)
    print(f"guard.ask = {args.value}  ({path})")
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
    rm.add_argument("--yes", action="store_true", help="do not ask (ignored when the lesson has a rule)")
    rm.set_defaults(func=cmd_rm)

    cap = sub.add_parser("capture", help="record an event from stdin JSON (hooks, the agent, scripts)")
    cap.add_argument("--gate", required=True, choices=capture.CAPTURE_GATES)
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

    hk = sub.add_parser("hook", help="hook entry point for an agent (reads the hook JSON on stdin)")
    hk.add_argument("event", choices=HOOK_EVENTS)
    hk.add_argument("--agent", choices=AGENTS, default="claude-code",
                    help="whose hook format to read and write (default claude-code)")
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

    pr = sub.add_parser("promote", help="propose a binding rule for a lesson (a person approves it)")
    pr.add_argument("id")
    pr.add_argument("--store", choices=("global", "project"))
    pr.add_argument("--kind", choices=("hook-check", "instruction", "lint", "test", "skill-patch"))
    pr.add_argument("--tool", default="Bash", help="tool the hook check applies to (default Bash, * for any)")
    pr.add_argument("--pattern", help="regex matched against the tool input (Bash command, file path and text)")
    pr.add_argument("--unless", help="regex that lets a matching call through")
    pr.add_argument("--decision", choices=("ask", "deny"), default="ask")
    pr.add_argument("--message", help="what the agent is told (default: the lesson title)")
    pr.add_argument("--text", help="the line for instruction, lint, test or skill-patch rules")
    pr.set_defaults(func=cmd_promote)

    rl = sub.add_parser("rules", help="list proposed and active rules")
    rl.add_argument("--all", action="store_true", help="also disabled and rejected rules")
    rl.add_argument("--json", action="store_true")
    rl.set_defaults(func=cmd_rules)

    for name, func, text in (("approve-rule", cmd_approve_rule, "turn a proposed rule on (you type its id)"),
                             ("reject", cmd_reject, "turn a rule proposal down; it is not proposed again"),
                             ("disable-rule", cmd_disable_rule, "turn an active rule off")):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("id")
        cmd.set_defaults(func=func)

    gd = sub.add_parser("guard", help="try a hook-check rule against a command or text")
    gd.add_argument("--test", required=True, metavar="RULE_ID")
    gd.add_argument("--tool", help="tool name to test as (default: the rule's tool)")
    gd.add_argument("text")
    gd.set_defaults(func=cmd_guard)

    rt = sub.add_parser("retire", help="archive soft lessons shown at least once and unbroken for retire.days")
    rt.add_argument("--dry-run", action="store_true")
    rt.set_defaults(func=cmd_retire)

    rs = sub.add_parser("restore", help="bring a lesson back from archive/")
    rs.add_argument("id")
    rs.set_defaults(func=cmd_restore)

    rp = sub.add_parser("report", help="exposures, violations, compliance and rule proposals per lesson")
    rp.add_argument("--since", help="only facts newer than this, e.g. 30d")
    rp.add_argument("--json", action="store_true")
    rp.add_argument("--markdown", action="store_true")
    rp.set_defaults(func=cmd_report)

    dr = sub.add_parser("doctor", help="check the Claude Code settings that protect intern, and intern's state")
    dr.add_argument("--json", action="store_true")
    dr.set_defaults(func=cmd_doctor)

    ir = sub.add_parser("import-review", help="record review findings from 'file:line | severity | finding | fix' lines")
    ir.add_argument("file", help="the reviewer's report, or - for stdin")
    ir.add_argument("--reviewer", default="review", help="who found them, e.g. code-reviewer or security")
    ir.add_argument("--dry-run", action="store_true")
    ir.add_argument("--json", action="store_true")
    ir.set_defaults(func=cmd_import_review)

    ev = sub.add_parser("eval", help="replay a lesson's mistakes with and without it; a blind judge scores them "
                                     "(paid model calls)")
    ev.add_argument("id")
    ev.add_argument("--store", choices=("global", "project"))
    ev.add_argument("--cases", type=int, help="how many evidence events to replay (default [eval] cases)")
    ev.add_argument("--budget-usd", type=float, help="stop once this much is spent (default [eval] budget_usd)")
    ev.add_argument("--dry-run", action="store_true", help="count cases and calls; call nothing")
    ev.add_argument("--yes", action="store_true", help="do not ask before the paid calls")
    ev.add_argument("--json", action="store_true")
    ev.set_defaults(func=cmd_eval)

    im = sub.add_parser("import", help="turn lessons you wrote in markdown (memory files, notes) into lessons")
    im.add_argument("--from-markdown", required=True, metavar="PATH", help="a .md file or a folder of them")
    im.add_argument("--source", choices=("papercut", "hatadan-ders", "memory"), default="memory")
    im.add_argument("--direct", action="store_true", help="map the fields as they are; no LLM at distill")
    im.add_argument("--dry-run", action="store_true", help="list what would be imported; write nothing")
    im.add_argument("--json", action="store_true")
    im.set_defaults(func=cmd_import)

    ex = sub.add_parser("export", help="a managed block of rules and lessons for AGENTS.md, CLAUDE.md or Cursor")
    ex.add_argument("--agents-md", action="store_true", help="the AGENTS.md block (same as --format agents)")
    ex.add_argument("--format", choices=("agents", "claude", "cursor"),
                    help="agents (AGENTS.md), claude (CLAUDE.md) or cursor (.cursor/rules/intern.mdc)")
    ex.add_argument("--project", action="store_true", help="only this repository's lessons and their rules")
    ex.add_argument("--write", metavar="PATH", help="put the block into this file, replacing an earlier one")
    ex.set_defaults(func=cmd_export)

    cfg = sub.add_parser("config", help="change a setting in config.toml (you type the value to confirm)")
    cfg_sub = cfg.add_subparsers(dest="action", required=True)
    cfg_set = cfg_sub.add_parser("set", help="set guard.ask to ask (default) or allow")
    cfg_set.add_argument("key", help="guard.ask")
    cfg_set.add_argument("value", help="ask | allow")
    cfg_set.set_defaults(func=cmd_config)
    return parser


WRITERS = {"add", "rm", "approve", "trust", "promote", "approve-rule", "reject", "disable-rule", "retire",
           "restore", "import", "config"}


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command in WRITERS and not getattr(args, "dry_run", False):
            from .lock import Busy, locked

            try:
                with locked(config.global_home(), wait=10.0):
                    return args.func(args)
            except Busy as exc:
                print(f"intern: {exc}", file=sys.stderr)
                return 1
        return args.func(args)
    except ValueError as exc:
        print(f"intern: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
