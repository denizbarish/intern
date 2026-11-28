"""A store is one intern folder: lessons and the event log. There are two, global and per project."""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from . import events
from .lesson import Lesson, new_id, valid_id


@dataclass
class Store:
    home: Path
    name: str  # "global" or "project"

    @property
    def lessons_dir(self) -> Path:
        return self.home / "lessons"

    @property
    def events_path(self) -> Path:
        return self.home / "events.jsonl"

    def _path(self, lesson_id: str) -> Path:
        if not valid_id(lesson_id):
            raise ValueError(f"invalid lesson id: {lesson_id}")
        return self.lessons_dir / f"{lesson_id}.md"

    def has(self, lesson_id: str) -> bool:
        return self._path(lesson_id).exists()

    def save(self, lesson: Lesson) -> Path:
        path = self._path(lesson.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write to a temp file and rename: a crash never leaves half a lesson behind.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(lesson.to_text())
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return path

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
        events.append(self.events_path, "removed", lesson=lesson_id)
        return True
