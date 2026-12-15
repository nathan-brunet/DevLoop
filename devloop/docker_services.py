"""Narrow owned Docker lifecycle for DevLoop's fixed MySQL capability fixture."""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .database_validation import LaravelMySQLEnvironment, laravel_mysql_environment
from .laravel import LARAVEL_API_IMAGE_CONTRACT_LABEL, LARAVEL_API_TOOLCHAIN_CONTRACT


_MYSQL_IMAGE = re.compile(r"^mysql:8\.4(?:\.\d+)?$")
_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_MANAGED_LABEL = "devloop.managed=true"
_SESSION_LABEL = "devloop.session"
_DEFAULT_COMMAND_TIMEOUT = 10.0
_TRUSTED_FIXTURE = (Path(__file__).resolve().parents[1] / "docker" / "laravel-api" / "fixtures" /
                    "mysql_capability.php").resolve()


@dataclass(frozen=True, slots=True)
class MySQLServiceOptions:
    mysql_image: str
    client_image: str
    memory: str = "768m"
    cpus: str = "1"
    pids_limit: int = 128
    readiness_timeout_seconds: float = 45.0
    command_timeout_seconds: float = _DEFAULT_COMMAND_TIMEOUT

    def __post_init__(self) -> None:
        if not _MYSQL_IMAGE.fullmatch(self.mysql_image) or not self.client_image or any(
                value.isspace() for value in (self.mysql_image, self.client_image)):
            raise ValueError("MySQL image must be an explicit official mysql:8.4 reference.")
        if (self.pids_limit <= 0 or self.readiness_timeout_seconds <= 0 or
                self.command_timeout_seconds <= 0 or not self.memory or not self.cpus):
            raise ValueError("Docker service limits and timeouts must be positive.")


@dataclass(frozen=True, slots=True)
class DockerServiceVerification:
    mysql_image_id: str
    client_image_id: str
    endpoint: str


@dataclass(frozen=True, slots=True)
class ServiceCleanup:
    mysql: str
    client: str
    network: str
    volumes: str = "absent"

    @property
    def complete(self) -> bool:
        return all(value in {"removed", "absent"} for value in
                   (self.mysql, self.client, self.network, self.volumes))


@dataclass(frozen=True, slots=True)
class MySQLClientExecution:
    exit_code: int
    stdout: str
    stderr: str


class DockerServiceError(RuntimeError):
    """A bounded lifecycle failure that never includes temporary credentials."""


