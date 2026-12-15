from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.react_vite import (
    REACT_VITE_BUILD_COMMAND,
    REACT_VITE_TOOLCHAIN,
    REACT_VITE_TOOLCHAIN_CONTRACT,
    ReactVitePreflightValidator,
    _locked_version_compatible,
)
from devloop.technical_profiles import TECHNICAL_PROFILES


class ReactVitePreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name) / "app"
        self.project.mkdir()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _write_project(self) -> None:
        dependencies = {"react": "^19.0.0", "react-dom": "^19.0.0"}
        development = {"vite": "^6.0.0", "tailwindcss": "^4.0.0", "@vitejs/plugin-react": "^4.0.0", "@tailwindcss/vite": "^4.0.0"}
        manifest = {"name": "fixture", "private": True, "dependencies": dependencies,
                    "devDependencies": development, "scripts": {"build": "echo invoked > script-side-effect"}}
        packages = {"": {"dependencies": dependencies, "devDependencies": development}}
        for name in {*dependencies, *development}:
            requested = (dependencies | development)[name].lstrip("^~")
            # Synthetic shape inspired by npm locks; it is not a verified lock.
            packages[f"node_modules/{name}"] = {
                "version": requested,
                "resolved": f"https://registry.npmjs.org/{name}/-/{name.rsplit('/', 1)[-1]}-{requested}.tgz",
                "integrity": "sha512-synthetic-not-a-trust-proof",
            }
        lock = {"name": "fixture", "lockfileVersion": 3, "packages": packages}
        (self.project / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
        (self.project / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
        (self.project / "index.html").write_text('<!doctype html><script type="module" src="/src/main.jsx"></script>', encoding="utf-8")
        (self.project / "vite.config.js").write_text("export default {}", encoding="utf-8")
        (self.project / "src").mkdir(exist_ok=True)
        (self.project / "src" / "main.jsx").write_text("export default null", encoding="utf-8")
        (self.project / "src" / "index.css").write_text('@import "tailwindcss";', encoding="utf-8")

    def _validate(self):
        return ReactVitePreflightValidator().validate(self.project)

    def test_conforming_project_has_non_executing_docker_toolchain_contract(self) -> None:
        self._write_project()
        result = self._validate()
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.contract, REACT_VITE_TOOLCHAIN_CONTRACT)
        self.assertEqual(REACT_VITE_TOOLCHAIN.supported_backends, frozenset({"docker"}))
        self.assertEqual(REACT_VITE_BUILD_COMMAND[:2], ("/opt/devloop-toolchain/node_modules/.bin/vite", "build"))
        self.assertIn("src/main.jsx", result.inspected_files)
        self.assertIn("ne sont ni lus", result.warnings[0])
        self.assertFalse((self.project / "script-side-effect").exists())

    def test_missing_or_invalid_manifest_and_lock_are_refused(self) -> None:
        missing = self._validate()
        self.assertFalse(missing.valid)
        self.assertIn("Fichier requis absent : package.json.", missing.errors)
        self._write_project()
        (self.project / "package.json").write_text("{", encoding="utf-8")
        invalid = self._validate()
        self.assertFalse(invalid.valid)
        self.assertTrue(any("package.json est invalide" in error for error in invalid.errors))
        self._write_project()
        lock = json.loads((self.project / "package-lock.json").read_text(encoding="utf-8"))
        lock["packages"][""]["dependencies"]["react"] = "^18.0.0"
        (self.project / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
        incoherent = self._validate()
        self.assertTrue(any("ne correspond pas exactement" in error for error in incoherent.errors))

    def test_unsupported_and_dangerous_dependencies_are_refused(self) -> None:
        self._write_project()
        manifest = json.loads((self.project / "package.json").read_text(encoding="utf-8"))
        manifest["dependencies"]["left-pad"] = "^1.3.0"
        manifest["devDependencies"]["vite"] = "file:../vite"
        (self.project / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
        lock = json.loads((self.project / "package-lock.json").read_text(encoding="utf-8"))
        lock["packages"]["node_modules/react"]["resolved"] = "git+https://example.invalid/react.git"
        (self.project / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
        result = self._validate()
        self.assertFalse(result.valid)
        self.assertTrue(any("non autorisée" in error for error in result.errors))
        self.assertTrue(any("Version de dépendance" in error for error in result.errors))
        self.assertTrue(any("Source de dépendance non prise en charge" in error for error in result.errors))

    def test_official_resolved_urls_are_accepted_but_untrusted_sources_are_refused(self) -> None:
        self._write_project()
        valid = self._validate()
        self.assertTrue(valid.valid, valid.errors)
        lock = json.loads((self.project / "package-lock.json").read_text(encoding="utf-8"))
        lock["packages"]["node_modules/react"]["resolved"] = "https://registry.npmjs.org.evil.invalid/react.tgz"
        lock["packages"]["node_modules/react-dom"]["resolved"] = "https://user:secret@registry.npmjs.org/react-dom.tgz"
        lock["packages"]["node_modules/vite"]["resolved"] = "file:../vite"
        (self.project / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
        rejected = self._validate()
        self.assertFalse(rejected.valid)
        self.assertGreaterEqual(sum("Source de dépendance non prise en charge" in error for error in rejected.errors), 3)

    def test_lock_requires_exact_root_sections_supported_versions_and_direct_versions(self) -> None:
        self._write_project()
        lock = json.loads((self.project / "package-lock.json").read_text(encoding="utf-8"))
        lock["lockfileVersion"] = 1
        lock["packages"][""]["dependencies"]["unexpected"] = "^1.0.0"
        lock["packages"]["node_modules/react"]["version"] = "18.0.0"
        (self.project / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
        result = self._validate()
        self.assertFalse(result.valid)
        self.assertTrue(any("v2 ou v3" in error for error in result.errors))

        self._write_project()
        lock = json.loads((self.project / "package-lock.json").read_text(encoding="utf-8"))
        lock["packages"][""]["dependencies"]["unexpected"] = "^1.0.0"
        lock["packages"]["node_modules/react"]["version"] = "18.0.0"
        (self.project / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
        result = self._validate()
        self.assertTrue(any("ne correspond pas exactement" in error for error in result.errors))
        self.assertTrue(any("Version verrouillée incompatible" in error for error in result.errors))

    def test_unsupported_graph_features_and_malformed_lock_fields_are_refused(self) -> None:
        self._write_project()
        manifest = json.loads((self.project / "package.json").read_text(encoding="utf-8"))
        manifest["overrides"] = {"react": "19.0.0"}
        manifest["workspaces"] = ["packages/*"]
        manifest["optionalDependencies"] = {"react": "^19.0.0"}
        (self.project / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
        lock = json.loads((self.project / "package-lock.json").read_text(encoding="utf-8"))
        lock["packages"][""]["dependencies"] = ["react"]
        lock["packages"]["../outside"] = {"link": True}
        (self.project / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
        result = self._validate()
        self.assertFalse(result.valid)
        self.assertTrue(any("Mécanisme de dépendances" in error for error in result.errors))
        self.assertTrue(any("doit être un objet" in error for error in result.errors))
        self.assertTrue(any("Chemin de paquet non sûr" in error for error in result.errors))

    def test_missing_entry_or_tailwind_configuration_is_refused(self) -> None:
        self._write_project()
        (self.project / "index.html").write_text("<!doctype html><main>no entry</main>", encoding="utf-8")
        (self.project / "src" / "index.css").write_text("body {}", encoding="utf-8")
        result = self._validate()
        self.assertFalse(result.valid)
        self.assertTrue(any("Point d'entrée" in error for error in result.errors))
        self.assertTrue(any("Aucune feuille CSS ne référence" in error for error in result.errors))

    def test_tailwind_source_search_excludes_generated_and_dependency_directories(self) -> None:
        self._write_project()
        (self.project / "src" / "index.css").write_text("body {}", encoding="utf-8")
        for directory in ("node_modules/dependency", "dist", ".git"):
            path = self.project / directory
            path.mkdir(parents=True, exist_ok=True)
            (path / "ignored.css").write_text('@import "tailwindcss";', encoding="utf-8")
        result = self._validate()
        self.assertFalse(result.valid)
        self.assertTrue(any("Aucune feuille CSS ne référence" in error for error in result.errors))

    def test_project_paths_cannot_escape_or_use_links(self) -> None:
        self._write_project()
        (self.project / "index.html").write_text('<script src="../outside.jsx"></script>', encoding="utf-8")
        result = self._validate()
        self.assertFalse(result.valid)
        self.assertTrue(any("non sûr" in error for error in result.errors))
        self._write_project()
        outside = self.project.parent / "outside.jsx"; outside.write_text("x", encoding="utf-8")
        try:
            (self.project / "src" / "main.jsx").unlink()
            (self.project / "src" / "main.jsx").symlink_to(outside)
        except OSError:
            # Windows installations without Developer Mode cannot create links.
            # Exercise the same pre-resolution rejection deterministically.
            with patch("devloop.react_vite._unsafe_path",
                       side_effect=lambda path, root: Path(path).name == "main.jsx"):
                linked = self._validate()
        else:
            linked = self._validate()
        self.assertTrue(any("non sûr" in error for error in linked.errors))

    def test_react_vite_is_a_docker_only_operational_preset(self) -> None:
        profile = TECHNICAL_PROFILES.resolve("react-vite")
        self.assertEqual(profile.backends, frozenset({"docker"}))
        self.assertFalse(profile.automated_tests)

    def test_lock_version_ranges_do_not_over_accept_zero_or_prerelease_versions(self) -> None:
        self.assertTrue(_locked_version_compatible("^0.2.3", "0.2.4"))
        self.assertFalse(_locked_version_compatible("^0.2.3", "0.3.0"))
        self.assertFalse(_locked_version_compatible("^0.0.3", "0.0.4"))
        self.assertFalse(_locked_version_compatible("^1.2.3", "1.2.4-beta.1"))
        self.assertTrue(_locked_version_compatible("1.2.3-beta.1", "1.2.3-beta.1"))

    def test_project_lock_and_vite_configuration_must_match_trusted_toolchain(self) -> None:
        self._write_project()
        trusted_lock = self.project.parent / "trusted-lock.json"
        trusted_config = self.project.parent / "trusted-vite.config.js"
        trusted_lock.write_bytes((self.project / "package-lock.json").read_bytes())
        trusted_config.write_bytes((self.project / "vite.config.js").read_bytes())
        verified = ReactVitePreflightValidator().validate(
            self.project, trusted_lock=trusted_lock, trusted_vite_config=trusted_config)
        self.assertTrue(verified.valid, verified.errors)
        (self.project / "vite.config.js").write_text("export default { plugins: [] }", encoding="utf-8")
        (self.project / "package-lock.json").write_text('{"lockfileVersion":3,"packages":{}}', encoding="utf-8")
        rejected = ReactVitePreflightValidator().validate(
            self.project, trusted_lock=trusted_lock, trusted_vite_config=trusted_config)
        self.assertTrue(any("graphe verrouillé" in error or "verrouille" in error for error in rejected.errors))
        self.assertTrue(any("Configuration Vite non conforme" in error for error in rejected.errors))


if __name__ == "__main__":
    unittest.main()
