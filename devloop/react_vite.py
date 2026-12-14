"""Deterministic, non-executing preflight for the future React/Vite profile.

This module deliberately does not invoke npm, Node, Vite, or project scripts.
It validates only the project contract which the trusted Docker toolchain will
need in milestone 4.3.2.  The contract is DevLoop-owned; a package-lock is
useful evidence of reproducibility, never a source of trust by itself.
"""
from __future__ import annotations

import json
import os
import re
import stat
from urllib.parse import urlsplit
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Mapping


REACT_VITE_TOOLCHAIN_CONTRACT = "devloop-react-vite-toolchain-v1"
REACT_VITE_PROFILE_IDENTIFIER = "react-vite"
# This fixed command is declarative preparation for 4.3.2.  It is not exposed
# through the current registry and is never executed by this module.
REACT_VITE_BUILD_COMMAND = ("/opt/devloop-toolchain/node_modules/.bin/vite", "build", "--outDir", "/work/output")


@dataclass(frozen=True, slots=True)
class ReactViteToolchainContract:
    """Names accepted by the future trusted, offline Docker toolchain.

    Versions are intentionally not claimed here: their exact lock and image
    binding is an explicit preparation step of 4.3.2, not fabricated from a
    target project's manifest.
    """

    format: str
    direct_dependencies: Mapping[str, str]
    build_command: tuple[str, ...]
    supported_backends: frozenset[str]


REACT_VITE_TOOLCHAIN = ReactViteToolchainContract(
    format=REACT_VITE_TOOLCHAIN_CONTRACT,
    direct_dependencies=MappingProxyType({
        "react": "dependency",
        "react-dom": "dependency",
        "vite": "devDependency",
        "tailwindcss": "devDependency",
        "@vitejs/plugin-react": "devDependency",
        "@tailwindcss/vite": "devDependency",
    }),
    build_command=REACT_VITE_BUILD_COMMAND,
    supported_backends=frozenset({"docker"}),
)


@dataclass(frozen=True, slots=True)
class ReactVitePreflight:
    """Structured evidence for a non-executing React project preflight."""

    contract: str
    project: Path
    inspected_files: tuple[str, ...]
    errors: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def valid(self) -> bool:
        return not self.errors