class MySQLServiceSession:
    """One owned MySQL service and one strictly internal network."""

    def __init__(self, manager: "DockerServiceManager", options: MySQLServiceOptions,
                 verification: DockerServiceVerification, session_id: str, network: str, mysql_name: str,
                 client_name: str, environment: LaravelMySQLEnvironment) -> None:
        self._manager = manager
        self.options = options
        self.verification = verification
        self.session_id = session_id
        self.network = network
        self.mysql_name = mysql_name
        self.client_name = client_name
        self.environment = environment
        self._closed = False
        self._cleanup: ServiceCleanup | None = None

    def wait_ready(self) -> None:
        deadline = self._manager.monotonic() + self.options.readiness_timeout_seconds
        last_diagnostic = ""
        while True:
            remaining = deadline - self._manager.monotonic()
            if remaining <= 0:
                detail = f" Last probe: {last_diagnostic}" if last_diagnostic else ""
                raise DockerServiceError(f"MySQL service readiness timed out.{detail}")
            # Fixed PDO code in the trusted client image: application auth,
            # expected database, SELECT 1 and the expected MySQL major/minor.
            probe = self._manager._run(*self._readiness_command(),
                                       timeout=min(remaining, self.options.command_timeout_seconds))
            if probe.returncode == 0:
                return
            last_diagnostic = _redact((probe.stderr or probe.stdout or "probe failed").strip())[:512]
            self._manager.sleep(min(0.25, max(0.0, deadline - self._manager.monotonic())))

    def _readiness_command(self) -> tuple[str, ...]:
        values = self.environment.variables
        probe = (
            "$pdo=new PDO('mysql:host='.getenv('DB_HOST').';port='.getenv('DB_PORT').';dbname='.getenv('DB_DATABASE'),"
            "getenv('DB_USERNAME'),getenv('DB_PASSWORD'),[PDO::ATTR_ERRMODE=>PDO::ERRMODE_EXCEPTION]);"
            "$one=$pdo->query('SELECT 1')->fetchColumn();$version=$pdo->query('SELECT VERSION()')->fetchColumn();"
            "exit((string)$one==='1' && str_starts_with((string)$version,'8.4.') ? 0 : 1);"
        )
        return self._client_prefix(name=f"{self.client_name}-ready", remove=True) + (
            "-e", f"DB_DATABASE={values['DB_DATABASE']}", "-e", f"DB_USERNAME={values['DB_USERNAME']}",
            "-e", f"DB_PASSWORD={values['DB_PASSWORD']}", self.verification.client_image_id, "php", "-r", probe,
        )

    def _client_prefix(self, *, name: str, remove: bool) -> tuple[str, ...]:
        prefix = ["run", "--name", name, "--label", _MANAGED_LABEL,
                  "--label", f"{_SESSION_LABEL}={self.session_id}", "--pull", "never", "--network", self.network,
                  "--read-only", "--user", "65534:65534", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                  "--memory", self.options.memory, "--cpus", self.options.cpus, "--pids-limit", str(self.options.pids_limit),
                  "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m", "-e", "APP_ENV=testing", "-e", "DB_CONNECTION=mysql",
                  "-e", "DB_HOST=mysql", "-e", "DB_PORT=3306", "-e", "DB_URL=", "-e", "DATABASE_URL="]
        # The Laravel launcher refuses to run without this image contract.  It
        # must be passed on the MySQL path as well as by DockerRunner's
        # single-container SQLite path.
        prefix.extend(["-e", f"DEVLOOP_LARAVEL_API_CONTRACT={LARAVEL_API_TOOLCHAIN_CONTRACT}"])
        if remove:
            prefix.insert(1, "--rm")
        return tuple(prefix)

    def client_command(self, fixture: Path | None = None) -> tuple[str, ...]:
        if self._closed:
            raise DockerServiceError("MySQL service session is closed.")
        if fixture is not None and fixture.resolve(strict=False) != _TRUSTED_FIXTURE:
            raise ValueError("MySQL capability client accepts only the DevLoop trusted fixture.")
        if not _TRUSTED_FIXTURE.is_file() or _TRUSTED_FIXTURE.is_symlink():
            raise DockerServiceError("DevLoop MySQL fixture is unavailable or unsafe.")
        values = self.environment.variables
        return (self._manager.executable,) + self._client_prefix(name=self.client_name, remove=False) + (
            "--mount", f"type=bind,src={_TRUSTED_FIXTURE},dst=/opt/devloop-fixtures/mysql_capability.php,readonly",
            "-e", f"DB_DATABASE={values['DB_DATABASE']}", "-e", f"DB_USERNAME={values['DB_USERNAME']}",
            "-e", f"DB_PASSWORD={values['DB_PASSWORD']}", self.verification.client_image_id,
            "php", "/opt/devloop-fixtures/mysql_capability.php",
        )

    def laravel_application_command(self, snapshot: Path) -> tuple[str, ...]:
        """Return the sole allowed application command for the Laravel runner."""
        if self._closed:
            raise DockerServiceError("MySQL service session is closed.")
        source = Path(snapshot)
        if (not source.is_absolute() or not source.is_dir() or source.is_symlink() or
                not source.name.startswith("devloop-docker-")):
            raise ValueError("Laravel application snapshot is unavailable or unsafe.")
        values = self.environment.variables
        return (self._manager.executable,) + self._client_prefix(name=self.client_name, remove=False) + (
            "--mount", f"type=bind,src={source},dst=/workspace,readonly",
            "-e", f"DB_DATABASE={values['DB_DATABASE']}", "-e", f"DB_USERNAME={values['DB_USERNAME']}",
            "-e", f"DB_PASSWORD={values['DB_PASSWORD']}", self.verification.client_image_id,
            "php", "/opt/devloop/laravel_phpunit_runner.php",
        )

    def run_client(self, fixture: Path | None = None, *, timeout_seconds: float) -> MySQLClientExecution:
        if self._closed:
            raise DockerServiceError("MySQL service session is closed.")
        if timeout_seconds <= 0:
            raise ValueError("client timeout must be positive.")
        try:
            completed = subprocess.run(self.client_command(fixture), text=True, encoding="utf-8", errors="replace",
                                       capture_output=True, check=False, shell=False, timeout=timeout_seconds,
                                       env={"PATH": os.environ.get("PATH", "")})
        except subprocess.TimeoutExpired:
            raise DockerServiceError("MySQL capability client timed out.") from None
        secret = self.environment.variables["DB_PASSWORD"]
        return MySQLClientExecution(completed.returncode, _redact(completed.stdout or "", secret), _redact(completed.stderr or "", secret))

    def run_laravel_application(self, snapshot: Path, *, timeout_seconds: float) -> MySQLClientExecution:
        if timeout_seconds <= 0:
            raise ValueError("Laravel application timeout must be positive.")
        try:
            completed = subprocess.run(self.laravel_application_command(snapshot), text=True, encoding="utf-8",
                                       errors="replace", capture_output=True, check=False, shell=False,
                                       timeout=timeout_seconds, env={"PATH": os.environ.get("PATH", "")})
        except subprocess.TimeoutExpired:
            raise DockerServiceError("Laravel MySQL validation timed out.") from None
        secret = self.environment.variables["DB_PASSWORD"]
        return MySQLClientExecution(completed.returncode, _redact(completed.stdout or "", secret), _redact(completed.stderr or "", secret))

    def close(self) -> ServiceCleanup:
        if self._cleanup is not None:
            return self._cleanup
        self._closed = True
        # Every action is attempted even when a preceding inspection fails.
        mysql = self._manager._remove_owned_container(self.mysql_name, self.session_id, self.options.command_timeout_seconds)
        client = self._manager._remove_owned_container(self.client_name, self.session_id, self.options.command_timeout_seconds)
        self._cleanup = ServiceCleanup(
            mysql=mysql, client=client,
            network=self._manager._remove_owned_network(self.network, self.session_id, self.options.command_timeout_seconds),
            # docker rm --volumes is safe only after the exact labelled
            # container is verified; named/user volumes are never removed.
            volumes=mysql if mysql in {"removed", "absent"} else "unconfirmed",
        )
        return self._cleanup


