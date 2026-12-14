"""Deterministic allow-list of technical validation profiles.

Project TOML profiles select local project settings. They do not define test
commands. This module owns the separate, code-defined allow-list of technical
validation profiles used by the TestRunner and orchestrators.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True, slots=True)
class TechnicalProfile:
    """Immutable contract for a DevLoop-owned validation preset."""

    identifier: str
    technology: str
    command_template: tuple[str, ...]
    container_entrypoint: str | None
    container_command: tuple[str, ...]
    environment_requirements: tuple[str, ...]
    backends: frozenset[str]
    protected_test_roots: tuple[str, ...]
    evidence_kind: str

    def __post_init__(self) -> None:
        if (not self.identifier or not self.technology or not self.command_template or
                not self.backends or not self.evidence_kind):
            raise ValueError("technical profile is incomplete")
        if self.command_template.count("{python}") > 1:
            raise ValueError("technical profile command template is invalid")
        if any(backend not in {"local", "docker"} for backend in self.backends):
            raise ValueError("technical profile has an unsupported backend")
        if "docker" in self.backends and (not self.container_entrypoint or not self.container_command):
            raise ValueError("Docker technical profile command is incomplete")
        if any(not root or root.startswith("/") or ".." in root.split("/") for root in self.protected_test_roots):
            raise ValueError("technical profile has an invalid protected test root")

    def command(self, python_executable: str) -> tuple[str, ...]:
        """Return the fixed command; no user or agent text is interpolated."""
        return tuple(python_executable if value == "{python}" else value for value in self.command_template)


class TechnicalProfileRegistry:
    """Small immutable registry whose resolution is deterministic and fail-closed."""

    def __init__(self, profiles: Iterable[TechnicalProfile]) -> None:
        values = tuple(profiles)
        registered = {profile.identifier: profile for profile in values}
        if len(values) != len(registered):
            raise ValueError("technical profile identifiers must be unique")
        self._profiles = registered

    def resolve(self, identifier: str) -> TechnicalProfile:
        try:
            return self._profiles[identifier]
        except KeyError as exc:
            raise ValueError(f"unsupported test preset: {identifier}") from exc

    def identifiers(self) -> tuple[str, ...]:
        return tuple(sorted(self._profiles))


PYTHON_UNITTEST_PROFILE = TechnicalProfile(
    identifier="python-unittest",
    technology="python",
    command_template=("{python}", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"),
    container_entrypoint="python",
    container_command=("-B", "-m", "unittest", "discover", "-s", "tests", "-v"),
    environment_requirements=("python",),
    backends=frozenset({"local", "docker"}),
    protected_test_roots=("tests",),
    evidence_kind="unittest-text",
)

TECHNICAL_PROFILES = TechnicalProfileRegistry((PYTHON_UNITTEST_PROFILE,))
