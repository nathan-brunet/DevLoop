"""Deterministic allow-list of technical validation profiles.

Project TOML profiles select local project settings. They do not define test
commands. This module owns the separate, code-defined allow-list of technical
validation profiles used by the TestRunner and orchestrators.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Iterable, Mapping
from .validation_evidence import (LaravelPhpunitResultInterpreter, ReactViteBuildResultInterpreter, UnittestResultInterpreter,
                                  ValidationResultInterpreter, WebStaticResultInterpreter)
from .validation_execution import LocalValidationExecutor
from .web_static_validator import WebStaticValidator
from .web_static_validator import WEB_STATIC_VALIDATOR_CONTRACT
from .react_vite import REACT_VITE_BUILD_EVIDENCE, REACT_VITE_TOOLCHAIN_CONTRACT
from .laravel import (LARAVEL_API_EVIDENCE, LARAVEL_API_IMAGE_CONTRACT_LABEL,
                      LARAVEL_API_PROFILE_IDENTIFIER, LARAVEL_API_TOOLCHAIN_CONTRACT)


def _is_safe_project_relative_path(value: str) -> bool:
    """Reject absolute, drive-qualified and parent-traversing paths on every OS."""
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    return (not posix.is_absolute() and not windows.is_absolute() and not windows.root and not windows.drive and
            value not in {".", ""} and ".." not in posix.parts and ".." not in windows.parts)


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
    snapshot_required_paths: tuple[str, ...]
    evidence_kind: str
    automated_tests: bool
    result_interpreter: ValidationResultInterpreter
    local_executor: LocalValidationExecutor | None = None
    container_contract: str | None = None
    container_contract_label: str | None = None
    container_contract_environment: str | None = None
    snapshot_excluded_paths: tuple[str, ...] = ()
    container_tmpfs: str = "/tmp:rw,noexec,nosuid,size=64m"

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
        if any(not _is_safe_project_relative_path(root) for root in self.protected_test_roots):
            raise ValueError("technical profile has an invalid protected test root")
        if any(not _is_safe_project_relative_path(path) for path in self.snapshot_required_paths):
            raise ValueError("technical profile has an invalid snapshot required path")
        if any(not _is_safe_project_relative_path(path) for path in self.snapshot_excluded_paths):
            raise ValueError("technical profile has an invalid snapshot excluded path")
        if self.container_contract and (not self.container_contract_label or not self.container_contract_environment):
            raise ValueError("Docker technical profile contract metadata is incomplete")
        if not self.container_tmpfs.startswith("/tmp:rw,noexec,nosuid,size="):
            raise ValueError("technical profile has an invalid temporary filesystem policy")

    def command(self, python_executable: str) -> tuple[str, ...]:
        """Return the fixed command; no user or agent text is interpolated."""
        return tuple(python_executable if value == "{python}" else value for value in self.command_template)

    def agent_context(self) -> str:
        """Declarative prompt context; it never authorizes an agent command."""
        command = " ".join("<runtime-géré>" if value == "{python}" else value for value in self.command_template)
        validation = ("tests automatisés avec un compteur strictement positif"
                      if self.automated_tests else "contrôles déterministes sans compteur de tests inventé")
        roots = ", ".join(self.protected_test_roots) or "aucune racine de test protégée"
        requirements = "; ".join(self.environment_requirements)
        return (f"Profil technique DevLoop : {self.identifier} ; technologie : {self.technology} ; "
                f"preuve attendue : {self.evidence_kind} ({validation}) ; "
                f"commande réservée au moteur : `{command}` ; prérequis : {requirements} ; "
                f"racines protégées : {roots}.")


@dataclass(frozen=True, slots=True)
class TechnicalProfileRegistry:
    """Small immutable registry whose resolution is deterministic and fail-closed."""

    _profiles: Mapping[str, TechnicalProfile]

    def __init__(self, profiles: Iterable[TechnicalProfile]) -> None:
        values = tuple(profiles)
        registered = {profile.identifier: profile for profile in values}
        if len(values) != len(registered):
            raise ValueError("technical profile identifiers must be unique")
        object.__setattr__(self, "_profiles", MappingProxyType(registered))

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
    snapshot_required_paths=("tests",),
    evidence_kind="unittest-text",
    automated_tests=True,
    result_interpreter=UnittestResultInterpreter(),
    local_executor=None,
)

WEB_STATIC_PROFILE = TechnicalProfile(
    identifier="web-static",
    technology="HTML/CSS/JavaScript",
    command_template=("<validateur-web-statique-interne>",),
    container_entrypoint="python3",
    container_command=("-I", "-B", "-c", "import sys; sys.path.insert(0, '/opt/devloop'); from devloop.web_static_container import main; raise SystemExit(main())"),
    environment_requirements=("node (uniquement si JavaScript local présent)",),
    backends=frozenset({"local", "docker"}),
    protected_test_roots=(),
    snapshot_required_paths=("index.html",),
    evidence_kind="web-static-controls-v1",
    automated_tests=False,
    result_interpreter=WebStaticResultInterpreter(),
    local_executor=WebStaticValidator(),
    container_contract=WEB_STATIC_VALIDATOR_CONTRACT,
    container_contract_label="io.devloop.web-static-contract",
    container_contract_environment="DEVLOOP_WEB_STATIC_CONTRACT",
)

REACT_VITE_PROFILE = TechnicalProfile(
    identifier="react-vite",
    technology="React/JavaScript/JSX/Vite/Tailwind CSS",
    command_template=("<compilateur-react-vite-devloop>",),
    container_entrypoint="python3",
    container_command=("-I", "-B", "-c", "import sys; sys.path.insert(0, '/opt/devloop'); from devloop.react_vite_container import main; raise SystemExit(main())"),
    environment_requirements=("image Docker React/Vite DevLoop préparée explicitement",),
    backends=frozenset({"docker"}),
    protected_test_roots=(),
    snapshot_required_paths=("package.json", "package-lock.json", "index.html"),
    snapshot_excluded_paths=("node_modules", "dist"),
    evidence_kind=REACT_VITE_BUILD_EVIDENCE,
    automated_tests=False,
    result_interpreter=ReactViteBuildResultInterpreter(),
    container_contract=REACT_VITE_TOOLCHAIN_CONTRACT,
    container_contract_label="io.devloop.react-vite-contract",
    container_contract_environment="DEVLOOP_REACT_VITE_CONTRACT",
    container_tmpfs="/tmp:rw,noexec,nosuid,size=256m",
)

LARAVEL_API_PROFILE = TechnicalProfile(
    identifier=LARAVEL_API_PROFILE_IDENTIFIER,
    technology="PHP/Laravel/API REST JSON",
    command_template=("<validateur-phpunit-laravel-devloop>",),
    container_entrypoint="php",
    container_command=("/opt/devloop/laravel_phpunit_runner.php",),
    environment_requirements=("image Docker Laravel DevLoop préparée explicitement", "SQLite ou MySQL DevLoop explicite"),
    backends=frozenset({"docker"}),
    protected_test_roots=("tests",),
    snapshot_required_paths=("composer.json", "composer.lock", "artisan", "bootstrap/app.php", "public/index.php",
                             "app", "routes", "database", "tests"),
    snapshot_excluded_paths=("vendor", "node_modules", "storage/logs", ".env", ".env.*", "bootstrap/cache"),
    evidence_kind=LARAVEL_API_EVIDENCE,
    automated_tests=True,
    result_interpreter=LaravelPhpunitResultInterpreter(),
    container_contract=LARAVEL_API_TOOLCHAIN_CONTRACT,
    container_contract_label=LARAVEL_API_IMAGE_CONTRACT_LABEL,
    container_contract_environment="DEVLOOP_LARAVEL_API_CONTRACT",
    container_tmpfs="/tmp:rw,noexec,nosuid,size=512m",
)

TECHNICAL_PROFILES = TechnicalProfileRegistry((PYTHON_UNITTEST_PROFILE, WEB_STATIC_PROFILE, REACT_VITE_PROFILE,
                                               LARAVEL_API_PROFILE))
