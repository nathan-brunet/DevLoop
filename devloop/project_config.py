"""Strict, local TOML project profiles (no executable configuration)."""
from __future__ import annotations

import math
import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Mapping

from .technical_profiles import TECHNICAL_PROFILES


_GLOBAL_KEYS = {
    "project", "task", "mode", "workspace", "checkpoint", "max_corrections",
    "timeout", "test_timeout", "run_timeout", "developer_model", "reviewer_model",
    "developer_effort", "reviewer_effort", "max_agent_calls", "max_input_tokens",
    "max_output_tokens", "verbose",
}
_TECHNICAL_KEYS = {
    "test_preset", "test_backend", "docker_image", "docker_memory", "docker_cpus",
    "docker_pids_limit", "laravel_database_engine", "mysql_image",
}
_KEYS = _GLOBAL_KEYS | _TECHNICAL_KEYS | {"components"}
_COMPONENT_KEYS = {"path", "test_preset", "test_backend", "docker_image", "docker_memory",
                   "docker_cpus", "docker_pids_limit", "laravel_database_engine", "mysql_image",
                   "depends_on"}
_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\Z")
_WINDOWS_RESERVED_NAMES = frozenset({"con", "prn", "aux", "nul", *(f"com{number}" for number in range(1, 10)),
                                     *(f"lpt{number}" for number in range(1, 10))})


@dataclass(frozen=True, slots=True)
class ProjectComponent:
    """Validated declarative component, stored independently of TOML objects."""

    identifier: str
    path: str
    test_preset: str
    test_backend: str
    docker_image: str | None
    docker_memory: str | None
    docker_cpus: str | None
    docker_pids_limit: int | None
    laravel_database_engine: str | None
    mysql_image: str | None
    depends_on: tuple[str, ...]

    def as_json(self) -> dict[str, object]:
        value: dict[str, object] = {
            "id": self.identifier, "path": self.path, "test_preset": self.test_preset,
            "test_backend": self.test_backend, "depends_on": list(self.depends_on),
        }
        for key in ("docker_image", "docker_memory", "docker_cpus", "docker_pids_limit",
                    "laravel_database_engine", "mysql_image"):
            item = getattr(self, key)
            if item is not None:
                value[key] = item
        return value


@dataclass(frozen=True, slots=True)
class ProjectProfile:
    name: str
    project: Path
    task: Path
    values: Mapping[str, object]
    source: Path
    components: tuple[ProjectComponent, ...] = ()

    @property
    def is_multi_component(self) -> bool:
        return bool(self.components)

    def topological_components(self) -> tuple[ProjectComponent, ...]:
        """Return the stable logical dependency order (no scheduling is implied)."""
        pending = {item.identifier: set(item.depends_on) for item in self.components}
        ordered: list[str] = []
        while pending:
            ready = sorted(name for name, dependencies in pending.items() if not dependencies)
            if not ready:  # Defensive: load_profiles already rejects cycles.
                raise ValueError(f"component dependencies are cyclic for {self.name}")
            ordered.extend(ready)
            for name in ready:
                del pending[name]
            done = set(ready)
            for dependencies in pending.values():
                dependencies.difference_update(done)
        by_name = {item.identifier: item for item in self.components}
        return tuple(by_name[name] for name in ordered)

    def as_json(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "name": self.name, "project": str(self.project), "task": str(self.task), **dict(self.values),
        }
        if self.components:
            payload["components"] = [component.as_json() for component in self.topological_components()]
        return payload


def default_path() -> Path:
    return Path(__file__).resolve().parents[1] / "devloop.toml"


