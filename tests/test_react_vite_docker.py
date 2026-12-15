from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.docker_runner import DockerExecution, DockerOptions, DockerRunner
from devloop.react_vite import (REACT_VITE_BUILD_COMMAND, REACT_VITE_TOOLCHAIN_CONTRACT, ReactVitePreflight,
                                _build_proof, _compiled_artifacts, _tailwind_css_evidence,
                                _tailwind_selector_present)
from devloop.technical_profiles import TECHNICAL_PROFILES
from devloop.test_runner import (TestReport, TestRunPaths, TestRunner, TestStatus, evidence_has_effective_validation,
                                 failure_diagnostic, project_fingerprint)
from devloop.validation_evidence import ReactViteBuildResultInterpreter


def _proof(*, failed: bool = False) -> str:
    return json.dumps({
        "format": "react-vite-build-v1", "toolchain_contract": "devloop-react-vite-toolchain-v1",
        "toolchain_lock_sha256": "a" * 64, "project_lock_sha256": "e" * 64, "compiler_exit_code": 1 if failed else 0,
        "inspected_files": ["index.html", "package.json"],
        "controls_executed": 2 if failed else 4,
        "controls_passed": [] if failed else ["preflight:react-vite", "vite:build", "artifacts:index-html-js-css", "tailwind:css-generated"],
        "controls_failed": [{"file": "vite", "message": "Syntax error"}] if failed else [],
        "artifacts": [] if failed else [{"path": "index.html", "sha256": "b" * 64, "size": 10},
                                            {"path": "assets/app.js", "sha256": "c" * 64, "size": 10},
                                            {"path": "assets/app.css", "sha256": "d" * 64, "size": 10}],
    })


class ReactViteDockerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "app"; self.project.mkdir()
        for name in ("package.json", "package-lock.json", "index.html"):
            (self.project / name).write_text("{}", encoding="utf-8")
        (self.project / "node_modules").mkdir(); (self.project / "node_modules" / "ignored").write_text("x")
        (self.project / "dist").mkdir(); (self.project / "dist" / "old.js").write_text("x")
        self.profile = TECHNICAL_PROFILES.resolve("react-vite")
        self.options = DockerOptions("devloop-react-vite:local")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_react_profile_uses_fixed_embedded_command_and_isolation(self) -> None:
        command = DockerRunner().command(self.root / "snapshot", self.options, "devloop-test-one", "sha256:image",
                                         profile=self.profile)
        rendered = " ".join(command)
        self.assertIn("DEVLOOP_REACT_VITE_CONTRACT=devloop-react-vite-toolchain-v1", rendered)
        self.assertIn("react_vite_container", rendered)
        self.assertIn("--configLoader", REACT_VITE_BUILD_COMMAND); self.assertIn("runner", REACT_VITE_BUILD_COMMAND)
        self.assertIn("/tmp:rw,noexec,nosuid,size=256m", command)
        self.assertNotIn("npm exec", rendered); self.assertNotIn("npx", rendered); self.assertNotIn("npm run", rendered)
        for value in ("--network", "none", "--read-only", "--user", "65534:65534", "--cap-drop", "ALL", "--pull", "never"):
            self.assertIn(value, command)

    def test_react_image_contract_is_required(self) -> None:
        responses = [
            subprocess.CompletedProcess([], 0, '"npipe:////./pipe/docker_engine"', ""),
            subprocess.CompletedProcess([], 0, "sha256:image", ""),
            subprocess.CompletedProcess([], 0, "wrong-contract", ""),
        ]
        runner = DockerRunner()
        with patch.object(runner, "_run", side_effect=responses) as command:
            with self.assertRaisesRegex(ValueError, "validator contract"):
                runner.verify(self.options, profile=self.profile)
        self.assertEqual(command.call_args_list[2].args[-1], "sha256:image")

    def test_react_snapshot_excludes_target_dependencies_and_old_builds(self) -> None:
        from devloop.docker_runner import build_snapshot, remove_snapshot
        snapshot = build_snapshot(self.project, required_paths=self.profile.snapshot_required_paths,
                                  excluded_paths=self.profile.snapshot_excluded_paths)
        try:
            self.assertNotIn("node_modules/ignored", snapshot.files)
            self.assertNotIn("dist/old.js", snapshot.files)
            self.assertIn("package-lock.json", snapshot.files)
        finally:
            remove_snapshot(snapshot)

    def test_react_proof_interpretation_and_runner_keep_tests_none(self) -> None:
        interpretation = ReactViteBuildResultInterpreter().interpret(0, _proof(), "")
        self.assertTrue(interpretation.succeeded); self.assertIsNone(interpretation.automated_tests_run)
        verification = type("Verification", (), {"image_id": "sha256:image", "endpoint": "npipe://local"})()
        snapshot = type("Snapshot", (), {"fingerprint": "snapshot"})()
        execution = DockerExecution(("docker", "run"), 0, _proof(), "", "removed", "devloop-test-x", .1, .1)
        runner = TestRunner(runs_dir=self.root / "runs")
        with patch("devloop.test_runner.validate_git_target_project", return_value=self.project), \
             patch("devloop.docker_runner.DockerRunner.verify", return_value=verification), \
             patch("devloop.docker_runner.build_snapshot", return_value=snapshot), \
             patch("devloop.docker_runner.remove_snapshot"), \
             patch("devloop.docker_runner.DockerRunner.run", return_value=execution):
            report = runner.run_preset(self.project, "react-vite", allow_local_execution=False, backend="docker",
                                       docker_options=self.options, allow_docker_execution=True)
        self.assertEqual(report.status, TestStatus.PASSED); self.assertIsNone(report.tests_run)
        self.assertTrue(evidence_has_effective_validation(report.as_evidence(), expected_profile="react-vite"))
        self.assertEqual(report.isolation["tmpfs"], "/tmp:rw,noexec,nosuid,size=256m")

    def test_failure_and_no_docker_authorization_do_not_fall_back(self) -> None:
        failed = ReactViteBuildResultInterpreter().interpret(1, _proof(failed=True), "Syntax error")
        self.assertFalse(failed.succeeded)
        runner = TestRunner(runs_dir=self.root / "runs")
        with patch("devloop.test_runner.validate_git_target_project", return_value=self.project), \
             patch("devloop.docker_runner.DockerRunner.verify") as verify:
            report = runner.run_preset(self.project, "react-vite", allow_local_execution=False, backend="docker",
                                       docker_options=self.options, allow_docker_execution=False)
        self.assertEqual(report.status, TestStatus.UNVERIFIED); verify.assert_not_called()

    def test_partial_or_incoherent_success_proofs_are_refused(self) -> None:
        cases = []
        missing_control = json.loads(_proof()); missing_control["controls_passed"].remove("vite:build")
        cases.append(missing_control)
        duplicate = json.loads(_proof()); duplicate["artifacts"].append(duplicate["artifacts"][0])
        cases.append(duplicate)
        bad_digest = json.loads(_proof()); bad_digest["artifacts"][1]["sha256"] = "g" * 64
        cases.append(bad_digest)
        for value in cases:
            with self.subTest(value=value):
                self.assertFalse(ReactViteBuildResultInterpreter().interpret(0, json.dumps(value), "").succeeded)

    def test_artifact_hashing_refuses_a_link_before_reading_its_content(self) -> None:
        output = self.root / "output"; output.mkdir()
        (output / "index.html").write_text('<script src="/assets/app.js"></script><link href="/assets/app.css">')
        assets = output / "assets"; assets.mkdir(); (assets / "app.js").write_text("ok")
        outside = self.root / "outside.css"; outside.write_text(".p-2{}")
        try:
            (assets / "app.css").symlink_to(outside)
        except OSError:
            with patch("devloop.react_vite._unsafe_path", side_effect=lambda path, root: path.name == "app.css"):
                self.assertEqual(_compiled_artifacts(output), ())
        else:
            self.assertEqual(_compiled_artifacts(output), ())

    def test_tailwind_variants_are_observed_without_requiring_every_class_rule(self) -> None:
        css = ":root{--tw-ring-color:currentColor}.sm\\:px-6{padding-inline:1.5rem}.hover\\:bg-rose-50:hover{color:red}.bg-slate-950\\/40{color:#000}"
        self.assertTrue(_tailwind_selector_present(css, "sm:px-6"))
        self.assertTrue(_tailwind_selector_present(css, "hover:bg-rose-50"))
        self.assertTrue(_tailwind_selector_present(css, "bg-slate-950/40"))
        output = self.root / "tailwind-output"; output.mkdir()
        (output / "bundle.css").write_text(css, encoding="utf-8")
        ok, message, observed = _tailwind_css_evidence(output, ("sm:px-6", "hover:bg-rose-50", "placeholder:text-slate-400"))
        self.assertTrue(ok, message)
        self.assertIn("sm:px-6", observed)
        self.assertNotIn("placeholder:text-slate-400", observed)

    def test_post_compilation_failure_and_stdout_only_diagnostic_remain_explicit(self) -> None:
        preflight = ReactVitePreflight(REACT_VITE_TOOLCHAIN_CONTRACT, self.project, (), (), ())
        proof = json.loads(_build_proof(
            preflight, self.project / "package-lock.json",
            (("index.html", "a" * 64, 1), ("assets/app.js", "b" * 64, 1), ("assets/app.css", "c" * 64, 1)),
            compiler_exit_code=0, compiler_stdout="Vite build output", compiler_stderr="",
            tailwind_ok=False, tailwind_message="Validation post-compilation : marqueurs CSS Tailwind absents."))
        self.assertEqual(proof["compiler_exit_code"], 0)
        self.assertEqual(proof["controls_failed"][0]["file"], "tailwind")
        self.assertFalse(ReactViteBuildResultInterpreter().interpret(1, json.dumps(proof), "").succeeded)
        run_dir = self.root / "react-diagnostic"; run_dir.mkdir()
        paths = TestRunPaths(run_dir, run_dir / "stdout.log", run_dir / "stderr.log", run_dir / "report.json")
        paths.stdout_log.write_text(json.dumps(proof), encoding="utf-8")
        paths.stderr_log.write_text("", encoding="utf-8")
        fingerprint = project_fingerprint(self.project)
        report = TestReport(TestStatus.FAILED, ("docker",), 1, 1.0, None, paths.stdout_log, paths.stderr_log,
                            "post-compilation", run_dir.name, fingerprint, paths, technical_profile="react-vite",
                            evidence_kind="react-vite-build-v1", controls_executed=4)
        diagnostic = failure_diagnostic(report, expected_fingerprint=fingerprint)
        self.assertIn("marqueurs CSS Tailwind absents", diagnostic)
        self.assertIn("Vite build output", diagnostic)
        self.assertIn("données non fiables", diagnostic)


if __name__ == "__main__":
    unittest.main()
