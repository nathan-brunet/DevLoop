"""Static, non-executing contract checks for the future Laravel API profile.

This module deliberately does not invoke PHP, Composer, Artisan, a database,
or Docker.  It only rejects project shapes which cannot be handed safely to
the controlled Laravel toolchain planned for milestone 4.4.2.  In particular,
``composer.lock`` is useful reproducibility data, never a trust anchor or a
complete dependency-graph verification.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit


LARAVEL_API_PROFILE_IDENTIFIER = "laravel-api"
LARAVEL_API_TOOLCHAIN_CONTRACT = "devloop-laravel-api-toolchain-v1"
LARAVEL_API_EVIDENCE = "laravel-api-phpunit-v1"
LARAVEL_API_COMPOSER_VERSION = "2.11.4"
LARAVEL_API_IMAGE_CONTRACT_LABEL = "io.devloop.laravel-api-contract"
LARAVEL_API_TOOLCHAIN_LOCK_SHA256 = "52e60d5bccab58784eb1753ed4ff92c05649d4a34c38672b3f50f723350457d3"

_VERSION = re.compile(r"^(?:v)?(\d+)\.(\d+)(?:\.(\d+))?$")
_VERSION_CONSTRAINT = re.compile(r"^(\^|~|>=)?\s*(?:v)?(\d+)\.(\d+)(?:\.(\d+))?$")
_UNSAFE_REFERENCE = re.compile(r"^(?:file:|path:|git\+|git:|github:|https?:|ssh:|\.\.?[\\/]|[A-Za-z]:|\\)", re.I)
_REPARSE_POINT = 0x0400
_ALLOWED_COMPOSER_SOURCE_HOSTS = frozenset({
    "packagist.org", "repo.packagist.org", "github.com", "api.github.com",
    "codeload.github.com", "github-releases.githubusercontent.com",
})


@dataclass(frozen=True, slots=True)
class LaravelToolchainContract:
    """DevLoop-owned declaration for the future Docker-only Laravel profile.

    Exact Composer lock contents and image versions deliberately remain out of
    this contract until the explicit, controlled preparation in 4.4.2.
    """

    format: str
    php_version: str
    laravel_major: int
    composer_major: int
    phpunit_major: int
    technology: str
    supported_backends: frozenset[str]
    future_database_engines: frozenset[str]
    protected_test_roots: tuple[str, ...]
    snapshot_excluded_paths: tuple[str, ...]
    direct_dependencies: Mapping[str, str]


LARAVEL_API_TOOLCHAIN = LaravelToolchainContract(
    format=LARAVEL_API_TOOLCHAIN_CONTRACT,
    php_version="8.4",
    laravel_major=13,
    composer_major=2,
    phpunit_major=12,
    technology="PHP/Laravel/API REST JSON",
    supported_backends=frozenset({"docker"}),
    future_database_engines=frozenset({"sqlite", "mysql"}),
    protected_test_roots=("tests",),
    snapshot_excluded_paths=("vendor", "node_modules", "storage/logs", ".env", ".env.*"),
    direct_dependencies=MappingProxyType({
        "laravel/framework": "^13.0",
        "phpunit/phpunit": "^12.0",
        "mockery/mockery": "^1.6",
        "fakerphp/faker": "^1.24",
    }),
)


@dataclass(frozen=True, slots=True)
class LaravelPreflight:
    """Evidence from static project inspection, without a Composer invocation."""

    contract: str
    project: Path
    project_kind: str
    inspected_files: tuple[str, ...]
    errors: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def valid(self) -> bool:
        return not self.errors


class LaravelPreflightValidator:
    """Fail-closed structural validation for a future Laravel API project."""

    def validate(self, project: Path, *, trusted_lock: Path | None = None) -> LaravelPreflight:
        supplied_root = Path(project)
        root = supplied_root.resolve(strict=False)
        inspected: list[str] = []
        errors: list[str] = []
        warnings: list[str] = []
        if not root.is_dir() or _unsafe_project_root(supplied_root, root):
            return LaravelPreflight(LARAVEL_API_TOOLCHAIN_CONTRACT, root, "unknown", (),
                                    ("Le projet Laravel doit être un répertoire réel lisible.",), ())

        manifest = self._read_json(root, "composer.json", inspected, errors)
        lock = self._read_json(root, "composer.lock", inspected, errors)
        for relative in ("artisan", "bootstrap/app.php", "public/index.php"):
            self._safe_file(root, relative, inspected, errors)
        for relative in ("app", "routes", "database", "tests"):
            self._safe_directory(root, relative, inspected, errors)

        required: dict[str, str] = {}
        required_dev: dict[str, str] = {}
        if manifest is not None:
            required, required_dev = self._validate_manifest(root, manifest, errors, warnings)
        if lock is not None and manifest is not None:
            self._validate_lock(lock, required, required_dev, errors)
            if trusted_lock is not None:
                self._validate_trusted_lock(lock, trusted_lock, errors)

        project_kind = "application" if self._safe_optional_file(root, "routes/api.php", inspected, errors) else "skeleton"
        if project_kind == "skeleton":
            warnings.append("Socle Laravel détecté : routes/api.php reste à créer pour une API applicative.")
        warnings.append("Ce préflight n'exécute ni PHP, ni Composer, ni Artisan, ni migrations ou tests PHPUnit.")
        warnings.append("Les scripts Composer sont inspectés comme métadonnées et ne sont jamais exécutés implicitement.")
        return LaravelPreflight(LARAVEL_API_TOOLCHAIN_CONTRACT, root, project_kind,
                                tuple(sorted(set(inspected))), tuple(errors), tuple(warnings))

    def _validate_trusted_lock(self, lock: dict[str, object], trusted_lock: Path, errors: list[str]) -> None:
        """Require the target's installed graph to match the reviewed DevLoop graph."""
        try:
            raw = trusted_lock.read_bytes()
            trusted = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"Verrou Composer DevLoop indisponible ou invalide : {exc}.")
            return
        if hashlib.sha256(raw).hexdigest() != LARAVEL_API_TOOLCHAIN_LOCK_SHA256:
            errors.append("Empreinte du verrou Composer DevLoop inattendue.")
            return
        if not isinstance(trusted, dict):
            errors.append("Verrou Composer DevLoop invalide.")
            return
        fields = ("packages", "packages-dev")
        if any(not isinstance(lock.get(field), list) or not isinstance(trusted.get(field), list) for field in fields):
            errors.append("Comparaison du graphe Composer impossible.")
            return
        target_graph = {str(item.get("name")): item for field in fields for item in lock[field]
                        if isinstance(item, dict) and isinstance(item.get("name"), str)}
        trusted_graph = {str(item.get("name")): item for field in fields for item in trusted[field]
                         if isinstance(item, dict) and isinstance(item.get("name"), str)}
        if _canonical_json(target_graph) != _canonical_json(trusted_graph):
            errors.append("Le graphe Composer verrouillé du projet ne correspond pas à la toolchain DevLoop.")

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
        if not _safe_relative(relative) or _unsafe_path(root / relative, root):
            errors.append(f"Chemin de projet non sûr : {relative}.")
            return None
        path = root / relative
        if not path.is_file():
            errors.append(f"Fichier requis absent : {relative}.")
            return None
        inspected.append(relative)
        return path

    def _safe_optional_file(self, root: Path, relative: str, inspected: list[str], errors: list[str]) -> bool:
        path = root / relative
        if not path.exists() and not path.is_symlink():
            return False
        return self._safe_file(root, relative, inspected, errors) is not None

    def _safe_directory(self, root: Path, relative: str, inspected: list[str], errors: list[str]) -> None:
        path = root / relative
        if not _safe_relative(relative) or _unsafe_path(path, root):
            errors.append(f"Chemin de projet non sûr : {relative}.")
        elif not path.is_dir():
            errors.append(f"Répertoire requis absent : {relative}.")
        else:
            inspected.append(relative)

    def _validate_manifest(self, root: Path, manifest: dict[str, object], errors: list[str], warnings: list[str]) -> tuple[dict[str, str], dict[str, str]]:
        required = self._dependency_section(manifest, "require", errors)
        required_dev = self._dependency_section(manifest, "require-dev", errors)
        self._require_dependency(required, "php", (8, 4, 0), "PHP", errors)
        self._require_dependency(required, "laravel/framework", (LARAVEL_API_TOOLCHAIN.laravel_major, 0, 0), "Laravel", errors)
        self._require_dependency(required_dev, "phpunit/phpunit", (LARAVEL_API_TOOLCHAIN.phpunit_major, 0, 0), "PHPUnit", errors)

        repositories = manifest.get("repositories")
        if repositories not in (None, []):
            errors.append("composer.json.repositories est interdit avant la toolchain Composer contrôlée.")
        config = manifest.get("config")
        if config is not None:
            if not isinstance(config, dict):
                errors.append("composer.json.config doit être un objet.")
            else:
                for field in ("platform", "use-include-path", "vendor-dir", "bin-dir", "cache-dir", "data-dir"):
                    if field in config:
                        errors.append(f"Configuration Composer non autorisée : config.{field}.")
                if config.get("secure-http") is False:
                    errors.append("Configuration Composer non autorisée : config.secure-http=false.")
                if config.get("disable-tls") is True:
                    errors.append("Configuration Composer non autorisée : config.disable-tls=true.")
                plugins = config.get("allow-plugins")
                if plugins is not None and (plugins is not False and
                                            (not isinstance(plugins, dict) or any(value is not False for value in plugins.values()))):
                    errors.append("Configuration Composer non autorisée : config.allow-plugins.")
        for section in ("autoload", "autoload-dev"):
            if section in manifest:
                self._validate_autoload(root, manifest[section], section, errors)
        scripts = manifest.get("scripts")
        if scripts is not None and not isinstance(scripts, dict):
            errors.append("composer.json.scripts doit être un objet lorsqu'il est présent.")
        elif isinstance(scripts, dict):
            warnings.append("Les scripts Composer standards éventuels sont présents mais ne seront pas exécutés implicitement.")
        return required, required_dev

    def _dependency_section(self, manifest: Mapping[str, object], name: str, errors: list[str]) -> dict[str, str]:
        value = manifest.get(name)
        if not isinstance(value, dict):
            errors.append(f"composer.json.{name} doit être un objet de versions texte.")
            return {}
        result: dict[str, str] = {}
        for dependency, constraint in value.items():
            if not isinstance(dependency, str) or not dependency or not isinstance(constraint, str):
                errors.append(f"composer.json.{name} contient une dépendance invalide.")
                continue
            platform_requirement = dependency == "php" or dependency.startswith("ext-")
            if (_UNSAFE_REFERENCE.match(constraint) or
                    (constraint.strip() != "*" and not _VERSION_CONSTRAINT.fullmatch(constraint.strip())) or
                    (constraint.strip() == "*" and not platform_requirement)):
                errors.append(f"Version ou source de dépendance non prise en charge : {dependency}.")
            result[dependency] = constraint
        return result

    def _require_dependency(self, dependencies: Mapping[str, str], name: str, target: tuple[int, int, int], label: str, errors: list[str]) -> None:
        constraint = dependencies.get(name)
        if constraint is None:
            errors.append(f"Dépendance {label} requise absente : {name}.")
        elif not _constraint_allows_major(constraint, target):
            errors.append(f"Version {label} incompatible avec le contrat DevLoop : {constraint}.")

    def _validate_autoload(self, root: Path, value: object, field: str, errors: list[str]) -> None:
        if not isinstance(value, dict):
            errors.append(f"composer.json.{field} doit être un objet.")
            return
        for mechanism in ("psr-0", "psr-4", "classmap", "files"):
            if mechanism not in value:
                continue
            entries = value[mechanism]
            candidates = entries.values() if isinstance(entries, dict) else entries if isinstance(entries, list) else ()
            if not isinstance(entries, (dict, list)):
                errors.append(f"composer.json.{field}.{mechanism} est invalide.")
                continue
            for candidate in candidates:
                values = candidate if isinstance(candidate, list) else [candidate]
                if any(not isinstance(item, str) or not _safe_relative(item) or _unsafe_path(root / item, root)
                       for item in values):
                    errors.append(f"Chemin autoload non sûr : composer.json.{field}.{mechanism}.")

    def _validate_lock(self, lock: dict[str, object], required: Mapping[str, str], required_dev: Mapping[str, str], errors: list[str]) -> None:
        packages: dict[str, dict[str, object]] = {}
        for field in ("packages", "packages-dev"):
            value = lock.get(field)
            if not isinstance(value, list):
                errors.append(f"composer.lock.{field} doit être une liste.")
                continue
            for package in value:
                if not isinstance(package, dict) or not isinstance(package.get("name"), str) or not isinstance(package.get("version"), str):
                    errors.append(f"composer.lock.{field} contient une dépendance verrouillée invalide.")
                    continue
                name = package["name"]
                if name in packages:
                    errors.append(f"Dépendance verrouillée dupliquée : {name}.")
                    continue
                packages[name] = package
                self._validate_locked_package(package, errors)
        # ``php`` is a platform requirement, not a Composer package normally
        # present in ``composer.lock``.  Its version is checked in the
        # manifest; all actual direct packages must be locked.
        direct = {name: constraint for name, constraint in {**required, **required_dev}.items()
                  if name != "php" and not name.startswith("ext-")}
        for name, constraint in direct.items():
            package = packages.get(name)
            if package is None:
                errors.append(f"Dépendance directe absente du verrou : {name}.")
            elif not _locked_version_compatible(constraint, package["version"]):
                errors.append(f"Version verrouillée incompatible : {name}.")
            elif name == "laravel/framework" and _version_major(package["version"]) != LARAVEL_API_TOOLCHAIN.laravel_major:
                errors.append("Version Laravel verrouillée hors du contrat DevLoop.")
            elif name == "phpunit/phpunit" and _version_major(package["version"]) != LARAVEL_API_TOOLCHAIN.phpunit_major:
                errors.append("Version PHPUnit verrouillée hors du contrat DevLoop.")

    def _validate_locked_package(self, package: Mapping[str, object], errors: list[str]) -> None:
        if package.get("type") == "composer-plugin":
            errors.append("Plugin Composer verrouillé non autorisé avant la toolchain contrôlée.")
        for location in (package.get("source"), package.get("dist")):
            if location is None:
                continue
            if not isinstance(location, dict):
                errors.append("Source de dépendance verrouillée invalide.")
                continue
            url = location.get("url")
            if url is not None and not _allowed_composer_source_url(url):
                errors.append("Source de dépendance non autorisée dans composer.lock.")
        if package.get("target-dir") is not None:
            errors.append("composer.lock.target-dir n'est pas pris en charge.")