def load_profiles(path: Path | str | None = None) -> dict[str, ProjectProfile]:
    source = Path(path) if path else default_path()
    try:
        data = tomllib.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"project configuration not found: {source}") from exc
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"invalid project configuration: {exc}") from exc
    profiles = data.get("projects")
    if not isinstance(profiles, dict) or set(data) != {"projects"}:
        raise ValueError("configuration must contain only [projects.<name>] tables")
    result: dict[str, ProjectProfile] = {}
    for name, raw in profiles.items():
        if not isinstance(name, str) or not isinstance(raw, dict):
            raise ValueError("invalid project profile")
        unknown = set(raw) - _KEYS
        if unknown:
            raise ValueError(f"unknown profile options for {name}: {', '.join(sorted(unknown))}")
        if not isinstance(raw.get("project"), str) or not isinstance(raw.get("task"), str):
            raise ValueError(f"profile {name} requires project and task")
        supplied_project = source.parent / raw["project"]
        project = supplied_project.resolve()
        task = (project / raw["task"]).resolve()
        components = _components(name, raw.get("components"), supplied_project)
        values = {key: value for key, value in raw.items() if key != "components"}
        if components and _TECHNICAL_KEYS.intersection(values):
            raise ValueError(f"profile {name} cannot mix components with root technical options")
        _validate_global(name, values)
        if not components:
            _validate_legacy_technical(name, values)
        result[name] = ProjectProfile(name, project, task, MappingProxyType(dict(values)), source.resolve(), components)
    return result


def profile(name: str, path: Path | str | None = None) -> ProjectProfile:
    try:
        return load_profiles(path)[name]
    except KeyError as exc:
        raise ValueError(f"unknown project profile: {name}") from exc


def resolve_component_path(project_root: Path | str, relative_path: str) -> Path:
    """Resolve a safe component directory under ``project_root`` without following links.

    The result is deliberately not a long-lived authorization: future runners must call
    it again from their own worktree before using a component.
    """
    root = Path(project_root)
    if not _safe_component_path(relative_path):
        raise ValueError("component path must be a safe project-relative directory")
    if not root.exists() or not root.is_dir() or _unsafe_path(root):
        raise ValueError("project root is not a safe directory")
    current = root
    for segment in PurePosixPath(relative_path).parts:
        current = current / segment
        if not current.exists() or not current.is_dir() or _unsafe_path(current):
            raise ValueError(f"component path is not a safe existing directory: {relative_path}")
    try:
        current.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("component path escapes project root") from exc
    return current


def components_from_json(project_root: Path | str, value: object) -> tuple[ProjectComponent, ...]:
    """Rebuild persisted component data through the same strict TOML validator.

    Plan metadata is data produced by DevLoop, not a second permissive component
    format.  Keeping this adapter here prevents a later plan reader from
    silently accepting a shape that the TOML loader would reject.
    """
    if not isinstance(value, list) or not value:
        raise ValueError("persisted components must be a non-empty list")
    tables: dict[str, object] = {}
    for row in value:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ValueError("invalid persisted component")
        identifier = row["id"]
        table = {key: item for key, item in row.items() if key != "id"}
        tables[identifier] = table
    if len(tables) != len(value):
        raise ValueError("duplicate persisted component identifier")
    return _components("persisted-plan", tables, Path(project_root))


def _components(name: str, raw: object, project: Path) -> tuple[ProjectComponent, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"components must be a non-empty table for {name}")
    items: list[ProjectComponent] = []
    seen_ids: set[str] = set()
    seen_paths: list[tuple[str, tuple[str, ...]]] = []
    seen_resolved_paths: list[tuple[str, tuple[str, ...]]] = []
    for identifier, values in raw.items():
        if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier):
            raise ValueError(f"invalid component identifier for {name}")
        lowered = identifier.casefold()
        if lowered in seen_ids:
            raise ValueError(f"ambiguous component identifier for {name}: {identifier}")
        seen_ids.add(lowered)
        if not isinstance(values, dict):
            raise ValueError(f"invalid component {identifier} for {name}")
        unknown = set(values) - _COMPONENT_KEYS
        if unknown:
            raise ValueError(f"unknown component options for {identifier}: {', '.join(sorted(unknown))}")
        if any(key not in values for key in ("path", "test_preset", "test_backend")):
            raise ValueError(f"component {identifier} requires path, test_preset and test_backend")
        path, preset, backend = values["path"], values["test_preset"], values["test_backend"]
        if not isinstance(path, str) or not isinstance(preset, str) or not isinstance(backend, str):
            raise ValueError(f"invalid component options for {identifier}")
        canonical_path = _canonical_component_path(path)
        parts = tuple(part.casefold() for part in PurePosixPath(canonical_path).parts)
        for other, existing in seen_paths:
            if _paths_overlap(parts, existing):
                raise ValueError(f"component paths overlap: {identifier} and {other}")
        seen_paths.append((identifier, parts))
        resolved = tuple(part.casefold() for part in resolve_component_path(project, canonical_path).resolve().parts)
        for other, existing in seen_resolved_paths:
            if _paths_overlap(resolved, existing):
                raise ValueError(f"resolved component paths overlap: {identifier} and {other}")
        seen_resolved_paths.append((identifier, resolved))
        technical = _validate_component_technical(identifier, values, preset, backend)
        depends_raw = values.get("depends_on", ())
        if not isinstance(depends_raw, (list, tuple)) or any(not isinstance(value, str) for value in depends_raw):
            raise ValueError(f"depends_on must be an array of component identifiers for {identifier}")
        if len(set(depends_raw)) != len(depends_raw):
            raise ValueError(f"duplicate component dependency for {identifier}")
        items.append(ProjectComponent(identifier, canonical_path, preset, backend, **technical,
                                      depends_on=tuple(depends_raw)))
    identifiers = {item.identifier for item in items}
    for item in items:
        if item.identifier in item.depends_on:
            raise ValueError(f"component {item.identifier} cannot depend on itself")
        if any(dependency not in identifiers for dependency in item.depends_on):
            raise ValueError(f"unknown component dependency for {item.identifier}")
    result = tuple(sorted(items, key=lambda item: item.identifier))
    _ensure_acyclic(name, result)
    return result


