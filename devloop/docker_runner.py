"""Conservative Docker test backend with a verified temporary snapshot."""
from __future__ import annotations
import hashlib, json, os, shutil, stat, subprocess, tempfile, time, uuid
from dataclasses import dataclass
from pathlib import Path
from .technical_profiles import PYTHON_UNITTEST_PROFILE, TECHNICAL_PROFILES, TechnicalProfile

_EXCLUDED_DIRS={".git",".venv","venv","env","__pycache__",".pytest_cache",".mypy_cache",".ruff_cache"}
_SENSITIVE_NAMES={".env","id_rsa","id_dsa","credentials","credentials.json"}
_SENSITIVE_SUFFIXES=(".pem",".key",".p12",".pfx")

@dataclass(frozen=True,slots=True)
class DockerOptions:
 image:str; memory:str="512m"; cpus:str="1"; pids_limit:int=128
 def __post_init__(self)->None:
  if not self.image or any(x.isspace() for x in self.image): raise ValueError("docker image must be explicit")
  if self.pids_limit<=0 or not self.memory or not self.cpus: raise ValueError("docker resource limits must be positive and explicit")
@dataclass(frozen=True,slots=True)
class Snapshot: directory:Path; fingerprint:str; files:tuple[str,...]
@dataclass(frozen=True,slots=True)
class DockerVerification: image_id:str; endpoint:str
@dataclass(frozen=True,slots=True)
class DockerExecution:
 command:tuple[str,...]; exit_code:int|None; stdout:str; stderr:str; cleanup:str; container_name:str
 execution_duration_seconds:float; cleanup_duration_seconds:float

class DockerRunTimeout(subprocess.TimeoutExpired):
 """Timeout carrying the result of cleanup for this named container only."""
 def __init__(self, command:tuple[str,...], timeout:float, *, output:object, stderr:object,
              cleanup:str, execution_duration_seconds:float, cleanup_duration_seconds:float)->None:
  super().__init__(command,timeout,output=output,stderr=stderr)
  self.cleanup=cleanup; self.execution_duration_seconds=execution_duration_seconds
  self.cleanup_duration_seconds=cleanup_duration_seconds

class DockerRunInterrupted(KeyboardInterrupt):
 """Interrupt carrying the cleanup result, so the persisted evidence is complete."""
 def __init__(self, *, cleanup:str, execution_duration_seconds:float, cleanup_duration_seconds:float)->None:
  super().__init__(); self.cleanup=cleanup; self.execution_duration_seconds=execution_duration_seconds
  self.cleanup_duration_seconds=cleanup_duration_seconds

def build_snapshot(project:Path|str, *, required_paths:tuple[str,...] = ("tests",),
                   excluded_paths:tuple[str,...] = ())->Snapshot:
 """Copy regular source/test files outside the target; reject unsafe content.

 VCS/build metadata is excluded. Identifiable credentials are refused rather
 than omitted silently; this is deliberately not claimed as secret detection.
 """
 source=Path(project).resolve()
 if not source.is_dir(): raise ValueError("test project is not a directory")
 target=Path(tempfile.mkdtemp(prefix="devloop-docker-")); files:list[str]=[]
 try:
  for root,dirs,names in os.walk(source,topdown=True,followlinks=False):
   current=Path(root); kept=[]
   for name in dirs:
    path=current/name; _reject_unsafe(path)
    if name.lower() not in _EXCLUDED_DIRS and name not in excluded_paths: kept.append(name)
   dirs[:]=kept
   for name in names:
    path=current/name; _reject_unsafe(path); relative=path.relative_to(source).as_posix()
    if _sensitive(relative): raise ValueError(f"identifiable sensitive file cannot be copied: {relative}")
    destination=target/relative; destination.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(path,destination,follow_symlinks=False); os.chmod(destination,stat.S_IREAD|stat.S_IWRITE); files.append(relative)
  for required in required_paths:
   prefix=required.rstrip("/")+"/"
   if not any(item==required or item.startswith(prefix) for item in files):
    raise ValueError(f"secure test snapshot misses required path: {required}")
  result=Snapshot(target,_snapshot_fingerprint(target),tuple(sorted(files)))
  if _snapshot_fingerprint(target)!=result.fingerprint: raise ValueError("secure test snapshot integrity check failed")
  return result
 except Exception:
  shutil.rmtree(target,ignore_errors=True); raise