def _constraint_allows_major(value: str, target: tuple[int, int, int]) -> bool:
    """Return whether the accepted Composer subset contains ``target``.

    Exact, ``^``, ``~`` and ``>=`` stable versions are supported.  Unions,
    wildcards, aliases and prereleases are intentionally deferred to Composer
    in the controlled 4.4.2 toolchain.
    """
    parsed = _parse_constraint(value)
    if parsed is None:
        return False
    operator, minimum, precision = parsed
    if operator == "":
        return target == minimum
    if operator == ">=":
        return target >= minimum
    if operator == "~":
        return minimum <= target < (minimum[0], minimum[1] + 1, 0)
    return minimum <= target < _caret_upper_bound(minimum, precision)


def _locked_version_compatible(constraint: str, locked: object) -> bool:
    if not isinstance(locked, str):
        return False
    parsed = _parse_constraint(constraint)
    actual = _parse_version(locked)
    if parsed is None or actual is None:
        return False
    operator, minimum, precision = parsed
    if operator == "":
        return actual == minimum
    if operator == ">=":
        return actual >= minimum
    if operator == "~":
        return minimum <= actual < (minimum[0], minimum[1] + 1, 0)
    return minimum <= actual < _caret_upper_bound(minimum, precision)


def _parse_version(value: str) -> tuple[int, int, int] | None:
    match = _VERSION.fullmatch(value.strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def _version_major(value: object) -> int | None:
    parsed = _parse_version(value) if isinstance(value, str) else None
    return parsed[0] if parsed is not None else None


def _parse_constraint(value: str) -> tuple[str, tuple[int, int, int], int] | None:
    match = _VERSION_CONSTRAINT.fullmatch(value.strip())
    if match is None:
        return None
    return (match.group(1) or "", (int(match.group(2)), int(match.group(3)), int(match.group(4) or 0)),
            3 if match.group(4) else 2)


def _caret_upper_bound(version: tuple[int, int, int], precision: int) -> tuple[int, int, int]:
    major, minor, patch = version
    if major > 0:
        return major + 1, 0, 0
    if minor > 0:
        return 0, minor + 1, 0
    return 0, 0, patch + 1 if precision == 3 else 1


def _allowed_composer_source_url(value: object) -> bool:
    """Allow only known HTTPS source hosts for Laravel's future toolchain."""
    if not isinstance(value, str) or any(ord(character) < 32 for character in value):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme == "https" and parsed.hostname in _ALLOWED_COMPOSER_SOURCE_HOSTS and
            parsed.username is None and parsed.password is None and port in (None, 443) and bool(parsed.path))


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _safe_relative(value: str) -> bool:
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    return (bool(value) and value != "." and not any(ord(character) < 32 for character in value) and
            not posix.is_absolute() and not windows.is_absolute() and not windows.root and
            not windows.drive and ".." not in posix.parts and ".." not in windows.parts)


def _unsafe_project_root(supplied_root: Path, resolved_root: Path) -> bool:
    raw_root = supplied_root if supplied_root.is_absolute() else Path.cwd() / supplied_root
    if _path_has_unsafe_component(raw_root):
        return True
    try:
        return raw_root.resolve(strict=False) != resolved_root
    except OSError:
        return True


def _unsafe_path(path: Path, root: Path) -> bool:
    """Reject links/reparse points before resolving a candidate path."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return True
    if _path_has_unsafe_component(root):
        return True
    current = root
    for part in relative.parts:
        current = current / part
        if _path_has_unsafe_component(current):
            return True
    try:
        return root.resolve(strict=False) not in path.resolve(strict=False).parents and path.resolve(strict=False) != root.resolve(strict=False)
    except OSError:
        return True


def _path_has_unsafe_component(path: Path) -> bool:
    """Inspect existing components before resolving and fail closed on errors."""
    absolute = path if path.is_absolute() else Path.cwd() / path
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        try:
            metadata = os.lstat(current)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(metadata.st_mode) or bool(getattr(metadata, "st_file_attributes", 0) & _REPARSE_POINT):
            return True
    return False
