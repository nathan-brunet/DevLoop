from __future__ import annotations
import tempfile, unittest
from pathlib import Path
from devloop.project_state import FORMAT_VERSION, ProjectStateStore

class ProjectStateTests(unittest.TestCase):
 def test_versioned_atomic_round_trip(self):
  with tempfile.TemporaryDirectory() as directory:
   store=ProjectStateStore(Path(directory)); store.save({"run_id":"project-1","safe_step":"initialized"})
   self.assertEqual(store.load()["format_version"],FORMAT_VERSION); self.assertFalse((Path(directory)/"project-state.json.tmp").exists())
 def test_rejects_invalid_state(self):
  with tempfile.TemporaryDirectory() as directory:
   store=ProjectStateStore(Path(directory)); store.path.write_text("{}",encoding="utf-8")
   with self.assertRaises(ValueError): store.load()
