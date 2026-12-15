"""Opt-in checks for an explicitly prepared Laravel toolchain image."""
from __future__ import annotations

import os
import subprocess
import unittest

from devloop.laravel import LARAVEL_API_COMPOSER_VERSION, LARAVEL_API_IMAGE_CONTRACT_LABEL, LARAVEL_API_TOOLCHAIN_CONTRACT


_IMAGE = os.environ.get("DEVLOOP_LARAVEL_API_IMAGE", "devloop-laravel-api:local")


@unittest.skipUnless(os.environ.get("DEVLOOP_DOCKER_INTEGRATION") == "1",
                     "set DEVLOOP_DOCKER_INTEGRATION=1 after preparing the Laravel image")
class LaravelDockerIntegrationTests(unittest.TestCase):
    def _run(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   check=False, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stdout + "\n" + completed.stderr)
        return completed

    def test_toolchain_has_php_composer_laravel_phpunit_and_sql_extensions(self) -> None:
        # Inspect first: docker run must never pull a missing image implicitly.
        label = self._run(["docker", "image", "inspect", "--format",
                           "{{ index .Config.Labels \"" + LARAVEL_API_IMAGE_CONTRACT_LABEL + "\" }}", _IMAGE])
        self.assertEqual(label.stdout.strip(), LARAVEL_API_TOOLCHAIN_CONTRACT)
        script = (
            "test \"$(id -u)\" = 65534; "
            "php -r 'exit(PHP_MAJOR_VERSION === 8 && PHP_MINOR_VERSION === 4 ? 0 : 1);'; "
            "composer --version | grep -F '" + LARAVEL_API_COMPOSER_VERSION + "'; "
            "for extension in mbstring dom xml PDO pdo_sqlite pdo_mysql; do php -r \"exit(extension_loaded('$extension') ? 0 : 1);\" || exit 1; done; "
            "php -r \"require 'vendor/autoload.php'; exit(str_starts_with(\\Illuminate\\Foundation\\Application::VERSION, '13.') ? 0 : 1);\"; "
            "vendor/bin/phpunit --version | grep -E 'PHPUnit 12\\.'")
        command = ["docker", "run", "--rm", "--network=none", "--read-only", "--cap-drop=ALL",
                   "--security-opt=no-new-privileges", "--pids-limit=64", "--memory=512m", "--cpus=1",
                   "--tmpfs=/tmp:rw,noexec,nosuid,size=64m", "--user=65534:65534", _IMAGE, "sh", "-lc", script]
        self._run(command)


if __name__ == "__main__":
    unittest.main()
