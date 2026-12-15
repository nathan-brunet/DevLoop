"""Deterministic, non-executing preflight for the future React/Vite profile.

This module deliberately does not invoke npm, Node, Vite, or project scripts.
It validates only the project contract which the trusted Docker toolchain will
need in milestone 4.3.2.  The contract is DevLoop-owned; a package-lock is
useful evidence of reproducibility, never a source of trust by itself.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Mapping


REACT_VITE_TOOLCHAIN_CONTRACT = "devloop-react-vite-toolchain-v1"
REACT_VITE_BUILD_EVIDENCE = "react-vite-build-v1"
REACT_VITE_PROFILE_IDENTIFIER = "react-vite"
# This fixed command is declarative preparation for 4.3.2.  It is not exposed
# through the current registry and is never executed by this module.
REACT_VITE_BUILD_COMMAND = ("/opt/devloop-toolchain/node_modules/.bin/vite", "build", "--config",
                            "/opt/devloop-toolchain/vite.config.js", "--configLoader", "runner", "--outDir", "dist")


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


@dataclass(frozen=True, slots=True)
class ReactViteBuildExecution:
    """Raw output from the fixed, trusted Vite executable."""

    exit_code: int
    stdout: str
    stderr: str


_VERSION = re.compile(r"^[~^]?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
_LOCKED_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?$")
_SCRIPT = re.compile(r"<script\b[^>]*\bsrc\s*=\s*([\"'])(.*?)\1", re.IGNORECASE)
_DANGEROUS_SPECIFIER = re.compile(r"^(?:file:|link:|git\+|git:|github:|https?:|ssh:|npm:|workspace:)", re.IGNORECASE)
_SENSITIVE_DIAGNOSTIC = re.compile(
    r"(?i)\b(?:api[_-]?key|authorization|password|secret|token)\b\s*[:=]\s*(?:bearer\s+)?[^\s,;]+"
)
MAX_COMPILER_DIAGNOSTIC_CHARS = 2_000


class ReactVitePreflightValidator:
    """Validate a React/Vite/Tailwind manifest without executing target code."""

    def validate(self, project: Path, *, trusted_lock: Path | None = None,
                 trusted_vite_config: Path | None = None) -> ReactVitePreflight:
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
        elif trusted_vite_config is not None:
            self._validate_trusted_vite_config(vite, trusted_vite_config, errors)

        dependencies: dict[str, str] = {}
        if manifest is not None:
            dependencies = self._validate_manifest(manifest, errors)
        if lock is not None and manifest is not None:
            self._validate_lock(lock, dependencies, errors)
            if trusted_lock is not None:
                self._validate_trusted_lock(lock, trusted_lock, errors)

        entry: str | None = None
        if index is not None:
            entry = self._entry_from_index(root, index, inspected, errors)
        if entry is None and index is not None:
            errors.append("Point d'entrée JavaScript ou JSX local introuvable dans index.html.")
        self._validate_tailwind(root, dependencies, inspected, errors, warnings)
        warnings.append("Les scripts npm du projet ne sont ni lus comme commandes de validation ni exécutés.")
        return ReactVitePreflight(REACT_VITE_TOOLCHAIN_CONTRACT, root, tuple(sorted(set(inspected))),
                                  tuple(errors), tuple(warnings))

    def _validate_trusted_lock(self, lock: object, trusted_lock: Path, errors: list[str]) -> None:
        """Compare package graphs to a DevLoop-owned lock, never to target data."""
        try:
            trusted = json.loads(trusted_lock.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"Verrou de toolchain DevLoop indisponible ou invalide : {exc}.")
            return
        if not isinstance(trusted, dict):
            errors.append("Verrou de toolchain DevLoop invalide.")
            return
        # The target's root package intentionally carries its own name and
        # descriptive metadata.  Every installed package must nevertheless
        # match the graph prepared from the trusted lock byte-for-byte after
        # canonical JSON serialisation.
        target_packages = lock.get("packages") if isinstance(lock, dict) else None
        trusted_packages = trusted.get("packages")
        if not isinstance(target_packages, dict) or not isinstance(trusted_packages, dict):
            errors.append("Comparaison de verrou React/Vite impossible.")
            return
        target_graph = {key: value for key, value in target_packages.items() if key != ""}
        trusted_graph = {key: value for key, value in trusted_packages.items() if key != ""}
        if _canonical_json(target_graph) != _canonical_json(trusted_graph):
            errors.append("Le graphe verrouillé du projet ne correspond pas à la toolchain DevLoop.")

    def _validate_trusted_vite_config(self, vite: Path, trusted: Path, errors: list[str]) -> None:
        try:
            candidate = vite.read_bytes().replace(b"\r\n", b"\n")
            reference = trusted.read_bytes().replace(b"\r\n", b"\n")
        except OSError as exc:
            errors.append(f"Configuration Vite de confiance indisponible : {exc}.")
            return
        if candidate != reference:
            errors.append("Configuration Vite non conforme à la toolchain DevLoop.")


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


class ReactViteBuilder:
    """Run only DevLoop's fixed Vite executable in a disposable build copy."""

    def build(self, project: Path, *, trusted_lock: Path, trusted_vite_config: Path,
              timeout_seconds: float) -> ReactViteBuildExecution:
        preflight = ReactVitePreflightValidator().validate(project, trusted_lock=trusted_lock,
                                                            trusted_vite_config=trusted_vite_config)
        if not preflight.valid:
            return ReactViteBuildExecution(1, _build_proof(preflight, trusted_lock, (), compiler_exit_code=None,
                                                            compiler_stdout="", compiler_stderr=""), "")
        with tempfile.TemporaryDirectory(prefix="devloop-react-vite-") as directory:
            build_root = Path(directory) / "project"
            shutil.copytree(project, build_root, ignore=shutil.ignore_patterns("node_modules", "dist", ".git"))
            # Resolution starts from the disposable copy, but all dependency
            # bytes come from the image-owned, read-only toolchain.
            os.symlink("/opt/devloop-toolchain/node_modules", build_root / "node_modules")
            environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp",
                           "NODE_OPTIONS": "", "NODE_PATH": ""}
            try:
                completed = subprocess.run(REACT_VITE_BUILD_COMMAND, cwd=build_root, text=True, encoding="utf-8",
                                           errors="replace", capture_output=True, timeout=timeout_seconds, check=False,
                                           shell=False, env=environment)
            except subprocess.TimeoutExpired as exc:
                return ReactViteBuildExecution(1, _build_proof(preflight, trusted_lock, (), compiler_exit_code=None,
                                                                compiler_stdout=_as_text(exc.stdout),
                                                                compiler_stderr="timeout"), _as_text(exc.stderr))
            artifacts = _compiled_artifacts(build_root / "dist")
            tailwind_classes = _tailwind_classes(project)
            tailwind_ok, tailwind_message, observed_selectors = _tailwind_css_evidence(
                build_root / "dist", tailwind_classes)
            proof = _build_proof(preflight, trusted_lock, artifacts, compiler_exit_code=completed.returncode,
                                 compiler_stdout=completed.stdout or "", compiler_stderr=completed.stderr or "",
                                 tailwind_classes=tailwind_classes, tailwind_ok=tailwind_ok,
                                 tailwind_message=tailwind_message, observed_selectors=observed_selectors)
            succeeded = completed.returncode == 0 and bool(artifacts) and tailwind_ok
            return ReactViteBuildExecution(0 if succeeded else 1, proof,
                                           completed.stderr or "")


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
    requested_core, separator, requested_prerelease = requested.lstrip("^~").partition("-")
    locked_prerelease = locked.partition("-")[2]
    # A prerelease is never accepted for a stable request.  Supporting a
    # range over prereleases would be ambiguous here, so only its exact form
    # is accepted by this deliberately narrow initial toolchain contract.
    if locked_prerelease and (not separator or locked_prerelease != requested_prerelease):
        return False
    wanted = tuple(int(value) for value in requested_core.split("."))
    actual = tuple(int(value) for value in match.groups()[:3])
    if requested.startswith("^"):
        if wanted[0] > 0:
            return actual >= wanted and actual[0] == wanted[0]
        if wanted[1] > 0:
            return actual >= wanted and actual[:2] == wanted[:2]
        return actual == wanted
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
    try:
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme == "https" and parsed.hostname == "registry.npmjs.org" and
            parsed.username is None and parsed.password is None and port in {None, 443} and
            not parsed.query and not parsed.fragment and parsed.path.startswith("/") and bool(parsed.path))


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _as_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value


