"""Error types and the issue-collection model.

Design rule for this project: a bad brief or bad media should produce a
*complete* list of everything wrong, not fail on the first problem. So parsing
and validation collect `Issue` objects and the caller decides when to stop.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Level = Literal["error", "warning", "info"]


class ClipperError(Exception):
    """Base class for all clipper failures."""


class BriefError(ClipperError):
    """brief.md is missing, malformed, or missing required fields."""


class MediaError(ClipperError):
    """Source footage is missing, unreadable, or ffmpeg/ffprobe is unavailable."""


class DependencyError(ClipperError):
    """A required external tool or package is not available."""


@dataclass
class Issue:
    """One problem found while parsing or validating a campaign."""

    level: Level
    field: str
    message: str
    hint: str = ""

    def format(self) -> str:
        marker = {"error": "[x]", "warning": "[!]", "info": "[i]"}[self.level]
        line = f"  {marker} {self.field}: {self.message}"
        if self.hint:
            line += f"\n        -> {self.hint}"
        return line


@dataclass
class IssueList:
    """Accumulator with convenience predicates."""

    items: list[Issue] = field(default_factory=list)

    def error(self, field_: str, message: str, hint: str = "") -> None:
        self.items.append(Issue("error", field_, message, hint))

    def warn(self, field_: str, message: str, hint: str = "") -> None:
        self.items.append(Issue("warning", field_, message, hint))

    def info(self, field_: str, message: str, hint: str = "") -> None:
        self.items.append(Issue("info", field_, message, hint))

    def extend(self, other: "IssueList") -> None:
        self.items.extend(other.items)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.items if i.level == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.items if i.level == "warning"]

    @property
    def has_errors(self) -> bool:
        return bool(self.errors)

    def __bool__(self) -> bool:
        return bool(self.items)

    def __iter__(self):
        return iter(self.items)

    def __len__(self) -> int:
        return len(self.items)

    def format(self) -> str:
        return "\n".join(i.format() for i in self.items)
