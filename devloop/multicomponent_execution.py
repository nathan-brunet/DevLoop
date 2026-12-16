"""Deterministic execution contracts for a validated multi-component task.

This module deliberately contains no agent loop and no Git mutation.  It is
the small bridge between a v2 plan (which is the authority for component
attribution) and the existing V0.2 workflow loop.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .project_config import ProjectComponent, resolve_component_path
from .test_runner import TestReport, TestStatus, evidence_has_effective_validation, project_fingerprint

@dataclass(frozen=True, slots=True)
class ComponentValidation:
    """One fixed, persisted validation configuration for a component."""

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

    @classmethod
    def from_component(cls, component: ProjectComponent) -> "ComponentValidation":
        return cls(component.identifier, component.path, component.test_preset, component.test_backend,
                   component.docker_image, component.docker_memory, component.docker_cpus,
                   component.docker_pids_limit, component.laravel_database_engine, component.mysql_image)

    def as_json(self) -> dict[str, object]:
        value: dict[str, object] = {"id": self.identifier, "path": self.path,
                                    "test_preset": self.test_preset, "test_backend": self.test_backend}
        for key in ("docker_image", "docker_memory", "docker_cpus", "docker_pids_limit",
                    "laravel_database_engine", "mysql_image"):
            item = getattr(self, key)
            if item is not None:
                value[key] = item
        return value


@dataclass(frozen=True, slots=True)
class MultiComponentTaskScope:
    """Immutable task authority reconstructed from v2 plan metadata only."""

    plan_id: str
    task_id: str
    components_fingerprint: str
    scope_kind: str
    component_ids: tuple[str, ...]
    validations: tuple[ComponentValidation, ...]

    def __post_init__(self) -> None:
        if not self.plan_id or not self.task_id or not self.components_fingerprint:
            raise ValueError("multi-component task scope identity is incomplete")
        if self.scope_kind not in {"components", "project"}:
            raise ValueError("multi-component task scope kind is invalid")
        if len(self.component_ids) != len(set(self.component_ids)):
            raise ValueError("multi-component task scope has duplicate component identifiers")
        if self.scope_kind == "components" and not self.component_ids:
            raise ValueError("component task scope requires components")
        if self.scope_kind == "project" and self.component_ids:
            raise ValueError("project task scope cannot name components")
        if not self.validations or len(self.validations) != len({item.identifier for item in self.validations}):
            raise ValueError("multi-component validation scope is incomplete")
        validation_ids = tuple(item.identifier for item in self.validations)
        if self.scope_kind == "components" and set(validation_ids) != set(self.component_ids):
            raise ValueError("multi-component validation scope does not match the declared components")

    @property
    def allowed_paths(self) -> tuple[str, ...]:
        return tuple(item.path for item in self.validations) if self.scope_kind == "components" else ()

    def as_json(self) -> dict[str, object]:
        return {"plan_id": self.plan_id, "task_id": self.task_id,
                "components_fingerprint": self.components_fingerprint, "scope_kind": self.scope_kind,
                "component_ids": list(self.component_ids),
                "validations": [item.as_json() for item in self.validations]}


@dataclass(frozen=True, slots=True)
class ComponentValidationEvidence:
    component_id: str
    path: str
    component_fingerprint: str
    report: TestReport
    durable_report_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.durable_report_sha256 is None:
            try:
                value = hashlib.sha256(self.report.paths.report.read_bytes()).hexdigest()
            except OSError:
                value = None
            object.__setattr__(self, "durable_report_sha256", value)

    @property
    def report_sha256(self) -> str | None:
        """The digest captured at reception, never a new reference."""
        return self.durable_report_sha256

    def as_json(self) -> dict[str, object]:
        return {"component_id": self.component_id, "path": self.path,
                "component_fingerprint": self.component_fingerprint,
                "report": self.report.as_evidence(), "report_path": str(self.report.paths.report),
                "report_sha256": self.report_sha256}

    def provenance_coherent(self, component: ComponentValidation, worktree: Path,
                            expected_image_identity: str | None = None,
                            expected_mysql_image_identity: str | None = None) -> bool:
        """Check one received report before the next component is launched.

        This intentionally says nothing about whether the application passed:
        a durable, correctly attributed failing report is usable by the
        Reviewer and correction loop.  It only rejects substituted, stale or
        technically contradictory evidence.
        """
        if self.component_id != component.identifier or self.path != component.path:
            return False
        try:
            target = resolve_component_path(worktree, component.path)
        except ValueError:
            return False
        report = self.report
        if project_fingerprint(target) != self.component_fingerprint or report.project_fingerprint != self.component_fingerprint:
            return False
        if (report.paths.run_dir.name != report.run_id or report.paths.report != report.paths.run_dir / "report.json" or
                report.stdout_log != report.paths.run_dir / "stdout.log" or report.stderr_log != report.paths.run_dir / "stderr.log"):
            return False
        try:
            if (report.paths.report.is_symlink() or report.stdout_log.is_symlink() or report.stderr_log.is_symlink() or
                    not report.paths.report.is_file() or not report.stdout_log.is_file() or not report.stderr_log.is_file()):
                return False
            if hashlib.sha256(report.paths.report.read_bytes()).hexdigest() != self.durable_report_sha256:
                return False
            durable = json.loads(report.paths.report.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False
        if not isinstance(durable, dict):
            return False
        for key, actual in (("run_id", report.run_id), ("status", report.status), ("command", list(report.command)),
                            ("exit_code", report.exit_code), ("duration_seconds", report.duration_seconds),
                            ("project_fingerprint", report.project_fingerprint), ("technical_profile", report.technical_profile),
                            ("backend", report.backend), ("evidence_kind", report.evidence_kind),
                            ("tests_run", report.tests_run), ("controls_executed", report.controls_executed),
                            ("database_engine", report.database_engine), ("image_identity", report.image_identity),
                            ("mysql_image_identity", report.mysql_image_identity),
                            ("snapshot_fingerprint", report.snapshot_fingerprint), ("isolation", report.isolation),
                            ("cleanup", report.cleanup)):
            if durable.get(key) != actual:
                return False
        if report.technical_profile != component.test_preset or report.backend != component.test_backend:
            return False
        if component.laravel_database_engine is not None and report.database_engine != component.laravel_database_engine:
            return False
        if (component.laravel_database_engine == "mysql" and
                (report.isolation is None or report.isolation.get("database") != "mysql")):
            return False
        if expected_mysql_image_identity is not None and report.mysql_image_identity != expected_mysql_image_identity:
            return False
        if report.status is TestStatus.PASSED and report.exit_code != 0:
            return False
        if report.status is not TestStatus.PASSED and report.exit_code == 0:
            return False
        if component.test_backend == "docker":
            if not report.image_identity or not report.snapshot_fingerprint or report.cleanup != "removed":
                return False
            if expected_image_identity is not None and report.image_identity != expected_image_identity:
                return False
        return True


@dataclass(frozen=True, slots=True)
class ValidationBatch:
    """A set of real TestReports; it is intentionally not a synthetic report."""

    plan_id: str
    task_id: str
    components_fingerprint: str
    worktree_fingerprint: str
    expected_components: tuple[str, ...]
    results: tuple[ComponentValidationEvidence, ...]
    unexecuted: tuple[tuple[str, str], ...] = ()
    workflow_id: str = ""
    iteration: int = 0
    head: str = ""
    branch: str = ""
    expected_image_identities: tuple[tuple[str, str], ...] = ()

    @property
    def status(self) -> TestStatus:
        if self.unexecuted or len(self.results) != len(self.expected_components):
            return TestStatus.ERROR
        statuses = {row.report.status for row in self.results}
        if TestStatus.TIMEOUT in statuses:
            return TestStatus.TIMEOUT
        if TestStatus.ERROR in statuses or TestStatus.UNVERIFIED in statuses:
            return TestStatus.ERROR
        return TestStatus.PASSED if statuses == {TestStatus.PASSED} else TestStatus.FAILED

    @property
    def project_fingerprint(self) -> str:
        """The worktree identity, never a substitute for component evidence."""
        return self.worktree_fingerprint

    @property
    def has_effective_validation(self) -> bool:
        return (self.status is TestStatus.PASSED and not self.unexecuted and
                all(evidence_has_effective_validation(item.report.as_evidence(),
                                                      expected_profile=item.report.technical_profile)
                    for item in self.results))

    def failure_diagnostic(self) -> str:
        """Bounded component-labelled diagnostics, always treated as untrusted."""
        from .test_runner import failure_diagnostic
        chunks: list[str] = []
        remaining = 8_000
        for item in self.results:
            if item.report.status is not TestStatus.FAILED:
                continue
            text = failure_diagnostic(item.report, expected_fingerprint=item.component_fingerprint)
            chunk = f"[{item.component_id}]\n{text}"
            if len(chunk) > remaining:
                chunks.append(chunk[:remaining] + "\n[diagnostic tronqué]")
                break
            chunks.append(chunk); remaining -= len(chunk)
        for identifier, reason in self.unexecuted:
            if remaining <= 0:
                break
            chunk = f"[{identifier} non exécuté] {reason}"
            chunks.append(chunk[:remaining]); remaining -= len(chunk)
        return "\n\n".join(chunks) or "Aucun diagnostic de composant n'est disponible."

    def provenance_coherent(self, scope: MultiComponentTaskScope, worktree: Path) -> bool:
        """Validate durable provenance without conflating it with a passing app."""
        if (self.plan_id != scope.plan_id or self.task_id != scope.task_id or
                self.components_fingerprint != scope.components_fingerprint or
                self.expected_components != tuple(item.identifier for item in scope.validations) or
                self.unexecuted or len(self.results) != len(scope.validations) or
                project_fingerprint(worktree) != self.worktree_fingerprint):
            return False
        if not self.workflow_id or self.iteration <= 0 or not self.head or not self.branch:
            return False
        try:
            from .orchestrator import _git_head, _git_text
            if _git_head(worktree) != self.head or _git_text(worktree, "branch", "--show-current") != self.branch:
                return False
        except ValueError:
            return False
        expected = {item.identifier: item for item in scope.validations}
        expected_images = dict(self.expected_image_identities)
        if len(expected_images) != len(self.expected_image_identities):
            return False
        seen: set[str] = set()
        run_ids: set[str] = set()
        report_paths: set[Path] = set()
        for expected_identifier, evidence in zip(self.expected_components, self.results):
            component = expected.get(evidence.component_id)
            if (component is None or evidence.component_id != expected_identifier or evidence.component_id in seen or
                    evidence.path != component.path):
                return False
            seen.add(evidence.component_id)
            report = evidence.report
            report_path = report.paths.report
            if not evidence.provenance_coherent(component, worktree, expected_images.get(component.identifier)):
                return False
            try:
                canonical_report_path = report_path.resolve()
            except OSError:
                return False
            if (report.run_id in run_ids or
                    canonical_report_path in report_paths):
                return False
            run_ids.add(report.run_id)
            report_paths.add(canonical_report_path)
            if not evidence_has_effective_validation(report.as_evidence(), expected_profile=component.test_preset):
                return False
        return True

    def coherent(self, scope: MultiComponentTaskScope, worktree: Path) -> bool:
        """A checkpoint-ready batch has coherent provenance and effective success."""
        return self.provenance_coherent(scope, worktree) and self.has_effective_validation

    def as_evidence(self) -> dict[str, object]:
        return {"kind": "devloop-multi-component-validation-batch-v1", "plan_id": self.plan_id,
                "task_id": self.task_id, "components_fingerprint": self.components_fingerprint,
                "worktree_fingerprint": self.worktree_fingerprint,
                "workflow_id": self.workflow_id, "iteration": self.iteration,
                "head": self.head, "branch": self.branch,
                "expected_image_identities": dict(self.expected_image_identities),
                "expected_components": list(self.expected_components), "status": self.status,
                "results": [item.as_json() for item in self.results],
                "unexecuted": [{"component_id": key, "reason": reason} for key, reason in self.unexecuted]}


def scope_from_persisted(plan_id: str, task_id: str, task_scope_kind: object, task_component_ids: object,
                         components_fingerprint: object, components: tuple[ProjectComponent, ...]) -> MultiComponentTaskScope:
    """Build a scope without looking at Markdown, TOML, or component names."""
    if not isinstance(task_scope_kind, str) or not isinstance(task_component_ids, tuple):
        raise ValueError("persisted task component attribution is invalid")
    if not isinstance(components_fingerprint, str) or not components_fingerprint:
        raise ValueError("persisted component configuration fingerprint is invalid")
    by_id = {item.identifier: item for item in components}
    selected = tuple(item.identifier for item in components) if task_scope_kind == "project" else task_component_ids
    if any(not isinstance(item, str) or item not in by_id for item in selected):
        raise ValueError("persisted task references an unknown component")
    # Compute the project's canonical topology first, then filter it.  A
    # selected consumer must not receive a newly invented ordering just
    # because its declared provider is not validated by this particular task.
    pending = {item.identifier: set(item.depends_on) for item in components}
    ordered: list[str] = []
    while pending:
        ready = sorted(identifier for identifier, dependencies in pending.items() if not dependencies)
        if not ready:
            raise ValueError("persisted component dependencies are cyclic")
        ordered.extend(ready)
        for identifier in ready:
            del pending[identifier]
        done = set(ready)
        for dependencies in pending.values():
            dependencies.difference_update(done)
    selected_set = set(selected)
    validations = tuple(ComponentValidation.from_component(by_id[item]) for item in ordered if item in selected_set)
    return MultiComponentTaskScope(plan_id, task_id, components_fingerprint, task_scope_kind,
                                   task_component_ids, validations)


def validate_changed_path(scope: MultiComponentTaskScope, relative_path: str) -> bool:
    """Return whether a normalized observed path belongs to the task write scope."""
    path = PurePosixPath(relative_path.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return False
    if scope.scope_kind == "project":
        # A project task may edit a common ancestor (for example
        # services/README.md), but never a file contained in a component.
        return not any(path.parts[:len(PurePosixPath(item.path).parts)] == PurePosixPath(item.path).parts
                       for item in scope.validations)
    return any(path.parts[:len(PurePosixPath(item.path).parts)] == PurePosixPath(item.path).parts
               for item in scope.validations)