class DockerServiceManager:
    """Creates resources labelled for exactly one DevLoop MySQL session."""

    def __init__(self, executable: str = "docker", *, monotonic: object = time.monotonic,
                 sleep: object = time.sleep) -> None:
        self.executable = executable
        self.monotonic = monotonic
        self.sleep = sleep

    def verify(self, options: MySQLServiceOptions) -> DockerServiceVerification:
        if any(os.environ.get(key) for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")):
            raise DockerServiceError("Docker client redirection environment variables are not allowed.")
        context = self._run("context", "inspect", "--format", "{{json .Endpoints.docker.Host}}",
                            timeout=options.command_timeout_seconds)
        try:
            endpoint = json.loads(context.stdout.strip())
        except json.JSONDecodeError as exc:
            raise DockerServiceError("Docker endpoint cannot be verified.") from exc
        if context.returncode or not isinstance(endpoint, str) or not (endpoint.startswith("unix://") or endpoint.startswith("npipe://")):
            raise DockerServiceError("Docker endpoint is not local.")
        mysql = self._image_id(options.mysql_image, options.command_timeout_seconds)
        client = self._image_id(options.client_image, options.command_timeout_seconds)
        contract = self._run("image", "inspect", "--format",
                             f'{{{{ index .Config.Labels "{LARAVEL_API_IMAGE_CONTRACT_LABEL}" }}}}', client,
                             timeout=options.command_timeout_seconds)
        if contract.returncode or contract.stdout.strip() != LARAVEL_API_TOOLCHAIN_CONTRACT:
            raise DockerServiceError("Laravel client image contract is incompatible.")
        return DockerServiceVerification(mysql, client, endpoint)

    def start(self, options: MySQLServiceOptions) -> MySQLServiceSession:
        verification = self.verify(options)
        session_id = uuid.uuid4().hex
        network, mysql_name, client_name = (f"devloop-mysql-net-{session_id}", f"devloop-mysql-{session_id}",
                                            f"devloop-mysql-client-{session_id}")
        password, root_password = _secret(), _secret()
        environment = laravel_mysql_environment(database="devloop_validation", username="devloop_app", password=password)
        try:
            network_result = self._run("network", "create", "--internal", "--driver", "bridge", "--label", _MANAGED_LABEL,
                                       "--label", f"{_SESSION_LABEL}={session_id}", network, timeout=options.command_timeout_seconds)
            if network_result.returncode:
                raise DockerServiceError("Could not create internal DevLoop network.")
            self._verify_internal_network(network, session_id, options.command_timeout_seconds)
            launched = self._run(*self._mysql_command(options, verification, session_id, network, mysql_name, password, root_password),
                                 timeout=options.command_timeout_seconds)
            if launched.returncode:
                raise DockerServiceError("Could not start MySQL service.")
            self._verify_server_isolated(mysql_name, session_id, options.command_timeout_seconds)
            session = MySQLServiceSession(self, options, verification, session_id, network, mysql_name, client_name, environment)
            session.wait_ready()
            return session
        except BaseException:
            self._remove_owned_container(f"{client_name}-ready", session_id, options.command_timeout_seconds)
            self._remove_owned_container(mysql_name, session_id, options.command_timeout_seconds)
            self._remove_owned_network(network, session_id, options.command_timeout_seconds)
            raise

    def _mysql_command(self, options: MySQLServiceOptions, verification: DockerServiceVerification, session_id: str,
                       network: str, name: str, password: str, root_password: str) -> tuple[str, ...]:
        return ("run", "-d", "--name", name, "--label", _MANAGED_LABEL, "--label", f"{_SESSION_LABEL}={session_id}",
                "--pull", "never", "--network", network, "--network-alias", "mysql", "--user", "999:999",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", options.memory,
                "--cpus", options.cpus, "--pids-limit", str(options.pids_limit),
                "--tmpfs", "/var/lib/mysql:rw,nosuid,nodev,size=256m", "--tmpfs", "/var/run/mysqld:rw,nosuid,nodev,size=16m",
                "-e", "MYSQL_DATABASE=devloop_validation", "-e", "MYSQL_USER=devloop_app", "-e", f"MYSQL_PASSWORD={password}",
                "-e", f"MYSQL_ROOT_PASSWORD={root_password}", verification.mysql_image_id)

    def _verify_internal_network(self, name: str, session_id: str, timeout: float) -> None:
        inspected = self._run("network", "inspect", "--format", "{{.Internal}} {{ index .Labels \"devloop.session\" }}", name,
                              timeout=timeout)
        if inspected.returncode or inspected.stdout.strip() != f"true {session_id}":
            raise DockerServiceError("Created Docker network is not the expected internal session network.")

    def _verify_server_isolated(self, name: str, session_id: str, timeout: float) -> None:
        inspected = self._run("container", "inspect", "--format",
                              "{{json .HostConfig.PortBindings}} {{ index .Config.Labels \"devloop.session\" }} {{json .Mounts}}", name,
                              timeout=timeout)
        text = inspected.stdout.strip()
        if (inspected.returncode or not (text.startswith("null ") or text.startswith("{} ")) or
                f" {session_id} " not in f" {text} " or '"Type":"volume"' in text):
            raise DockerServiceError("MySQL service isolation could not be verified.")

    def _image_id(self, image: str, timeout: float) -> str:
        result = self._run("image", "inspect", "--format", "{{.Id}}", image, timeout=timeout)
        identity = result.stdout.strip()
        if result.returncode or not _IMAGE_ID.fullmatch(identity):
            raise DockerServiceError("Required Docker image is not available locally with an immutable identity.")
        return identity

    def _remove_owned_container(self, name: str, session_id: str, timeout: float = _DEFAULT_COMMAND_TIMEOUT) -> str:
        state = self._ownership("container", name, session_id, timeout)
        if state != "owned":
            return state
        result = self._run("rm", "-f", "--volumes", name, timeout=timeout)
        return "removed" if result.returncode == 0 and self._ownership("container", name, session_id, timeout) == "absent" else "unconfirmed"

    def _remove_owned_network(self, name: str, session_id: str, timeout: float = _DEFAULT_COMMAND_TIMEOUT) -> str:
        state = self._ownership("network", name, session_id, timeout)
        if state != "owned":
            return state
        result = self._run("network", "rm", name, timeout=timeout)
        return "removed" if result.returncode == 0 and self._ownership("network", name, session_id, timeout) == "absent" else "unconfirmed"

    def _ownership(self, kind: str, name: str, session_id: str, timeout: float = _DEFAULT_COMMAND_TIMEOUT) -> str:
        labels = ".Labels" if kind == "network" else ".Config.Labels"
        try:
            inspected = self._run(kind, "inspect", "--format",
                                  f"{{{{ index {labels} \"devloop.managed\" }}}} {{{{ index {labels} \"devloop.session\" }}}}", name,
                                  timeout=timeout)
        except DockerServiceError:
            return "uninspectable"
        if inspected.returncode:
            return "absent" if _not_found(inspected.stderr) else "uninspectable"
        return "owned" if inspected.stdout.strip() == f"true {session_id}" else "external"

    def _run(self, *arguments: str, timeout: float) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run([self.executable, *arguments], text=True, encoding="utf-8", errors="replace",
                                  capture_output=True, check=False, shell=False, timeout=timeout,
                                  env={"PATH": os.environ.get("PATH", "")})
        except subprocess.TimeoutExpired:
            raise DockerServiceError("Docker service command timed out.") from None
        except OSError:
            raise DockerServiceError("Docker service command could not be started.") from None


def _secret() -> str:
    return secrets.token_urlsafe(24)


def _not_found(stderr: str | None) -> bool:
    text = (stderr or "").casefold()
    return "no such" in text or "not found" in text


def _redact(value: str, *known_secrets: str) -> str:
    # Keep an overlap before clipping so a known secret split at the visible
    # boundary is replaced before any persisted excerpt is formed.
    bounded = value[:9216]
    for secret in known_secrets:
        if secret:
            bounded = bounded.replace(secret, "[redacted]")
    bounded = re.sub(r"(?i)(password|pwd|mysql_password|db_password)\s*(=|:)?\s*[^\s'\"]+", r"\1=[redacted]", bounded)
    return "".join(char for char in bounded if char >= " " or char in "\n\t\r")[:8192]