_VERSION = re.compile(r"^[~^]?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
_LOCKED_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?$")
_SCRIPT = re.compile(r"<script\b[^>]*\bsrc\s*=\s*([\"'])(.*?)\1", re.IGNORECASE)
_DANGEROUS_SPECIFIER = re.compile(r"^(?:file:|link:|git\+|git:|github:|https?:|ssh:|npm:|workspace:)", re.IGNORECASE)


class ReactVitePreflightValidator:
    """Validate a React/Vite/Tailwind manifest without executing target code."""

    def validate(self, project: Path) -> ReactVitePreflight:
        supplied_root = Path(project)
        root = supplied_root.resolve(strict=False)
        inspected: list[str] = []
        errors: list[str] = []
        warnings: list[str] = []
        if not root.is_dir() or _is_link_or_reparse(supplied_root):
            return ReactVitePreflight(REACT_VITE_TOOLCHAIN_CONTRACT, root, (),
                                      ("Le projet React doit être un répertoire réel lisible.",), ())

        manifest = self._read_json(root, "package.json", inspected, errors)
        lock = self._read_json(root, "package-lock.json", inspected, errors)
        index = self._safe_file(root, "index.html", inspected, errors)
        vite = self._first_existing(root, ("vite.config.js", "vite.config.mjs"), inspected, errors)
        if vite is None:
            errors.append("Configuration Vite absente (vite.config.js ou vite.config.mjs).")

        dependencies: dict[str, str] = {}
        if manifest is not None:
            dependencies = self._validate_manifest(manifest, errors)
        if lock is not None and manifest is not None:
            self._validate_lock(lock, dependencies, errors)

        entry: str | None = None
        if index is not None:
            entry = self._entry_from_index(root, index, inspected, errors)
        if entry is None and index is not None:
            errors.append("Point d'entrée JavaScript ou JSX local introuvable dans index.html.")
        self._validate_tailwind(root, dependencies, inspected, errors, warnings)
        warnings.append("Les scripts npm du projet ne sont ni lus comme commandes de validation ni exécutés.")
        return ReactVitePreflight(REACT_VITE_TOOLCHAIN_CONTRACT, root, tuple(sorted(set(inspected))),
                                  tuple(errors), tuple(warnings))

    def _read_json(self, root: Path, relative: str, inspected: list[str], errors: list[str]) -> object | None:
        path = self._safe_file(root, relative, inspected, errors)
        if path is None:
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"{relative} est invalide ou illisible : {exc}.")
            return None
        if not isinstance(value, dict):
            errors.append(f"{relative} doit contenir un objet JSON.")
            return None
        return value

    def _safe_file(self, root: Path, relative: str, inspected: list[str], errors: list[str]) -> Path | None:
        if not _safe_relative(relative):
            errors.append(f"Chemin de projet non sûr : {relative}.")
            return None
        path = root / relative
        if _unsafe_path(path, root):
            errors.append(f"Chemin de projet non sûr : {relative}.")
            return None
        if not path.is_file():
            errors.append(f"Fichier requis absent : {relative}.")
            return None
        inspected.append(relative.replace("\\", "/"))
        return path

    def _first_existing(self, root: Path, candidates: tuple[str, ...], inspected: list[str], errors: list[str]) -> Path | None:
        for relative in candidates:
            path = root / relative
            if path.exists() or path.is_symlink():
                return self._safe_file(root, relative, inspected, errors)
        return None

    def _validate_manifest(self, manifest: object, errors: list[str]) -> dict[str, str]:
        assert isinstance(manifest, dict)
        dependencies: dict[str, str] = {}
        for field in ("overrides", "workspaces", "optionalDependencies", "bundledDependencies", "bundleDependencies"):
            if field in manifest:
                errors.append(f"Mécanisme de dépendances non pris en charge : package.json.{field}.")
        for field in ("dependencies", "devDependencies"):
            raw = manifest.get(field, {})
            if not isinstance(raw, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in raw.items()):
                errors.append(f"package.json.{field} doit être un objet de versions texte.")
                continue
            for name, version in raw.items():
                if name in dependencies:
                    errors.append(f"Dépendance directe dupliquée : {name}.")
                dependencies[name] = version
                expected = REACT_VITE_TOOLCHAIN.direct_dependencies.get(name)
                expected_section = "dependency" if field == "dependencies" else "devDependency"
                if expected != expected_section:
                    errors.append(f"Dépendance directe non autorisée ou dans la mauvaise section : {name}.")
                if not _VERSION.fullmatch(version) or _DANGEROUS_SPECIFIER.match(version):
                    errors.append(f"Version de dépendance non prise en charge : {name}.")
        for required, section in REACT_VITE_TOOLCHAIN.direct_dependencies.items():
            if required not in dependencies:
                errors.append(f"Dépendance directe requise absente : {required}.")
            elif section == "dependency" and required not in manifest.get("dependencies", {}):
                errors.append(f"Dépendance directe requise dans une mauvaise section : {required}.")
            elif section == "devDependency" and required not in manifest.get("devDependencies", {}):
                errors.append(f"Dépendance directe requise dans une mauvaise section : {required}.")
        return dependencies

    def _validate_lock(self, lock: object, dependencies: dict[str, str], errors: list[str]) -> None:
        assert isinstance(lock, dict)
        version = lock.get("lockfileVersion")
        packages = lock.get("packages")
        if not isinstance(version, int) or isinstance(version, bool) or version not in {2, 3} or not isinstance(packages, dict):
            errors.append("package-lock.json doit être un verrou npm v2 ou v3 avec packages.")
            return
        root = packages.get("")
        if not isinstance(root, dict):
            errors.append("package-lock.json ne contient pas son manifeste racine.")
            return
        expected_sections = {
            "dependencies": {name: requested for name, requested in dependencies.items()
                             if REACT_VITE_TOOLCHAIN.direct_dependencies.get(name) == "dependency"},
            "devDependencies": {name: requested for name, requested in dependencies.items()
                                if REACT_VITE_TOOLCHAIN.direct_dependencies.get(name) == "devDependency"},
        }
        for field, expected in expected_sections.items():
            root_values = root.get(field)
            if not isinstance(root_values, dict) or any(not isinstance(name, str) or not isinstance(requested, str)
                                                        for name, requested in root_values.items()):
                errors.append(f"package-lock.json.{field} doit être un objet de versions texte.")
            elif root_values != expected:
                errors.append(f"package-lock.json.{field} ne correspond pas exactement au manifeste.")
        for name, requested in dependencies.items():
            installed = packages.get(f"node_modules/{name}")
            if not isinstance(installed, dict) or not isinstance(installed.get("version"), str):
                errors.append(f"package-lock.json ne verrouille pas {name}.")
            elif not _locked_version_compatible(requested, installed["version"]):
                errors.append(f"Version verrouillée incompatible pour {name}.")
        for package_path, entry in packages.items():
            if not isinstance(package_path, str) or not _safe_lock_package_path(package_path):
                errors.append("Chemin de paquet non sûr dans package-lock.json.")
            if isinstance(entry, dict) and entry.get("link") is True:
                errors.append("Lien de dépendance non autorisé dans package-lock.json.")
        self._reject_unsafe_lock_values(lock, errors)

    def _reject_unsafe_lock_values(self, value: object, errors: list[str], key: str = "") -> None:
        if isinstance(value, dict):
            for current, child in value.items():
                self._reject_unsafe_lock_values(child, errors, str(current))
        elif isinstance(value, list):
            for child in value:
                self._reject_unsafe_lock_values(child, errors, key)
        elif isinstance(value, str):
            if key == "resolved":
                if not _official_registry_resolved(value):
                    errors.append("Source de dépendance non prise en charge dans package-lock.json.")
            elif key in {"from", "_from", "_resolved", "version"} and _DANGEROUS_SPECIFIER.match(value):
                errors.append(f"Référence de dépendance non sûre dans package-lock.json ({key}).")

    def _entry_from_index(self, root: Path, index: Path, inspected: list[str], errors: list[str]) -> str | None:
        try:
            content = index.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"index.html est illisible : {exc}.")
            return None
        for match in _SCRIPT.finditer(content):
            source = match.group(2).split("?", 1)[0].split("#", 1)[0]
            if not source.endswith((".js", ".jsx", ".mjs")):
                continue
            relative = source.lstrip("/")
            path = self._safe_file(root, relative, inspected, errors)
            if path is not None:
                return relative
        return None

    def _validate_tailwind(self, root: Path, dependencies: Mapping[str, str], inspected: list[str], errors: list[str], warnings: list[str]) -> None:
        config = self._first_existing(root, ("tailwind.config.js", "tailwind.config.mjs", "tailwind.config.cjs"), inspected, errors)
        has_vite_plugin = "@tailwindcss/vite" in dependencies
        css_files = [path for path in _regular_files(root, ".css") if not _unsafe_path(path, root)]
        uses_tailwind = False
        for path in css_files:
            try:
                uses_tailwind = uses_tailwind or "tailwindcss" in path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                errors.append(f"Feuille CSS illisible : {path.relative_to(root).as_posix()}.")
            else:
                inspected.append(path.relative_to(root).as_posix())
        if config is None and not has_vite_plugin:
            errors.append("Configuration Tailwind absente (config ou plugin Vite déclaré).")
        if not uses_tailwind:
            errors.append("Aucune feuille CSS ne référence Tailwind CSS.")
        if not css_files:
            warnings.append("Aucune feuille CSS locale n'a été trouvée.")


