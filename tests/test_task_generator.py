from __future__ import annotations
import json,tempfile,unittest
from pathlib import Path
from devloop.planning import PlanStore,load_specification,plan_from_json,plan_json,validation_json,validate_plan
from devloop.task_generator import TaskGenerator
from devloop.tasks import load_task

def data():
 return {"project_name":"Demo","summary":"Contexte","objectives":["o"],"architecture":"a","technologies":["Python standard"],"decisions":["Décision"],"requirements":[{"id":"REQ-001","text":"Exigence","source":"specification"}],"assumptions":["Hypothèse"],"blocking_questions":[],"risks":[],"validation_strategy":"unittest","tasks":[{"id":"TASK-001","title":"Tâche","description":"Description","objective":"Objectif","scope":["module"],"requirement_ids":["REQ-001"],"dependencies":[],"acceptance_criteria":["Critère exact"],"constraints":["Sans dépendance"],"test_strategy":"python -B -m unittest discover -s tests -v"}]}
class TaskGeneratorTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name); self.spec=self.root/"PROJECT.md"; self.spec.write_text("# P\n\nDescription",encoding="utf-8")
  self.store=PlanStore(self.root/"plans"); spec=load_specification(self.spec); self.paths=self.store.create(spec,self.root,"head","fingerprint",{}); self.plan=plan_from_json(data()); self.store.write(self.paths.plan,plan_json(self.plan)); self.store.write(self.paths.validation,validation_json(validate_plan(self.plan))); self.store.write(self.paths.report,{"status":"valid"})
 def tearDown(self):self.tmp.cleanup()
 def test_generates_loadable_task_with_exact_criteria_and_manifest(self):
  result=TaskGenerator(plans_dir=self.store.root).generate(self.paths.directory.name); task=load_task(result.task_paths[0]); self.assertEqual(task.identifier,"TASK-001"); self.assertEqual(task.acceptance_criteria,("Critère exact",)); text=result.task_paths[0].read_text(encoding="utf-8"); self.assertIn("REQ-001: Exigence",text); self.assertIn("Décision",text); self.assertIn("Hypothèse",text); manifest=json.loads(result.manifest.read_text(encoding="utf-8")); self.assertEqual(manifest["task_order"],["TASK-001"])
 def test_generated_tasks_persist_the_default_technical_profile(self):
  result=TaskGenerator(plans_dir=self.store.root).generate(self.paths.directory.name)
  manifest=json.loads(result.manifest.read_text(encoding="utf-8"))
  self.assertEqual(result.test_preset,"python-unittest")
  self.assertEqual(manifest["test_preset"],"python-unittest")
  self.assertIn("Profil technique DevLoop : python-unittest",result.task_paths[0].read_text(encoding="utf-8"))
 def test_existing_v03_manifest_without_profile_stays_compatible(self):
  first=TaskGenerator(plans_dir=self.store.root).generate(self.paths.directory.name)
  legacy=json.loads(first.manifest.read_text(encoding="utf-8")); legacy.pop("test_preset")
  first.manifest.write_text(json.dumps(legacy,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
  second=TaskGenerator(plans_dir=self.store.root).generate(self.paths.directory.name)
  self.assertEqual(second.test_preset,"python-unittest")
  self.assertNotIn("test_preset",json.loads(second.manifest.read_text(encoding="utf-8")))
 def test_generation_is_idempotent_and_detects_modified_document(self):
  generator=TaskGenerator(plans_dir=self.store.root); first=generator.generate(self.paths.directory.name); second=generator.generate(self.paths.directory.name); self.assertEqual(first.manifest.read_bytes(),second.manifest.read_bytes()); first.task_paths[0].write_text("changed",encoding="utf-8")
  with self.assertRaisesRegex(ValueError,"modified"): generator.generate(self.paths.directory.name)
 def test_refuses_blocked_and_unsafe_task_identifiers(self):
  blocked=data(); blocked["blocking_questions"]=["Important ?"]; self.store.write(self.paths.plan,blocked)
  with self.assertRaisesRegex(ValueError,"not valid"): TaskGenerator(plans_dir=self.store.root).generate(self.paths.directory.name)
  unsafe=data(); unsafe["tasks"][0]["id"]="../escape"; self.store.write(self.paths.plan,unsafe)
  with self.assertRaisesRegex(ValueError,"unsafe"): TaskGenerator(plans_dir=self.store.root).generate(self.paths.directory.name)
if __name__=="__main__":unittest.main()
