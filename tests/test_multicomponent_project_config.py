from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from devloop.__main__ import main
from devloop.project_config import load_profiles, profile, resolve_component_path


class MultiComponentProjectConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.project = self.root / "application"
        for directory in ("backend", "frontend", "python", "site", "one", "two", "nested/child"):
            (self.project / directory).mkdir(parents=True, exist_ok=True)
        (self.project / "TASK.md").write_text("# task\n", encoding="utf-8")
        self.config = self.root / "devloop.toml"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _write(self, body: str) -> None:
        self.config.write_text(
            "[projects.fullstack]\nproject = \"application\"\ntask = \"TASK.md\"\n"
            "workspace = \"worktree\"\ncheckpoint = true\nmax_corrections = 2\ntimeout = 600\ntest_timeout = 300\n"
            + body,
            encoding="utf-8",
        )

    @staticmethod
    def _component(identifier: str, path: str, preset: str, backend: str, extra: str = "") -> str:
        return (f"\n[projects.fullstack.components.{identifier}]\npath = \"{path}\"\n"
                f"test_preset = \"{preset}\"\ntest_backend = \"{backend}\"\n{extra}")

    def _valid_fullstack(self, *, mysql: bool = False, reverse: bool = False) -> str:
        database = ("laravel_database_engine = \"mysql\"\nmysql_image = \"mysql:8.4\"\n"
                    if mysql else "laravel_database_engine = \"sqlite\"\n")
        backend = self._component("backend", "backend", "laravel-api", "docker",
                                  "docker_image = \"devloop-laravel-api:local\"\n" + database)
        frontend = self._component("frontend", "frontend", "react-vite", "docker",
                                   "docker_image = \"devloop-react-vite:local\"\ndepends_on = [\"backend\"]\n")
        return frontend + backend if reverse else backend + frontend

    def test_loads_laravel_sqlite_react_and_preserves_global_values(self) -> None:
        self._write(self._valid_fullstack())
        item = profile("fullstack", self.config)

        self.assertTrue(item.is_multi_component)
        self.assertEqual([component.identifier for component in item.topological_components()], ["backend", "frontend"])
        self.assertEqual(item.components[0].path, "backend")
        self.assertEqual(item.components[0].laravel_database_engine, "sqlite")
        self.assertEqual(item.values["workspace"], "worktree")
        self.assertNotIn("components", item.values)
        with self.assertRaises(TypeError):
            item.values["timeout"] = 1  # type: ignore[index]
        payload = item.as_json()
        self.assertEqual(json.loads(json.dumps(payload)), payload)
        self.assertEqual(payload["components"][0]["id"], "backend")

    def test_loads_laravel_mysql_and_reusable_relative_resolution(self) -> None:
        self._write(self._valid_fullstack(mysql=True))
        item = profile("fullstack", self.config)
        backend = item.topological_components()[0]
        self.assertEqual(backend.laravel_database_engine, "mysql")
        self.assertEqual(backend.mysql_image, "mysql:8.4")
        self.assertEqual(resolve_component_path(self.project, backend.path), self.project / "backend")
        worktree = self.root / "worktree"
        (worktree / "backend").mkdir(parents=True)
        self.assertEqual(resolve_component_path(worktree, backend.path), worktree / "backend")

    def test_accepts_local_python_and_web_components_and_same_preset(self) -> None:
        body = self._component("api", "python", "python-unittest", "local")
        body += self._component("site", "site", "web-static", "local", "depends_on = [\"api\"]\n")
        body += self._component("other", "one", "python-unittest", "local")
        self._write(body)
        item = profile("fullstack", self.config)
        self.assertEqual([component.identifier for component in item.topological_components()], ["api", "other", "site"])
        self.assertEqual(item.components[0].test_backend, "local")

    def test_single_component_is_still_multi_component_contract(self) -> None:
        self._write(self._component("site", "site", "web-static", "local"))
        item = profile("fullstack", self.config)
        self.assertTrue(item.is_multi_component)
        self.assertEqual(len(item.components), 1)

    def test_topological_order_is_independent_of_toml_table_order(self) -> None:
        self._write(self._valid_fullstack(reverse=True))
        item = profile("fullstack", self.config)
        self.assertEqual([component.identifier for component in item.topological_components()], ["backend", "frontend"])

    def test_rejects_empty_components_and_root_technical_mixing(self) -> None:
        self._write("\n[projects.fullstack.components]\n")
        with self.assertRaisesRegex(ValueError, "non-empty"):
            load_profiles(self.config)
        self._write("components = \"not-a-table\"\n")
        with self.assertRaisesRegex(ValueError, "non-empty"):
            load_profiles(self.config)
        self._write("test_preset = \"python-unittest\"\n" + self._component("site", "site", "web-static", "local"))
        with self.assertRaisesRegex(ValueError, "cannot mix"):
            load_profiles(self.config)

    def test_rejects_component_identifiers_keys_presets_and_backends(self) -> None:
        self._write("\n[projects.fullstack.components.\"bad id\"]\npath = \"site\"\n"
                    "test_preset = \"web-static\"\ntest_backend = \"local\"\n")
        with self.assertRaisesRegex(ValueError, "identifier"):
            load_profiles(self.config)
        self._write(self._component("Site", "site", "web-static", "local") +
                    self._component("site", "one", "web-static", "local"))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            load_profiles(self.config)
        self._write(self._component("site", "site", "unknown", "local"))
        with self.assertRaisesRegex(ValueError, "unsupported"):
            load_profiles(self.config)
        self._write(self._component("site", "site", "react-vite", "local"))
        with self.assertRaisesRegex(ValueError, "test_backend"):
            load_profiles(self.config)
        self._write(self._component("site", "site", "web-static", "local", "command = \"unsafe\"\n"))
        with self.assertRaisesRegex(ValueError, "unknown component"):
            load_profiles(self.config)

    def test_rejects_docker_and_laravel_option_mismatches(self) -> None:
        self._write(self._component("site", "site", "web-static", "docker"))
        with self.assertRaisesRegex(ValueError, "docker_image"):
            load_profiles(self.config)
        self._write(self._component("site", "site", "web-static", "local", "docker_image = \"image\"\n"))
        with self.assertRaisesRegex(ValueError, "Docker options"):
            load_profiles(self.config)
        self._write(self._component("api", "backend", "laravel-api", "docker", "docker_image=\"image\"\n"))
        with self.assertRaisesRegex(ValueError, "laravel_database_engine"):
            load_profiles(self.config)
        self._write(self._component("api", "backend", "laravel-api", "docker",
                                    "docker_image=\"image\"\nlaravel_database_engine=\"mysql\"\n"))
        with self.assertRaisesRegex(ValueError, "mysql_image"):
            load_profiles(self.config)
        self._write(self._component("site", "site", "web-static", "local",
                                    "laravel_database_engine=\"sqlite\"\n"))
        with self.assertRaisesRegex(ValueError, "Laravel"):
            load_profiles(self.config)

    def test_rejects_invalid_toml_value_types_and_non_finite_timeouts(self) -> None:
        self._write("mode = []\n" + self._component("site", "site", "web-static", "local"))
        with self.assertRaisesRegex(ValueError, "invalid mode"):
            load_profiles(self.config)
        self._write(self._component("site", "site", "web-static", "local"))
        self.config.write_text(self.config.read_text(encoding="utf-8").replace(
            'workspace = "worktree"', "workspace = { invalid = true }"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid workspace"):
            load_profiles(self.config)
        self._write(self._component("site", "site", "web-static", "local"))
        self.config.write_text(self.config.read_text(encoding="utf-8").replace("timeout = 600", "timeout = nan"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "timeout"):
            load_profiles(self.config)
        self._write("run_timeout = inf\n" + self._component("site", "site", "web-static", "local"))
        with self.assertRaisesRegex(ValueError, "run_timeout"):
            load_profiles(self.config)
        self._write(self._component("api", "backend", "laravel-api", "docker",
                                    "docker_image=\"image\"\nlaravel_database_engine=[]\n"))
        with self.assertRaisesRegex(ValueError, "laravel_database_engine"):
            load_profiles(self.config)
        self.config.write_text("[projects.legacy]\nproject=\"application\"\ntask=\"TASK.md\"\n"
                               "test_backend=[]\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "test_backend"):
            load_profiles(self.config)

    def test_cli_reports_invalid_configuration_without_traceback(self) -> None:
        self._write("mode = []\n" + self._component("site", "site", "web-static", "local"))
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["projects", "--config", str(self.config), "validate", "fullstack"]), 1)
        self.assertIn("Configuration projet invalide", output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())

    def test_rejects_unsafe_missing_colliding_and_nested_paths(self) -> None:
        for unsafe in (".", "../outside", "/tmp/site", r"C:\\site", r"\\server\\share", ".git", "missing", "site//nested", "site/./nested",
                       "backend.", "backend ", ".git.", "nested/.git ", "backend:stream", "con", "COM1.txt", "lpt9.log"):
            self._write(self._component("site", unsafe, "web-static", "local"))
            with self.assertRaises(ValueError, msg=unsafe):
                load_profiles(self.config)
        self._write(self._component("one", "site", "web-static", "local") +
                    self._component("two", "SITE", "web-static", "local"))
        with self.assertRaisesRegex(ValueError, "overlap"):
            load_profiles(self.config)

    def test_rejects_file_as_component_directory_and_duplicate_dependencies(self) -> None:
        (self.project / "not-a-directory").write_text("fixture", encoding="utf-8")
        self._write(self._component("file", "not-a-directory", "web-static", "local"))
        with self.assertRaisesRegex(ValueError, "safe existing"):
            load_profiles(self.config)
        self._write(self._component("one", "one", "web-static", "local") +
                    self._component("two", "two", "web-static", "local", "depends_on=[\"one\", \"one\"]\n"))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            load_profiles(self.config)
        self._write(self._component("one", "nested", "web-static", "local") +
                    self._component("two", "nested/child", "web-static", "local"))
        with self.assertRaisesRegex(ValueError, "overlap"):
            load_profiles(self.config)

    def test_rejects_symlink_components_when_supported(self) -> None:
        link = self.project / "linked"
        try:
            os.symlink(self.project / "site", link, target_is_directory=True)
        except (NotImplementedError, OSError):
            self.skipTest("symbolic links are unavailable for this test account")
        self._write(self._component("site", "linked", "web-static", "local"))
        with self.assertRaisesRegex(ValueError, "safe existing"):
            load_profiles(self.config)

    @unittest.skipUnless(os.name == "nt", "Windows junctions are Windows-specific")
    def test_rejects_junction_component_when_creation_is_permitted(self) -> None:
        junction = self.project / "junction"
        created = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(self.project / "site")],
                                 capture_output=True, text=True, check=False)
        if created.returncode != 0:
            self.skipTest("junction creation is unavailable for this test account")
        try:
            self._write(self._component("site", "junction", "web-static", "local"))
            with self.assertRaisesRegex(ValueError, "safe existing"):
                load_profiles(self.config)
        finally:
            if junction.exists():
                junction.rmdir()

    def test_rejects_unknown_duplicate_self_and_cyclic_dependencies(self) -> None:
        self._write(self._component("site", "site", "web-static", "local", "depends_on=[\"missing\"]\n"))
        with self.assertRaisesRegex(ValueError, "unknown component dependency"):
            load_profiles(self.config)
        self._write(self._component("site", "site", "web-static", "local", "depends_on=[\"site\"]\n"))
        with self.assertRaisesRegex(ValueError, "cannot depend"):
            load_profiles(self.config)
        self._write(self._component("one", "one", "web-static", "local", "depends_on=[\"two\"]\n") +
                    self._component("two", "two", "web-static", "local", "depends_on=[\"one\"]\n"))
        with self.assertRaisesRegex(ValueError, "cyclic"):
            load_profiles(self.config)

    def test_projects_cli_consults_components_and_run_refuses_before_side_effects(self) -> None:
        self._write(self._valid_fullstack())
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["projects", "--config", str(self.config), "show", "fullstack"]), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual([item["id"] for item in payload["components"]], ["backend", "frontend"])
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["projects", "--config", str(self.config), "list"]), 0)
        self.assertIn("composants=backend,frontend", output.getvalue())
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["projects", "--config", str(self.config), "validate", "fullstack"]), 0)
        self.assertEqual(json.loads(output.getvalue())["components"][1]["id"], "frontend")
        output = StringIO()
        with redirect_stdout(output), patch("devloop.__main__.Orchestrator", side_effect=AssertionError("must not run")):
            self.assertEqual(main(["run", "--profile", "fullstack", "--config", str(self.config)]), 2)
        self.assertIn("consultative only", output.getvalue())

    def test_legacy_profile_and_no_implicit_authorization_remain_unchanged(self) -> None:
        self.config.write_text("[projects.legacy]\nproject=\"application\"\ntask=\"TASK.md\"\n"
                               "test_preset=\"python-unittest\"\ntest_backend=\"local\"\n", encoding="utf-8")
        item = profile("legacy", self.config)
        self.assertFalse(item.is_multi_component)
        self.assertEqual(item.values["test_preset"], "python-unittest")
        self.config.write_text("[projects.bad]\nproject=\"application\"\ntask=\"TASK.md\"\n"
                               "allow_docker_test_execution=true\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unknown"):
            load_profiles(self.config)


if __name__ == "__main__":
    unittest.main()