def _validate_component_technical(identifier: str, values: dict[str, object], preset: str,
                                  backend: str) -> dict[str, object | None]:
    try:
        technical = TECHNICAL_PROFILES.resolve(preset)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(backend, str) or backend not in {"local", "docker"} or backend not in technical.backends:
        raise ValueError(f"invalid test_backend for component {identifier}")
    docker_keys = {"docker_image", "docker_memory", "docker_cpus", "docker_pids_limit"}
    if backend == "docker":
        if not isinstance(values.get("docker_image"), str) or not values["docker_image"]:
            raise ValueError(f"docker_image is required for component {identifier}")
    elif docker_keys.intersection(values):
        raise ValueError(f"Docker options are invalid for local component {identifier}")
    for key in ("docker_image", "docker_memory", "docker_cpus", "mysql_image"):
        if key in values and (not isinstance(values[key], str) or not values[key]):
            raise ValueError(f"{key} must be a non-empty string for component {identifier}")
    if "docker_pids_limit" in values and (not isinstance(values["docker_pids_limit"], int) or
                                            isinstance(values["docker_pids_limit"], bool) or
                                            values["docker_pids_limit"] <= 0):
        raise ValueError(f"docker_pids_limit must be positive integer for component {identifier}")
    engine, mysql_image = values.get("laravel_database_engine"), values.get("mysql_image")
    if preset == "laravel-api":
        if not isinstance(engine, str) or engine not in {"sqlite", "mysql"}:
            raise ValueError(f"laravel_database_engine must be sqlite or mysql for component {identifier}")
        if engine == "mysql" and not isinstance(mysql_image, str):
            raise ValueError(f"mysql_image is required for component {identifier}")
        if engine == "sqlite" and mysql_image is not None:
            raise ValueError(f"mysql_image is invalid with SQLite for component {identifier}")
    elif engine is not None or mysql_image is not None:
        raise ValueError(f"Laravel database options are invalid for component {identifier}")
    return {"docker_image": values.get("docker_image"), "docker_memory": values.get("docker_memory"),
            "docker_cpus": values.get("docker_cpus"), "docker_pids_limit": values.get("docker_pids_limit"),
            "laravel_database_engine": engine, "mysql_image": mysql_image}


def _ensure_acyclic(name: str, components: tuple[ProjectComponent, ...]) -> None:
    pending = {item.identifier: set(item.depends_on) for item in components}
    while pending:
        ready = {identifier for identifier, dependencies in pending.items() if not dependencies}
        if not ready:
            raise ValueError(f"component dependencies are cyclic for {name}")
        for identifier in ready:
            del pending[identifier]
        for dependencies in pending.values():
            dependencies.difference_update(ready)


