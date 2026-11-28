"""A store is one intern folder: lessons and the event log. There are two, global and per project."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from . import config, events, toolcache, trust
from .fsutil import atomic_write, max_mtime, private_dir
from .lesson import Lesson, new_id, valid_id


@dataclass
class Store:
    home: Path
    name: str  # "global" or "project"
    trusted: bool = True  # a project store whose root is not in trusted_projects.json is listed, never recalled

    @property
    def lessons_dir(self) -> Path:
        return self.home / "lessons"

    @property
    def events_path(self) -> Path:
        return self.home / "events.jsonl"

    @property
    def stats_path(self) -> Path:
        return self.home / "stats.jsonl"

    def _path(self, lesson_id: str) -> Path:
        if not valid_id(lesson_id):
            raise ValueError(f"invalid lesson id: {lesson_id}")
        return self.lessons_dir / f"{lesson_id}.md"

    def has(self, lesson_id: str) -> bool:
        return self._path(lesson_id).exists()

    def save(self, lesson: Lesson) -> Path:
        path = self._path(lesson.id)
        private_dir(self.home)
        private_dir(self.lessons_dir)
        if lesson.untrusted:
            # Kept outside the lesson file too: deleting "untrusted: true" from the file grants nothing.
            from . import integrity

            integrity.hold(config.global_home(), [lesson.id])
        atomic_write(path, lesson.to_text())
        self.refresh_tools_cache()
        return path

    def refresh_tools_cache(self) -> None:
        """Rewrite ``tools.cache`` (see toolcache.py) from the lessons on disk."""
        stamp = max_mtime(self.lessons_dir, ".md")  # before reading: a change during the read stays visible
        toolcache.write(self.home, [tool for lesson, _ in self.all() if lesson is not None and not lesson.untrusted
                                    for tool in lesson.scope.tools], stamp)

    def get(self, lesson_id: str) -> Optional[Lesson]:
        path = self._path(lesson_id)
        if not path.exists():
            return None
        lesson = Lesson.from_text(path.read_text(encoding="utf-8"))
        if lesson.id != lesson_id:
            # A copied file keeps its old id inside; trusting either name would act on the wrong lesson.
            raise ValueError(f"{path.name} holds id {lesson.id}; rename the file or fix its id")
        return lesson

    def all(self) -> Iterator[tuple[Optional[Lesson], Optional[str]]]:
        """Every lesson, with an error message instead of a lesson for files that do not parse."""
        if not self.lessons_dir.exists():
            return
        for path in sorted(self.lessons_dir.glob("L-*.md")):
            try:
                lesson = Lesson.from_text(path.read_text(encoding="utf-8"))
                if lesson.id != path.stem:
                    raise ValueError(f"holds id {lesson.id}")
                yield lesson, None
            except (ValueError, OSError) as exc:
                yield None, f"{path.name}: {exc}"

    def remove(self, lesson_id: str) -> bool:
        path = self._path(lesson_id)
        if not path.exists():
            return False
        path.unlink()
        self.refresh_tools_cache()
        events.append(self.events_path, "removed", lesson=lesson_id)
        return True


def stores_for(cwd: Optional[Path] = None, include_untrusted: bool = False) -> list:
    """The global store, plus the project store of ``cwd`` when that repository has one.

    A project store whose root is not trusted (see trust.py) is left out, or with ``include_untrusted``
    returned with ``trusted=False`` so `list`, `show` and `rm` can still reach it.
    """
    home = config.global_home()
    stores = [Store(home, "global")]
    root = config.find_root(cwd or Path.cwd())
    if root is not None and (root / ".intern").exists():
        trusted = trust.is_trusted(home, root)
        if trusted or include_untrusted:
            stores.append(Store(root / ".intern", "project", trusted))
    return stores


def all_lessons(stores: list) -> list:
    """(store name, lesson) for every lesson that parses; broken files are skipped here, `list` reports them."""
    return [(store.name, lesson) for store in stores if store.trusted
            for lesson, error in store.all() if lesson is not None]