def _compiled_artifacts(directory: Path) -> tuple[tuple[str, str, int], ...]:
    """Return only a fresh Vite output with an HTML, JS and CSS artefact."""
    if not directory.is_dir() or _is_link_or_reparse(directory):
        return ()
    values: list[tuple[str, str, int]] = []
    for path in sorted(directory.rglob("*"), key=lambda item: item.as_posix()):
        if not path.is_file() or _unsafe_path(path, directory):
            continue
        relative = path.relative_to(directory).as_posix()
        if not _safe_relative(relative):
            return ()
        content = path.read_bytes()
        values.append((relative, hashlib.sha256(content).hexdigest(), len(content)))
    names = {name for name, _, _ in values}
    if "index.html" not in names or not any(name.endswith(".js") for name in names) or not any(name.endswith(".css") for name in names):
        return ()
    return tuple(values) if _compiled_index_references_exist(directory / "index.html", names) else ()


def _build_proof(preflight: ReactVitePreflight, trusted_lock: Path, artifacts: tuple[tuple[str, str, int], ...], *,
                 compiler_exit_code: int | None, compiler_stdout: str, compiler_stderr: str,
                 tailwind_classes: tuple[str, ...] = (), tailwind_ok: bool = False,
                 tailwind_message: str | None = None, observed_selectors: tuple[str, ...] = ()) -> str:
    lock = preflight.project / "package-lock.json"
    lock_sha = _safe_sha256(lock, preflight.project)
    toolchain_lock_sha = _safe_sha256(trusted_lock, trusted_lock.parent)
    passed = ["preflight:react-vite"] if preflight.valid else []
    failed: list[dict[str, str]] = [{"file": "preflight", "message": error} for error in preflight.errors]
    if preflight.valid and compiler_exit_code == 0:
        passed.append("vite:build")
    elif preflight.valid:
        failed.append({"file": "vite", "message": _compiler_failure_message(compiler_exit_code, compiler_stdout, compiler_stderr)})
    if preflight.valid and compiler_exit_code == 0 and artifacts:
        passed.append("artifacts:index-html-js-css")
    elif preflight.valid and compiler_exit_code == 0:
        failed.append({"file": "artifacts", "message": "Validation post-compilation : artefacts HTML, JavaScript ou CSS absents ou incohérents."})
    if preflight.valid and compiler_exit_code == 0 and artifacts and tailwind_ok:
        passed.append("tailwind:css-generated")
    elif preflight.valid and compiler_exit_code == 0 and artifacts:
        failed.append({"file": "tailwind", "message": tailwind_message or "Validation post-compilation : CSS Tailwind non établi."})
    controls = len(passed) + len(failed)
    payload = {
        "format": REACT_VITE_BUILD_EVIDENCE,
        "toolchain_contract": REACT_VITE_TOOLCHAIN_CONTRACT,
        "toolchain_lock_sha256": toolchain_lock_sha,
        "project_lock_sha256": lock_sha,
        "compiler_exit_code": compiler_exit_code,
        "inspected_files": list(preflight.inspected_files),
        "controls_executed": controls,
        "controls_passed": passed,
        "controls_failed": failed,
        "artifacts": [{"path": name, "sha256": digest, "size": size} for name, digest, size in artifacts],
        "tailwind_classes": list(tailwind_classes),
        "tailwind_selectors_observed": list(observed_selectors),
        "compiler_stdout_present": bool(compiler_stdout),
        "compiler_stderr_present": bool(compiler_stderr),
        "compiler_stdout_excerpt": _compiler_excerpt(compiler_stdout),
        "compiler_stderr_excerpt": _compiler_excerpt(compiler_stderr),
        "limitations": ["Compilation sans navigateur : ni rendu, ni interaction React ne sont testés."],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _compiler_failure_message(exit_code: int | None, stdout: str, stderr: str) -> str:
    detail = _compiler_excerpt(stderr or stdout)
    suffix = f" Extrait compilateur : {detail}" if detail else " Sortie compilateur indisponible."
    return f"Compilation Vite échouée (code de retour réel : {exit_code!r}).{suffix}"


def _compiler_excerpt(value: str) -> str:
    clean = "".join(character if character == "\t" or ord(character) >= 32 else " " for character in value)
    clean = _SENSITIVE_DIAGNOSTIC.sub("[REDACTED]", clean).strip()
    return clean[-MAX_COMPILER_DIAGNOSTIC_CHARS:]


def _safe_sha256(path: Path, root: Path) -> str:
    if not path.is_file() or _unsafe_path(path, root):
        return ""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


_ASSET_REFERENCE = re.compile(r"(?:src|href)\s*=\s*([\"'])(.*?)\1", re.IGNORECASE)


def _compiled_index_references_exist(index: Path, artifacts: set[str]) -> bool:
    """Require local asset references in generated HTML to name built files."""
    try:
        content = index.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    for match in _ASSET_REFERENCE.finditer(content):
        reference = match.group(2).split("?", 1)[0].split("#", 1)[0]
        if not reference or reference.startswith(("http:", "https:", "//", "data:")):
            continue
        candidate = reference.lstrip("/")
        if not _safe_relative(candidate) or candidate not in artifacts:
            return False
    return True


_TAILWIND_CLASS = re.compile(r"\bclassName\s*=\s*([\"'])(.*?)\1")


def _tailwind_classes(project: Path) -> tuple[str, ...]:
    values: set[str] = set()
    for path in _regular_files(project, ".jsx") + _regular_files(project, ".js"):
        try:
            for match in _TAILWIND_CLASS.finditer(path.read_text(encoding="utf-8")):
                values.update(item for item in match.group(2).split() if re.fullmatch(r"[A-Za-z0-9:_\-/.]+", item))
        except (OSError, UnicodeDecodeError):
            continue
    return tuple(sorted(values))


def _tailwind_css_evidence(directory: Path, classes: tuple[str, ...]) -> tuple[bool, str | None, tuple[str, ...]]:
    """Establish Tailwind CSS generation without treating every class as a rule.

    Tailwind variants and arbitrary values are escaped or folded into shared
    declarations.  Their absence as a standalone selector is therefore
    observation only, never a compilation failure.
    """
    try:
        css_files = [path for path in directory.rglob("*.css")
                     if path.is_file() and not _unsafe_path(path, directory)]
        css = "\n".join(path.read_text(encoding="utf-8") for path in css_files)
    except (OSError, UnicodeDecodeError):
        return False, "Validation post-compilation : CSS compilé illisible.", ()
    if not css.strip():
        return False, "Validation post-compilation : aucun CSS compilé non vide.", ()
    # Tailwind 4 emits layer/custom-property markers in compiled output.  This
    # verifies the pipeline, while the artifact hash preserves exact evidence.
    if not any(marker in css for marker in ("--tw-", "@layer", "@property")):
        return False, "Validation post-compilation : les marqueurs CSS Tailwind attendus sont absents.", ()
    observed = tuple(sorted(name for name in classes if _tailwind_selector_present(css, name)))
    return True, None, observed


def _tailwind_selector_present(css: str, class_name: str) -> bool:
    """Recognise Tailwind's escaped selector spelling for audit evidence."""
    escaped = "".join(f"\\{character}" if character in ":/[]%().,#" else character
                      for character in class_name)
    return f".{escaped}" in css
