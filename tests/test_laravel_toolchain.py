from __future__ import annotations

import json
import hashlib
import unittest
from pathlib import Path

from devloop.laravel import (LARAVEL_API_COMPOSER_VERSION, LARAVEL_API_IMAGE_CONTRACT_LABEL,
                             LARAVEL_API_PROFILE_IDENTIFIER, LARAVEL_API_TOOLCHAIN,
                             LARAVEL_API_TOOLCHAIN_CONTRACT, _allowed_composer_source_url,
                             _locked_version_compatible)
from devloop.technical_profiles import TECHNICAL_PROFILES


class LaravelToolchainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.root = Path(__file__).resolve().parents[1]
        cls.toolchain = cls.root / "docker" / "laravel-api" / "toolchain"
        cls.dockerfile = cls.root / "docker" / "laravel-api" / "Dockerfile"
        cls.manifest = json.loads((cls.toolchain / "composer.json").read_text(encoding="utf-8"))
        cls.lock_path = cls.toolchain / "composer.lock"
        cls.lock = json.loads(cls.lock_path.read_text(encoding="utf-8"))

    def test_manifest_matches_the_immutable_laravel_contract(self) -> None:
        direct = self.manifest["require"] | self.manifest["require-dev"]
        self.assertEqual(self.manifest["require"]["php"], "^8.4")
        self.assertEqual({name: direct[name] for name in LARAVEL_API_TOOLCHAIN.direct_dependencies},
                         dict(LARAVEL_API_TOOLCHAIN.direct_dependencies))
        self.assertEqual(self.manifest["config"], {"allow-plugins": False, "sort-packages": True})
        self.assertEqual(self.manifest["license"], "proprietary")
        self.assertNotIn("scripts", self.manifest)

    def test_manifest_has_only_required_laravel_test_dependencies_and_psr4_roots(self) -> None:
        self.assertEqual(set(self.manifest["require"]), {"php", "laravel/framework"})
        self.assertEqual(set(self.manifest["require-dev"]), {"phpunit/phpunit", "mockery/mockery", "fakerphp/faker"})
        self.assertEqual(self.manifest["autoload"]["psr-4"], {
            "App\\": "app/", "Database\\Factories\\": "database/factories/", "Database\\Seeders\\": "database/seeders/"})
        self.assertEqual(self.manifest["autoload-dev"]["psr-4"], {"Tests\\": "tests/"})

    def test_dockerfile_is_multistage_and_uses_fixed_composer_and_contract(self) -> None:
        dockerfile = self.dockerfile.read_text(encoding="utf-8")
        self.assertIn("FROM php:8.4-cli-bookworm AS composer-base", dockerfile)
        self.assertIn("FROM composer-base AS resolver", dockerfile)
        self.assertIn("FROM composer-base AS dependencies", dockerfile)
        self.assertIn("COPY --from=composer/composer:2.11.4-bin", dockerfile)
        self.assertIn(f'LABEL {LARAVEL_API_IMAGE_CONTRACT_LABEL}="{LARAVEL_API_TOOLCHAIN_CONTRACT}"', dockerfile)
        self.assertIn("USER 65534:65534", dockerfile)

    def test_final_image_uses_only_the_trusted_lock_with_scripts_and_plugins_disabled(self) -> None:
        dockerfile = self.dockerfile.read_text(encoding="utf-8")
        self.assertIn("composer.json docker/laravel-api/toolchain/composer.lock", dockerfile)
        self.assertIn("composer install --no-interaction --no-progress --prefer-dist --no-scripts --no-plugins", dockerfile)
        self.assertNotIn("composer update", dockerfile)
        self.assertNotIn("ignore-platform-reqs", dockerfile)

    def test_real_lock_has_coherent_direct_dependencies_and_allowed_sources(self) -> None:
        self.assertIsInstance(self.lock.get("content-hash"), str)
        self.assertIsInstance(self.lock.get("plugin-api-version"), str)
        self.assertEqual(len(hashlib.sha256(self.lock_path.read_bytes()).hexdigest()), 64)
        packages = self.lock.get("packages", []) + self.lock.get("packages-dev", [])
        self.assertTrue(packages)
        indexed = {package.get("name"): package for package in packages if isinstance(package, dict)}
        for name, constraint in LARAVEL_API_TOOLCHAIN.direct_dependencies.items():
            with self.subTest(package=name):
                self.assertIn(name, indexed)
                self.assertTrue(_locked_version_compatible(constraint, indexed[name].get("version")))
        self.assertEqual(indexed["laravel/framework"].get("version", "").lstrip("v").split(".", 1)[0], "13")
        self.assertEqual(indexed["phpunit/phpunit"].get("version", "").lstrip("v").split(".", 1)[0], "12")
        for package in packages:
            with self.subTest(package=package.get("name", "unknown")):
                self.assertNotEqual(package.get("type"), "composer-plugin")
                for source in (package.get("source"), package.get("dist")):
                    if source is not None:
                        self.assertIsInstance(source, dict)
                        self.assertTrue(_allowed_composer_source_url(source.get("url")))

    def test_readme_documents_real_lock_review_without_claiming_a_security_guarantee(self) -> None:
        readme = (self.root / "docker" / "laravel-api" / "README.md").read_text(encoding="utf-8")
        self.assertIn("composer update --no-install", readme)
        self.assertIn("composer audit --locked", readme)
        self.assertIn("composer check-platform-reqs --lock", readme)
        self.assertIn("--no-scripts --no-plugins", readme)
        self.assertIn("pas une garantie absolue", readme)

    def test_laravel_preset_remains_non_operational(self) -> None:
        self.assertEqual(LARAVEL_API_COMPOSER_VERSION, "2.11.4")
        self.assertNotIn(LARAVEL_API_PROFILE_IDENTIFIER, TECHNICAL_PROFILES.identifiers())
        with self.assertRaisesRegex(ValueError, "unsupported test preset: laravel-api"):
            TECHNICAL_PROFILES.resolve(LARAVEL_API_PROFILE_IDENTIFIER)


if __name__ == "__main__":
    unittest.main()
