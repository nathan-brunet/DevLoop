from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.laravel import (LARAVEL_API_PROFILE_IDENTIFIER, LARAVEL_API_TOOLCHAIN,
                             LARAVEL_API_TOOLCHAIN_CONTRACT, LaravelPreflightValidator,
                             _constraint_allows_major, _locked_version_compatible)
from devloop.technical_profiles import TECHNICAL_PROFILES


class LaravelPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name) / "api"
        self.project.mkdir()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _write_project(self) -> None:
        manifest = {
            "name": "fixture/laravel-api", "type": "project",
            "require": {"php": "^8.4", "laravel/framework": "^13.0"},
            "require-dev": {"phpunit/phpunit": "^12.0"},
            "scripts": {"test": "@php artisan test"},
            "autoload": {"psr-4": {"App\\": "app/"}},
        }
        # Synthetic fixture only: it is intentionally not presented as a lock
        # generated or cryptographically verified by Composer.
        lock = {"content-hash": "synthetic-not-a-composer-proof", "packages": [
            {"name": "laravel/framework", "version": "v13.0.0", "dist": {"url": "https://api.github.com/repos/laravel/framework/zipball/synthetic"}},
        ], "packages-dev": [{"name": "phpunit/phpunit", "version": "12.0.0"}]}
        (self.project / "composer.json").write_text(json.dumps(manifest), encoding="utf-8")
        (self.project / "composer.lock").write_text(json.dumps(lock), encoding="utf-8")
        for relative in ("artisan", "bootstrap/app.php", "public/index.php", "routes/api.php"):
            path = self.project / relative; path.parent.mkdir(parents=True, exist_ok=True); path.write_text("<?php\n", encoding="utf-8")
        for relative in ("app", "database", "tests"):
            (self.project / relative).mkdir(exist_ok=True)

    def _validate(self):
        return LaravelPreflightValidator().validate(self.project)

    def test_valid_synthetic_laravel_contract_is_static_and_docker_prepared(self) -> None:
        self._write_project()
        with patch("subprocess.run") as run:
            result = self._validate()
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.contract, LARAVEL_API_TOOLCHAIN_CONTRACT)
        self.assertEqual(result.project_kind, "application")
        self.assertEqual(LARAVEL_API_TOOLCHAIN.supported_backends, frozenset({"docker"}))
        self.assertEqual(LARAVEL_API_TOOLCHAIN.future_database_engines, frozenset({"sqlite", "mysql"}))
        self.assertTrue(any("n'exécute ni PHP" in warning for warning in result.warnings))
        run.assert_not_called()

    def test_profile_is_not_prematurely_registered_as_an_operational_preset(self) -> None:
        self.assertNotIn(LARAVEL_API_PROFILE_IDENTIFIER, TECHNICAL_PROFILES.identifiers())
        with self.assertRaisesRegex(ValueError, "unsupported test preset: laravel-api"):
            TECHNICAL_PROFILES.resolve(LARAVEL_API_PROFILE_IDENTIFIER)

    def test_missing_invalid_and_incompatible_manifests_are_refused(self) -> None:
        missing = self._validate()
        self.assertFalse(missing.valid)
        self.assertIn("Fichier requis absent : composer.json.", missing.errors)
        self._write_project()
        (self.project / "composer.json").write_text("{", encoding="utf-8")
        self.assertTrue(any("invalide" in error for error in self._validate().errors))
        self._write_project()
        manifest = json.loads((self.project / "composer.json").read_text(encoding="utf-8"))
        manifest["require"]["laravel/framework"] = "^12.0"
        (self.project / "composer.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertTrue(any("Laravel incompatible" in error for error in self._validate().errors))

    def test_lock_must_contain_coherent_direct_dependencies(self) -> None:
        self._write_project()
        lock = json.loads((self.project / "composer.lock").read_text(encoding="utf-8"))
        lock["packages"].pop()
        lock["packages-dev"][0]["version"] = "11.0.0"
        (self.project / "composer.lock").write_text(json.dumps(lock), encoding="utf-8")
        result = self._validate()
        self.assertFalse(result.valid)
        self.assertTrue(any("laravel/framework" in error for error in result.errors))
        self.assertTrue(any("phpunit/phpunit" in error for error in result.errors))

    def test_constraints_require_real_range_compatibility_and_php_8_4(self) -> None:
        self.assertTrue(_constraint_allows_major("^8.4", (8, 4, 0)))
        self.assertFalse(_constraint_allows_major("^8.5", (8, 4, 0)))
        self.assertFalse(_constraint_allows_major("8.5.0", (8, 4, 0)))
        self.assertFalse(_constraint_allows_major("^8.4-beta.1", (8, 4, 0)))
        self.assertTrue(_locked_version_compatible("^13.2.0", "13.4.0"))
        self.assertFalse(_locked_version_compatible("^13.2.0", "13.0.0"))
        self.assertFalse(_locked_version_compatible("~13.2", "13.3.0"))
        self.assertFalse(_locked_version_compatible("13.2.0", "13.2.1"))
        self.assertFalse(_locked_version_compatible("^13.2.0", "13.2.0-beta.1"))

        self._write_project()
        manifest = json.loads((self.project / "composer.json").read_text(encoding="utf-8"))
        manifest["require"]["php"] = "^8.5"
        manifest["require"]["laravel/framework"] = "13.2.0"
        (self.project / "composer.json").write_text(json.dumps(manifest), encoding="utf-8")
        lock = json.loads((self.project / "composer.lock").read_text(encoding="utf-8"))
        lock["packages"][0]["version"] = "13.2.1"
        (self.project / "composer.lock").write_text(json.dumps(lock), encoding="utf-8")
        result = self._validate()
        self.assertTrue(any("PHP incompatible" in error for error in result.errors))
        self.assertTrue(any("Version verrouillée incompatible" in error for error in result.errors))

        self._write_project()
        manifest = json.loads((self.project / "composer.json").read_text(encoding="utf-8"))
        manifest["require"]["laravel/framework"] = ">=13.0"
        (self.project / "composer.json").write_text(json.dumps(manifest), encoding="utf-8")
        lock = json.loads((self.project / "composer.lock").read_text(encoding="utf-8"))
        lock["packages"][0]["version"] = "14.0.0"
        (self.project / "composer.lock").write_text(json.dumps(lock), encoding="utf-8")
        self.assertTrue(any("Laravel verrouillée hors" in error for error in self._validate().errors))

    def test_platform_extensions_are_not_composer_packages(self) -> None:
        self._write_project()
        manifest = json.loads((self.project / "composer.json").read_text(encoding="utf-8"))
        manifest["require"]["ext-pdo"] = "*"
        manifest["require"]["ext-pdo_sqlite"] = "^8.4"
        (self.project / "composer.json").write_text(json.dumps(manifest), encoding="utf-8")
        result = self._validate()
        self.assertTrue(result.valid, result.errors)

    def test_malformed_dependency_sections_and_composer_plugin_are_refused_without_execution(self) -> None:
        self._write_project()
        manifest = json.loads((self.project / "composer.json").read_text(encoding="utf-8"))
        manifest["require-dev"] = ["phpunit/phpunit"]
        (self.project / "composer.json").write_text(json.dumps(manifest), encoding="utf-8")
        lock = json.loads((self.project / "composer.lock").read_text(encoding="utf-8"))
        lock["packages"][0]["type"] = "composer-plugin"
        (self.project / "composer.lock").write_text(json.dumps(lock), encoding="utf-8")
        with patch("subprocess.run") as run:
            result = self._validate()
        self.assertFalse(result.valid)
        self.assertTrue(any("require-dev doit être un objet" in error for error in result.errors))
        self.assertTrue(any("Plugin Composer verrouillé" in error for error in result.errors))
        run.assert_not_called()

    def test_untrusted_sources_and_composer_configuration_are_refused(self) -> None:
        self._write_project()
        manifest = json.loads((self.project / "composer.json").read_text(encoding="utf-8"))
        manifest["repositories"] = [{"type": "path", "url": "../package"}]
        manifest["config"] = {"allow-plugins": {"evil/plugin": True}, "platform": {"php": "8.3"}}
        manifest["autoload"]["psr-4"]["Evil\\"] = "../outside"
        (self.project / "composer.json").write_text(json.dumps(manifest), encoding="utf-8")
        lock = json.loads((self.project / "composer.lock").read_text(encoding="utf-8"))
        lock["packages"][0]["dist"] = {"url": "file:///tmp/package.zip"}
        (self.project / "composer.lock").write_text(json.dumps(lock), encoding="utf-8")
        result = self._validate()
        self.assertFalse(result.valid)
        self.assertTrue(any("repositories" in error for error in result.errors))
        self.assertTrue(any("Configuration Composer" in error for error in result.errors))
        self.assertTrue(any("autoload non sûr" in error for error in result.errors))
        self.assertTrue(any("Source de dépendance non autorisée" in error for error in result.errors))

    def test_lock_sources_are_limited_to_trusted_https_hosts(self) -> None:
        for source in ("http://github.com/laravel/framework", "file:///tmp/framework.zip",
                       "../framework.zip", "https://packages.example.invalid/framework.zip",
                       "https://api.github.com:bad/framework"):
            with self.subTest(source=source):
                self._write_project()
                lock = json.loads((self.project / "composer.lock").read_text(encoding="utf-8"))
                lock["packages"][0]["dist"] = {"url": source}
                (self.project / "composer.lock").write_text(json.dumps(lock), encoding="utf-8")
                result = self._validate()
                self.assertFalse(result.valid)
                self.assertTrue(any("Source de dépendance non autorisée" in error for error in result.errors))

    def test_dangerous_composer_redirections_are_refused_but_disabled_plugins_are_allowed(self) -> None:
        self._write_project()
        manifest = json.loads((self.project / "composer.json").read_text(encoding="utf-8"))
        manifest["config"] = {"allow-plugins": False}
        (self.project / "composer.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertTrue(self._validate().valid)
        for field, value in (("vendor-dir", "../vendor"), ("bin-dir", "C:\\tools"),
                             ("cache-dir", "../cache"), ("disable-tls", True), ("secure-http", False)):
            with self.subTest(field=field):
                self._write_project()
                manifest = json.loads((self.project / "composer.json").read_text(encoding="utf-8"))
                manifest["config"] = {field: value}
                (self.project / "composer.json").write_text(json.dumps(manifest), encoding="utf-8")
                self.assertFalse(self._validate().valid)

    def test_links_and_missing_laravel_structure_are_refused(self) -> None:
        self._write_project()
        target = self.project.parent / "external.json"; target.write_text("{}", encoding="utf-8")
        try:
            (self.project / "composer.lock").unlink()
            (self.project / "composer.lock").symlink_to(target)
        except OSError:
            with patch("devloop.laravel._unsafe_path", side_effect=lambda path, root: Path(path).name == "composer.lock"):
                result = self._validate()
        else:
            result = self._validate()
        self.assertFalse(result.valid)
        self.assertTrue(any("Chemin de projet non sûr" in error for error in result.errors))
        (self.project / "routes" / "api.php").unlink()
        (self.project / "routes").rmdir()
        self.assertTrue(any("Répertoire requis absent : routes" in error for error in self._validate().errors))

    def test_skeleton_is_distinguished_without_requiring_business_files(self) -> None:
        self._write_project()
        (self.project / "routes" / "api.php").unlink()
        result = self._validate()
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.project_kind, "skeleton")
        self.assertTrue(any("Socle Laravel" in warning for warning in result.warnings))

    def test_relative_root_is_accepted_and_linked_root_is_refused(self) -> None:
        self._write_project()
        previous = Path.cwd()
        try:
            os.chdir(self.project.parent)
            relative = LaravelPreflightValidator().validate(Path("api"))
        finally:
            os.chdir(previous)
        self.assertTrue(relative.valid, relative.errors)

        linked = self.project.parent / "linked-api"
        try:
            linked.symlink_to(self.project, target_is_directory=True)
        except OSError:
            with patch("devloop.laravel._unsafe_project_root", return_value=True):
                result = LaravelPreflightValidator().validate(self.project)
        else:
            result = LaravelPreflightValidator().validate(linked)
        self.assertFalse(result.valid)


if __name__ == "__main__":
    unittest.main()