def _safe_relative(value: str) -> bool:
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    return bool(value and not posix.is_absolute() and not windows.is_absolute() and not windows.root and not windows.drive and
                ".." not in posix.parts and ".." not in windows.parts)


def _unsafe_path(path: Path, root: Path) -> bool:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in relative.parts:
        current = current / part
        if _is_link_or_reparse(current):
            return True
    try:
        return os.path.commonpath((str(path.resolve(strict=False)), str(root.resolve(strict=False)))) != str(root.resolve(strict=False))
    except OSError:
        return True


def _regular_files(root: Path, suffix: str) -> list[Path]:
    files: list[Path] = []
    for directory, directories, names in os.walk(root, followlinks=False):
        base = Path(directory)
        directories[:] = [name for name in directories
                          if name not in {".git", "node_modules", "dist"} and not _is_link_or_reparse(base / name)]
        for name in names:
            path = base / name
            if path.suffix == suffix and path.is_file() and not _is_link_or_reparse(path):
                files.append(path)
    return files


def _is_link_or_reparse(path: Path) -> bool:
    try:
        attributes = path.lstat().st_file_attributes
    except (AttributeError, OSError):
        return path.is_symlink()
    return path.is_symlink() or bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _locked_version_compatible(requested: str, locked: str) -> bool:
    match = _LOCKED_VERSION.fullmatch(locked)
    if match is None or not _VERSION.fullmatch(requested):
        return False
    wanted = tuple(int(value) for value in requested.lstrip("^~").split("-", 1)[0].split("."))
    actual = tuple(int(value) for value in match.groups()[:3])
    if requested.startswith("^"):
        return actual >= wanted and actual[0] == wanted[0]
    if requested.startswith("~"):
        return actual >= wanted and actual[:2] == wanted[:2]
    return actual == wanted


def _safe_lock_package_path(value: str) -> bool:
    if value == "":
        return True
    return _safe_relative(value) and value.startswith("node_modules/")


def _official_registry_resolved(value: str) -> bool:
    """Allow only canonical npm registry tarball URLs in ``resolved`` fields."""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return (parsed.scheme == "https" and parsed.hostname == "registry.npmjs.org" and
            parsed.username is None and parsed.password is None and parsed.port in {None, 443} and
            not parsed.query and not parsed.fragment and parsed.path.startswith("/") and bool(parsed.path))
