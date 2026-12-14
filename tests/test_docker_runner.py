from __future__ import annotations
import os, subprocess, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from devloop.docker_runner import DockerOptions,DockerRunner,build_snapshot,remove_snapshot
from devloop.technical_profiles import TECHNICAL_PROFILES
class DockerRunnerTests(unittest.TestCase):
 def test_command_is_restricted(self):
  profile=TECHNICAL_PROFILES.resolve('python-unittest')
  command=DockerRunner().command(Path('C:/safe'),DockerOptions('python:3.12-slim'), 'devloop-test-one',entrypoint=profile.container_entrypoint or '',test_command=profile.container_command)
  for value in ('--network','none','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges','--user','65534:65534','--pids-limit'):
   self.assertIn(value,command)
  self.assertNotIn('--privileged',command)
 def test_options_reject_invalid_values(self):
  with self.assertRaises(ValueError): DockerOptions('bad image')
  with self.assertRaises(ValueError): DockerOptions('python',pids_limit=0)
 def test_snapshot_copies_new_files_excludes_metadata_and_rejects_sensitive_files(self):
  with tempfile.TemporaryDirectory() as directory:
   source=Path(directory); (source/'tests').mkdir(); (source/'tests'/'test_a.py').write_text('x=1')
   (source/'new.py').write_text('new'); (source/'.git').mkdir(); (source/'.git'/'config').write_text('private')
   snapshot=build_snapshot(source)
   self.assertTrue((snapshot.directory/'new.py').is_file()); self.assertFalse((snapshot.directory/'.git').exists())
   self.assertEqual(snapshot.fingerprint, build_snapshot_fingerprint(snapshot.directory)); remove_snapshot(snapshot)
   (source/'.env').write_text('x')
   with self.assertRaisesRegex(ValueError,'sensitive'): build_snapshot(source)
 def test_snapshot_refuses_link(self):
  with tempfile.TemporaryDirectory() as directory:
   source=Path(directory); (source/'tests').mkdir(); (source/'tests'/'test_a.py').write_text('x=1')
   try: os.symlink(source/'tests'/'test_a.py',source/'linked.py')
   except OSError: self.skipTest('symbolic links unavailable')
   with self.assertRaisesRegex(ValueError,'unsafe'): build_snapshot(source)
 def test_verify_rejects_remote_endpoint_and_image_identity(self):
  remote=subprocess.CompletedProcess([],0,'"tcp://remote:2376"','')
  with patch.object(DockerRunner,'_run',return_value=remote):
   with self.assertRaisesRegex(ValueError,'local'): DockerRunner().verify(DockerOptions('python'))
  responses=[subprocess.CompletedProcess([],0,'"npipe:////./pipe/docker_engine"',''),subprocess.CompletedProcess([],0,'not-a-digest','')]
  with patch.object(DockerRunner,'_run',side_effect=responses):
   with self.assertRaisesRegex(ValueError,'immutable'): DockerRunner().verify(DockerOptions('python'))
 def test_timeout_triggers_only_named_container_cleanup(self):
  with tempfile.TemporaryDirectory() as directory:
   snap=Path(directory)
   runner=DockerRunner()
   with patch('devloop.docker_runner.subprocess.run',side_effect=subprocess.TimeoutExpired(['docker'],1)), patch.object(runner,'_cleanup',return_value=('removed',0.2)) as cleanup:
    with self.assertRaises(subprocess.TimeoutExpired) as raised: runner.run(type('S',(),{'directory':snap})(),DockerOptions('python'),type('V',(),{'image_id':'sha256:x'})(),entrypoint='python',test_command=('-B','-m','unittest','discover','-s','tests','-v'),timeout_seconds=1)
   self.assertTrue(cleanup.call_args.args[0].startswith('devloop-test-'))
   self.assertEqual(raised.exception.cleanup,'removed')
   self.assertGreaterEqual(raised.exception.execution_duration_seconds,0.0)
 def test_cleanup_never_claims_success_without_not_found_proof(self):
  runner=DockerRunner()
  uncertain=subprocess.CompletedProcess([],1,'','daemon unavailable')
  with patch.object(runner,'_run',side_effect=[subprocess.CompletedProcess([],0,'',''),uncertain]):
   self.assertEqual(runner._cleanup('devloop-test-one')[0],'unconfirmed')

def build_snapshot_fingerprint(path):
 from devloop.docker_runner import _snapshot_fingerprint
 return _snapshot_fingerprint(path)
if __name__=='__main__': unittest.main()
