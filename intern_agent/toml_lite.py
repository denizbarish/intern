"""Read ``config.toml`` on every supported Python.

Python 3.11+ ships ``tomllib``. On 3.9 and 3.10 this module reads the small subset intern's config uses:
``[section]`` and ``[a.b]`` tables, ``key = value`` with basic and literal strings, integers, floats,
booleans and arrays of those (one line or several), and ``#`` comments outside strings. Anything else is
an error with a line number, never a silent guess.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

try:  # pragma: no cover - which branch runs depends on the interpreter
    import tomllib as _tomllib
except ImportError:  # Python 3.9, 3.10
    _tomllib = None


class TomlError(ValueError):
    pass


_KEY = re.compile(r"[A-Za-z0-9_-]+")
_INT = re.compile(r"[+-]?(?:0|[1-9](?:_?\d)*)")
_FLOAT = re.compile(r"[+-]?(?:0|[1-9](?:_?\d)*)(?:\.\d(?:_?\d)*)?(?:[eE][+-]?\d+)?")
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


def loads(text: str) -> Dict[str, Any]:
    if _tomllib is not None:
        try:
            return _tomllib.loads(text)
        except _tomllib.TOMLDecodeError as exc:
            raise TomlError(str(exc)) from None
    return _Parser(text).parse()


class _Parser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.line = 1

    def error(self, message: str) -> TomlError:
        return TomlError(f"line {self.line}: {message}")

    def peek(self) -> str:
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def advance(self, count: int = 1) -> None:
        self.line += self.text.count("\n", self.pos, self.pos + count)
        self.pos += count

    def skip_space(self, newlines: bool = False) -> None:
        while self.pos < len(self.text):
            char = self.text[self.pos]
            if char in " \t\r" or (newlines and char == "\n"):
                self.advance()
            elif char == "#":
                end = self.text.find("\n", self.pos)
                self.advance((len(self.text) if end < 0 else end) - self.pos)
            else:
                return

    def end_of_line(self) -> None:
        self.skip_space()
        if self.peek() not in ("", "\n"):
            raise self.error(f"unexpected {self.peek()!r}")

    def parse(self) -> Dict[str, Any]:
        root: Dict[str, Any] = {}
        table = root
        while True:
            self.skip_space(newlines=True)
            if not self.peek():
                return root
            if self.peek() == "[":
                self.advance()
                if self.peek() == "[":
                    raise self.error("arrays of tables are not supported")
                path = self.dotted_key()
                if self.peek() != "]":
                    raise self.error("expected ]")
                self.advance()
                self.end_of_line()
                table = root
                for part in path:
                    table = table.setdefault(part, {})
                    if not isinstance(table, dict):
                        raise self.error(f"{'.'.join(path)} is not a table")
                continue
            path = self.dotted_key()
            if self.peek() != "=":
                raise self.error("expected =")
            self.advance()
            self.skip_space()
            value = self.value()
            self.end_of_line()
            target = table
            for part in path[:-1]:
                target = target.setdefault(part, {})
            if path[-1] in target:
                raise self.error(f"duplicate key {path[-1]!r}")
            target[path[-1]] = value

    def dotted_key(self) -> List[str]:
        parts = []
        while True:
            self.skip_space()
            if self.peek() in ('"', "'"):
                parts.append(self.string())
            else:
                match = _KEY.match(self.text, self.pos)
                if not match:
                    raise self.error("expected a key")
                parts.append(match.group(0))
                self.advance(match.end() - self.pos)
            self.skip_space()
            if self.peek() != ".":
                return parts
            self.advance()

    def value(self) -> Any:
        char = self.peek()
        if char in ('"', "'"):
            return self.string()
        if char == "[":
            return self.array()
        for word, result in (("true", True), ("false", False)):
            if self.text.startswith(word, self.pos):
                self.advance(len(word))
                return result
        match = _FLOAT.match(self.text, self.pos)
        if match and match.group(0):
            raw = match.group(0)
            self.advance(len(raw))
            return int(raw.replace("_", "")) if _INT.fullmatch(raw) else float(raw.replace("_", ""))
        raise self.error("unsupported value")

    def array(self) -> List[Any]:
        self.advance()  # [
        items: List[Any] = []
        while True:
            self.skip_space(newlines=True)
            if self.peek() == "]":
                self.advance()
                return items
            items.append(self.value())
            self.skip_space(newlines=True)
            if self.peek() == ",":
                self.advance()
            elif self.peek() != "]":
                raise self.error("expected , or ]")

    def string(self) -> str:
        quote = self.peek()
        if self.text.startswith(quote * 3, self.pos):
            raise self.error("multi-line strings are not supported")
        self.advance()
        out: List[str] = []
        while True:
            char = self.peek()
            if char in ("", "\n"):
                raise self.error("unterminated string")
            self.advance()
            if char == quote:
                return "".join(out)
            if char == "\\" and quote == '"':
                out.append(self.escape())
            else:
                out.append(char)

    def escape(self) -> str:
        char = self.peek()
        self.advance()
        if char in _ESCAPES:
            return _ESCAPES[char]
        if char in ("u", "U"):
            size = 4 if char == "u" else 8
            digits = self.text[self.pos:self.pos + size]
            if len(digits) != size or not re.fullmatch(r"[0-9A-Fa-f]+", digits):
                raise self.error("bad unicode escape")
            self.advance(size)
            return chr(int(digits, 16))
        raise self.error(f"bad escape \\{char}")