def remove_snapshot(snapshot:Snapshot)->None:
 if snapshot.directory.name.startswith("devloop-docker-") and snapshot.directory.is_dir(): shutil.rmtree(snapshot.directory)
def _reject_unsafe(path:Path)->None:
 info=path.lstat(); attributes=getattr(info,"st_file_attributes",0); reparse=getattr(stat,"FILE_ATTRIBUTE_REPARSE_POINT",0x400)
 if path.is_symlink() or attributes&reparse: raise ValueError(f"unsafe link or junction in test project: {path}")
 if not stat.S_ISREG(info.st_mode) and not stat.S_ISDIR(info.st_mode): raise ValueError(f"unsafe special file in test project: {path}")
def _sensitive(relative:str)->bool:
 name=relative.rsplit("/",1)[-1].lower()
 return name in _SENSITIVE_NAMES or name.endswith(_SENSITIVE_SUFFIXES) or "token" in name or "secret" in name
def _snapshot_fingerprint(directory:Path)->str:
 digest=hashlib.sha256()
 for path in sorted((p for p in directory.rglob("*") if p.is_file()),key=lambda p:p.relative_to(directory).as_posix()):
  relative=path.relative_to(directory).as_posix().encode(); digest.update(len(relative).to_bytes(8,"big")); digest.update(relative)
  with path.open("rb") as handle:
   for block in iter(lambda:handle.read(1024*1024),b""): digest.update(block)
 return digest.hexdigest()