def _paths_overlap(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    return left == right or left[:len(right)] == right or right[:len(left)] == left


def _safe_component_path(value: str) -> bool:
    if not value or any(ord(char) < 32 for char in value):
        return False
    # The persisted form is POSIX.  Reject non-canonical segments before a
    # PurePath normalization could hide a traversal, empty segment or link.
    if "\\" in value or any(not _safe_component_segment(part) for part in value.split("/")):
        return False
    posix, windows = PurePosixPath(value), PureWindowsPath(value)
    return (not posix.is_absolute() and not windows.is_absolute() and not windows.root and not windows.drive and
            value not in {".", ""} and "." not in posix.parts and ".." not in posix.parts and
            "." not in windows.parts and ".." not in windows.parts and
            all(part.casefold() != ".git" for part in posix.parts))


def _safe_component_segment(segment: str) -> bool:
    """Apply Windows filename restrictions even when parsing on another OS."""
    if not segment or segment in {".", ".."} or segment[-1] in {".", " "}:
        return False
    if any(character in '<>:"|?*' or ord(character) < 32 for character in segment):
        return False
    stem = segment.split(".", 1)[0].casefold()
    if stem in _WINDOWS_RESERVED_NAMES:
        return False
    return segment.casefold() != ".git"


def _canonical_component_path(value: str) -> str:
    if not _safe_component_path(value):
        raise ValueError("component path must be a safe project-relative directory")
    return "/".join(PurePosixPath(value).parts)


def _unsafe_path(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError(f"cannot inspect component path: {path}") from exc
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & reparse)


def _validate_global(name: str, values: Mapping[str, object]) -> None:
    if "mode" in values and (not isinstance(values["mode"], str) or values["mode"] not in {"develop", "repair"}):
        raise ValueError(f"invalid mode for {name}")
    if "workspace" in values and (not isinstance(values["workspace"], str) or values["workspace"] not in {"direct", "worktree"}):
        raise ValueError(f"invalid workspace for {name}")
    for key in ("checkpoint", "verbose"):
        if key in values and not isinstance(values[key], bool):
            raise ValueError(f"{key} must be boolean for {name}")
    for key in ("max_corrections", "max_agent_calls", "max_input_tokens", "max_output_tokens"):
        if key in values and (not isinstance(values[key], int) or isinstance(values[key], bool) or values[key] < 0):
            raise ValueError(f"{key} must be non-negative integer for {name}")
    for key in ("timeout", "test_timeout", "run_timeout"):
        if key in values and (not isinstance(values[key], (int, float)) or isinstance(values[key], bool) or
                              not math.isfinite(values[key]) or values[key] <= 0):
            raise ValueError(f"{key} must be positive for {name}")
    for key in ("developer_model", "reviewer_model", "developer_effort", "reviewer_effort"):
        if key in values and not isinstance(values[key], str):
            raise ValueError(f"{key} must be a string for {name}")


def _validate_legacy_technical(name: str, values: Mapping[str, object]) -> None:
    preset = values.get("test_preset", "python-unittest")
    if not isinstance(preset, str):
        raise ValueError(f"test_preset must be a string for {name}")
    try:
        technical = TECHNICAL_PROFILES.resolve(preset)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    if "test_backend" in values and (not isinstance(values["test_backend"], str) or
                                      values["test_backend"] not in {"local", "docker"}):
        raise ValueError(f"invalid test_backend for {name}")
    if "test_backend" in values and values["test_backend"] not in technical.backends:
        raise ValueError(f"invalid test_backend for {name}")
    if "laravel_database_engine" in values and (not isinstance(values["laravel_database_engine"], str) or
                                                 values["laravel_database_engine"] not in {"sqlite", "mysql"}):
        raise ValueError(f"invalid laravel_database_engine for {name}")
    if values.get("laravel_database_engine") == "mysql" and not isinstance(values.get("mysql_image"), str):
        raise ValueError(f"mysql_image is required for {name}")
    for key in ("docker_image", "docker_memory", "docker_cpus", "mysql_image"):
        if key in values and (not isinstance(values[key], str) or not values[key]):
            raise ValueError(f"{key} must be a non-empty string for {name}")
    if "docker_pids_limit" in values and (not isinstance(values["docker_pids_limit"], int) or
                                           isinstance(values["docker_pids_limit"], bool) or values["docker_pids_limit"] <= 0):
        raise ValueError(f"docker_pids_limit must be positive integer for {name}")
