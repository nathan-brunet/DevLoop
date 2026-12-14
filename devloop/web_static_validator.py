"""Read-only deterministic checks for dependency-free static web projects.

This deliberately is not an HTML, CSS, or browser conformance validator.  It
checks a bounded set of local structural properties and uses Node only for
JavaScript parsing.  No project code is imported or executed.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlsplit

from .validation_execution import ValidationExecution

WEB_STATIC_VALIDATOR_CONTRACT = "devloop-web-static-v1"


@dataclass(frozen=True, slots=True)
class _Reference:
    source: Path
    value: str
    kind: str


class _DocumentParser(HTMLParser):
    def __init__(self, source: Path) -> None:
        super().__init__(convert_charrefs=True)
        self.source = source
        self.tags: set[str] = set()
        self.references: list[_Reference] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.add(tag.lower())
        for name, value in attrs:
            if value is not None and name.lower() in {"href", "src", "poster"}:
                self.references.append(_Reference(self.source, value, name.lower()))


class WebStaticValidator:
    """DevLoop-owned static validator; all subprocess arguments are fixed."""

    _CSS_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
    _CSS_IMPORT = re.compile(r"@import\s+(?:url\(\s*)?['\"]([^'\"]+)['\"]", re.IGNORECASE)

    def __init__(self, *, node_resolver: object | None = None, subprocess_run: object = subprocess.run,
                 clock: object = time.monotonic) -> None:
        self._node_resolver = node_resolver
        self._subprocess_run = subprocess_run
        self._clock = clock

    def run(self, project: Path, *, timeout_seconds: float) -> ValidationExecution:
        started = self._clock()
        inspected: list[str] = []
        passed: list[str] = []
        failed: list[dict[str, str]] = []
        limitations = [
            "Ces contrôles ne constituent pas une validation exhaustive HTML/CSS, ni un test de navigateur, d'accessibilité ou d'interaction.",
            "Les ressources distantes ne sont ni lues ni vérifiées.",
        ]
        try:
            index = self._regular_file(project / "index.html", project)
            if index is None:
                failed.append({"file": "index.html", "message": "index.html est absent, illisible ou non régulier."})
            else:
                documents = self._files(project, {".html", ".htm"})
                if index not in documents:
                    documents.append(index)
                for document in sorted(documents):
                    self._require_time(started, timeout_seconds)
                    inspected.append(self._relative(project, document))
                    self._check_html(project, document, failed)
                    if not any(item["file"] == self._relative(project, document) for item in failed):
                        passed.append(f"html:{self._relative(project, document)}")
                for stylesheet in self._files(project, {".css"}):
                    self._require_time(started, timeout_seconds)
                    inspected.append(self._relative(project, stylesheet))
                    before = len(failed)
                    self._check_css(project, stylesheet, failed)
                    if len(failed) == before:
                        passed.append(f"css:{self._relative(project, stylesheet)}")
                scripts = self._files(project, {".js", ".mjs"})
                if scripts:
                    node = self._node(project)
                    if node is None:
                        failed.append({"file": "javascript", "message": "Node.js est requis pour vérifier la syntaxe JavaScript mais est indisponible."})
                    else:
                        for script in scripts:
                            inspected.append(self._relative(project, script))
                            before = len(failed)
                            self._check_javascript(project, script, node, started, timeout_seconds, failed)
                            if len(failed) == before:
                                passed.append(f"javascript:{self._relative(project, script)}")
                else:
                    limitations.append("Aucun fichier JavaScript local à analyser ; Node.js n'est pas requis.")
        except subprocess.TimeoutExpired:
            failed.append({"file": "javascript", "message": "Le contrôle syntaxique JavaScript a expiré."})
        except (OSError, ValueError) as exc:
            failed.append({"file": "validation", "message": f"Erreur de lecture ou d'exécution : {exc}"})
        controls = len(passed) + len(failed)
        payload = {
            "format": WEB_STATIC_VALIDATOR_CONTRACT,
            "inspected_files": sorted(set(inspected)),
            "controls_executed": controls,
            "controls_passed": passed,
            "controls_failed": failed,
            "limitations": limitations,
        }
        succeeded = controls > 0 and not failed
        return ValidationExecution(0 if succeeded else 1, json.dumps(payload, ensure_ascii=False, sort_keys=True), "")

    def _check_html(self, project: Path, document: Path, failed: list[dict[str, str]]) -> None:
        relative = self._relative(project, document)
        try:
            parser = _DocumentParser(document)
            parser.feed(document.read_text(encoding="utf-8"))
            parser.close()
        except (OSError, UnicodeError) as exc:
            failed.append({"file": relative, "message": f"Document HTML illisible : {exc}"})
            return
        if document.name == "index.html" or "html" in parser.tags:
            missing = {"html", "head", "body"} - parser.tags
            if missing:
                failed.append({"file": relative, "message": "Structure HTML incomplète : " + ", ".join(sorted(missing))})
        for reference in parser.references:
            self._check_reference(project, reference, failed)

    def _check_css(self, project: Path, stylesheet: Path, failed: list[dict[str, str]]) -> None:
        relative = self._relative(project, stylesheet)
        try:
            source = stylesheet.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            failed.append({"file": relative, "message": f"Feuille CSS illisible : {exc}"})
            return
        stripped, structure_error = _strip_css(source)
        if structure_error:
            failed.append({"file": relative, "message": structure_error})
            return
        for match in self._CSS_URL.finditer(stripped):
            self._check_reference(project, _Reference(stylesheet, match.group(2).strip(), "css-url"), failed)
        for match in self._CSS_IMPORT.finditer(stripped):
            self._check_reference(project, _Reference(stylesheet, match.group(1).strip(), "css-import"), failed)

    def _check_javascript(self, project: Path, script: Path, node: str, started: float, timeout: float,
                          failed: list[dict[str, str]]) -> None:
        remaining = timeout - (self._clock() - started)
        if remaining <= 0:
            raise subprocess.TimeoutExpired((node, "--check", str(script)), timeout)
        completed = self._subprocess_run((node, "--check", str(script.resolve())), cwd=project, text=True,
                                        encoding="utf-8", errors="replace", capture_output=True,
                                        timeout=remaining, check=False, shell=False,
                                        env=_node_environment(Path(node)))
        if completed.returncode:
            detail = (completed.stderr or completed.stdout or "Erreur de syntaxe JavaScript.").strip()
            failed.append({"file": self._relative(project, script), "message": detail[:2000]})

    def _require_time(self, started: float, timeout: float) -> None:
        if timeout - (self._clock() - started) <= 0:
            raise subprocess.TimeoutExpired(("devloop-web-static-validator",), timeout)

    def _check_reference(self, project: Path, reference: _Reference, failed: list[dict[str, str]]) -> None:
        value = reference.value.strip()
        try:
            if any(ord(character) < 32 for character in value):
                raise ValueError("caractère de contrôle")
            windows = PureWindowsPath(value)
            if windows.is_absolute() or windows.root or windows.drive:
                raise ValueError("chemin Windows enraciné")
            parsed = urlsplit(value)
        except ValueError:
            failed.append({"file": self._relative(project, reference.source),
                           "message": f"Référence locale malformée : {value}"})
            return
        if not value or value.startswith("#"):
            return
        if parsed.scheme.lower() == "file":
            failed.append({"file": self._relative(project, reference.source),
                           "message": f"Référence locale non sûre : {value}"})
            return
        if parsed.scheme or parsed.netloc:
            return
        local = unquote(parsed.path)
        if not local:
            return
        try:
            candidate = self._safe_reference(project, reference.source.parent, local)
        except (OSError, ValueError):
            candidate = None
        if candidate is None:
            failed.append({"file": self._relative(project, reference.source),
                           "message": f"Référence locale non sûre : {value}"})
        elif self._regular_file(candidate, project) is None:
            failed.append({"file": self._relative(project, reference.source),
                           "message": f"Référence locale introuvable : {value}"})

    @staticmethod
    def _safe_reference(project: Path, parent: Path, value: str) -> Path | None:
        posix, windows = PurePosixPath(value), PureWindowsPath(value)
        if (not value or any(ord(character) < 32 for character in value) or posix.is_absolute() or
                windows.is_absolute() or windows.root or windows.drive or "\\" in value or
                not _reference_components_safe(parent, project, value)):
            return None
        candidate = Path(os.path.normpath(str(parent / value)))
        try:
            candidate.relative_to(project)
        except ValueError:
            return None
        if _has_unsafe_component(candidate, project):
            return None
        try:
            resolved = candidate.resolve(strict=False)
            resolved.relative_to(project.resolve())
        except (OSError, ValueError):
            return None
        return candidate

    @staticmethod
    def _regular_file(path: Path, project: Path) -> Path | None:
        try:
            if _has_unsafe_component(path, project) or not path.is_file():
                return None
            path.resolve().relative_to(project.resolve())
        except (OSError, ValueError):
            return None
        return path

    def _files(self, project: Path, suffixes: set[str]) -> list[Path]:
        result: list[Path] = []
        for directory, names, files in os.walk(project, followlinks=False):
            current = Path(directory)
            names[:] = [name for name in names if not _has_unsafe_component(current / name, project)]
            for name in files:
                path = current / name
                if path.suffix.lower() in suffixes and self._regular_file(path, project) is not None:
                    result.append(path)
        return sorted(result, key=lambda item: self._relative(project, item))

    def _node(self, project: Path) -> str | None:
        if self._node_resolver is None:
            value = shutil.which("node", path=_trusted_path(project))
        else:
            value = self._node_resolver("node")
        if not isinstance(value, str) or not value:
            return None
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            return None
        try:
            resolved = candidate.resolve(strict=True)
            if not resolved.is_file() or _is_within(resolved, project.resolve()):
                return None
        except OSError:
            return None
        return str(resolved)

    @staticmethod
    def _relative(project: Path, path: Path) -> str:
        return path.relative_to(project).as_posix()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _has_unsafe_component(path: Path, project: Path) -> bool:
    """Reject links and Windows reparse points before resolving a path."""
    try:
        relative = path.relative_to(project)
    except ValueError:
        return True
    current = project
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            return False
        attributes = getattr(info, "st_file_attributes", 0)
        if current.is_symlink() or attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
            return True
    return False


def _reference_components_safe(parent: Path, project: Path, value: str) -> bool:
    """Inspect each lexical component before ``..`` normalization can erase it."""
    try:
        parts = list(parent.relative_to(project).parts)
    except ValueError:
        return False
    for part in PurePosixPath(value).parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                return False
            parts.pop()
            continue
        candidate = project.joinpath(*parts, part)
        if _has_unsafe_component(candidate, project):
            return False
        parts.append(part)
    return True


def _trusted_path(project: Path) -> str:
    """Exclude relative and target-controlled entries from executable lookup."""
    entries: list[str] = []
    for raw in os.environ.get("PATH", "").split(os.pathsep):
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_dir() and not _is_within(resolved, project.resolve()):
            entries.append(str(resolved))
    return os.pathsep.join(entries)


def _node_environment(node: Path) -> dict[str, str]:
    """Use a minimal environment; Node preload and module lookup knobs are absent."""
    environment = {"PATH": str(node.parent)}
    if os.name == "nt" and os.environ.get("SYSTEMROOT"):
        environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return environment


def _strip_css(source: str) -> tuple[str, str | None]:
    """Mask comments and quoted strings while checking delimiter balance."""
    result: list[str] = []
    index = 0
    braces = 0
    quote: str | None = None
    while index < len(source):
        character = source[index]
        following = source[index + 1] if index + 1 < len(source) else ""
        if quote:
            result.append(character)
            if character == "\\" and index + 1 < len(source):
                result.append(source[index + 1]); index += 2; continue
            if character == quote:
                quote = None
            index += 1; continue
        if character == "/" and following == "*":
            closing = source.find("*/", index + 2)
            if closing < 0:
                return "".join(result), "Commentaire CSS non terminé."
            result.extend(" " * (closing + 2 - index)); index = closing + 2; continue
        if character in {"'", '"'}:
            quote = character; result.append(character); index += 1; continue
        if character == "{": braces += 1
        elif character == "}":
            braces -= 1
            if braces < 0:
                return "".join(result), "Délimiteur CSS fermant sans bloc ouvrant."
        result.append(character); index += 1
    if quote:
        return "".join(result), "Chaîne CSS non terminée."
    if braces:
        return "".join(result), "Bloc CSS non terminé."
    return "".join(result), None