class DockerRunner:
 def __init__(self,executable:str="docker")->None: self.executable=executable
 def command(self,source:Path,options:DockerOptions,name:str,image_id:str|None=None,*,profile:TechnicalProfile|None=None)->list[str]:
  image=image_id or options.image
  profile=profile or PYTHON_UNITTEST_PROFILE
  try: registered=TECHNICAL_PROFILES.resolve(profile.identifier)
  except ValueError as exc: raise ValueError("Docker technical profile is not registered") from exc
  if registered is not profile: raise ValueError("Docker technical profile is not registered")
  entrypoint,test_command=profile.container_entrypoint,profile.container_command
  if not entrypoint or not test_command: raise ValueError("container test command is required")
  environment=["-e","PYTHONDONTWRITEBYTECODE=1"]
  if profile.container_contract:
   environment.extend(["-e",f"{profile.container_contract_environment}={profile.container_contract}"])
  return [self.executable,"run","--name",name,"--label","devloop.managed=true","--pull","never","--network","none","--read-only","--user","65534:65534","--cap-drop","ALL","--security-opt","no-new-privileges","--memory",options.memory,"--cpus",options.cpus,"--pids-limit",str(options.pids_limit),"--tmpfs",profile.container_tmpfs,"--mount",f"type=bind,src={source},dst=/workspace,readonly","-w","/workspace",*environment,"--entrypoint",entrypoint,image,*test_command]
 def verify(self,options:DockerOptions,*,profile:TechnicalProfile|None=None)->DockerVerification:
  if any(os.environ.get(key) for key in ("DOCKER_HOST","DOCKER_CONTEXT","DOCKER_TLS_VERIFY","DOCKER_CERT_PATH")): raise ValueError("Docker client redirection environment variables are not allowed")
  context=self._run("context","inspect","--format","{{json .Endpoints.docker.Host}}")
  if context.returncode: raise ValueError("Docker context inspection failed")
  try: endpoint=json.loads(context.stdout.strip())
  except json.JSONDecodeError as exc: raise ValueError("Docker endpoint cannot be verified") from exc
  if not isinstance(endpoint,str) or not(endpoint.startswith("unix://") or endpoint.startswith("npipe://")): raise ValueError("Docker endpoint is not a local Unix socket or Windows named pipe")
  image=self._run("image","inspect","--format","{{.Id}}",options.image); identity=image.stdout.strip()
  if image.returncode or not identity.startswith("sha256:"): raise ValueError("Docker image is not available locally with an immutable identity")
  if profile and profile.container_contract:
   contract=self._run("image","inspect","--format",f'{{{{ index .Config.Labels "{profile.container_contract_label}" }}}}',identity)
   if contract.returncode or contract.stdout.strip()!=profile.container_contract: raise ValueError("Docker image validator contract is incompatible")
  return DockerVerification(identity,endpoint)
 def run(self,snapshot:Snapshot,options:DockerOptions,verification:DockerVerification,*,timeout_seconds:float,profile:TechnicalProfile|None=None)->DockerExecution:
  name=f"devloop-test-{uuid.uuid4().hex}"; command=tuple(self.command(snapshot.directory,options,name,verification.image_id,profile=profile))
  started=time.monotonic()
  try:
   completed=subprocess.run(command,text=True,encoding="utf-8",errors="replace",capture_output=True,timeout=timeout_seconds,check=False,shell=False,env={"PATH":os.environ.get("PATH","")})
   execution_duration=time.monotonic()-started; cleanup,cleanup_duration=self._cleanup(name)
   return DockerExecution(command,completed.returncode,completed.stdout or "",completed.stderr or "",cleanup,name,execution_duration,cleanup_duration)
  except subprocess.TimeoutExpired as exc:
   execution_duration=time.monotonic()-started; cleanup,cleanup_duration=self._cleanup(name)
   raise DockerRunTimeout(command,timeout_seconds,output=exc.stdout,stderr=exc.stderr,cleanup=cleanup,
                          execution_duration_seconds=execution_duration,cleanup_duration_seconds=cleanup_duration)
  except KeyboardInterrupt:
   execution_duration=time.monotonic()-started; cleanup,cleanup_duration=self._cleanup(name)
   raise DockerRunInterrupted(cleanup=cleanup,execution_duration_seconds=execution_duration,
                              cleanup_duration_seconds=cleanup_duration)
  except OSError:
   self._cleanup(name); raise
 def _cleanup(self,name:str)->tuple[str,float]:
  """Force-remove only *name*, with a separate bounded cleanup budget.

  A timed-out ``docker run`` leaves its client process gone but may leave the
  container alive.  ``rm -f`` asks Docker to stop and remove that exact name;
  it avoids an additional ten-second graceful-stop wait after test timeout.
  We report success only when a following inspect explicitly says it is gone.
  """
  started=time.monotonic()
  try:
   # One deadline covers removal *and* proof; cleanup cannot add two full
   # command timeouts to an already-expired test execution.
   deadline=started+5.0
   remove=self._run("rm","-f",name,timeout=max(0.001,deadline-time.monotonic()))
   remaining=deadline-time.monotonic()
   if remaining<=0: return "unconfirmed",time.monotonic()-started
   inspect=self._run("container","inspect",name,timeout=remaining)
  except (OSError,subprocess.TimeoutExpired):
   return "unconfirmed",time.monotonic()-started
  if inspect.returncode==0: return "unconfirmed",time.monotonic()-started
  absent=_container_not_found(inspect.stderr)
  if remove.returncode==0 and absent: return "removed",time.monotonic()-started
  if absent: return "absent",time.monotonic()-started
  return "unconfirmed",time.monotonic()-started
 def _run(self,*arguments:str,timeout:float|None=None)->subprocess.CompletedProcess[str]:
  return subprocess.run([self.executable,*arguments],text=True,encoding="utf-8",errors="replace",capture_output=True,check=False,shell=False,timeout=timeout,env={"PATH":os.environ.get("PATH","")})

def _container_not_found(stderr:str|None)->bool:
 text=(stderr or "").lower()
 return "no such" in text or "not found" in text
