"""Typed development tasks and a permissive Markdown loader."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class AcceptanceCriterion:
    """Canonical task criterion with its stable, generated identifier."""

    id: str
    text: str


@dataclass(frozen=True, slots=True)
class DevelopmentTask:
    """Work requested from a development agent."""

    identifier: str
    title: str
    description: str
    acceptance_criteria: tuple[str, ...]
    constraints: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.identifier.strip():
            raise ValueError("task identifier must not be empty")
        if not self.title.strip():
            raise ValueError("task title must not be empty")
        if not self.description.strip():
            raise ValueError("task description must not be empty")
        if not self.acceptance_criteria:
            raise ValueError("task must include at least one acceptance criterion")

    @property
    def identified_acceptance_criteria(self) -> tuple[AcceptanceCriterion, ...]:
        """Return deterministic IDs without requiring a TASK.md format change."""
        return tuple(AcceptanceCriterion(f"AC-{index:03d}", text)
                     for index, text in enumerate(self.acceptance_criteria, start=1))


_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_FIELD = re.compile(r"^(?:identifiant|id)\s*:\s*(.+?)\s*$", re.IGNORECASE)
_BULLET = re.compile(r"^\s*(?:[-*+] |\d+[.)] )(.+?)\s*$")


def load_task(path: Path | str) -> DevelopmentTask:
    """Load a task from readable Markdown without requiring front matter.

    The first heading is its title.  ``Identifiant:`` is optional; the file stem
    is used otherwise.  Sections named "Critères d'acceptation" (or their
    English equivalent) and "Contraintes" are recognised, but ordinary prose
    remains valid Markdown and is kept as the description.
    """
    task_path = Path(path)
    try:
        text = task_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"unable to read task file: {task_path}") from exc
    if not text.strip():
        raise ValueError("task file must not be empty")

    identifier = task_path.stem
    title: str | None = None
    sections: dict[str, list[str]] = {"description": [], "acceptance": [], "constraints": []}
    current = "description"
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        field = _FIELD.match(line)
        if field:
            identifier = field.group(1).strip()
            continue
        heading = _HEADING.match(line)
        if heading:
            label = heading.group(1).strip().lower()
            if title is None:
                title = heading.group(1).strip()
                continue
            if "accept" in label or "critère" in label or "criteres" in label:
                current = "acceptance"
            elif "contrainte" in label or "constraint" in label:
                current = "constraints"
            else:
                current = "description"
            continue
        sections[current].append(line)

    if title is None:
        raise ValueError("task Markdown must start with a heading title")
    description = "\n".join(sections["description"]).strip()
    criteria = _items(sections["acceptance"])
    constraints = _items(sections["constraints"])
    return DevelopmentTask(identifier, title, description, criteria, constraints)


def _items(lines: list[str]) -> tuple[str, ...]:
    items: list[str] = []
    prose: list[str] = []
    for line in lines:
        match = _BULLET.match(line)
        if match:
            items.append(match.group(1))
        elif line.strip():
            prose.append(line.strip())
    if prose:
        items.append(" ".join(prose))
    return tuple(items)
