from __future__ import annotations
import json, tempfile, unittest
from pathlib import Path
from devloop.project_context import MAX_CONTEXT_CHARS, add_completed, initial, render, save

class ProjectContextTests(unittest.TestCase):
 def test_initial_context_contains_plan_project_run_and_global_fields(self):
  c=initial("plan-1",Path("C:/project"),"run-1",{"summary":"s","decisions":["d"],"technologies":["Python"],"tasks":[{"constraints":["stdlib"]}]})
  self.assertEqual((c["plan_id"],c["project_run_id"],c["technologies"],c["constraints"]),("plan-1","run-1",["Python"],["stdlib"]))
 def test_context_persists_atomically_outside_target(self):
  with tempfile.TemporaryDirectory() as d:
   path=save(Path(d),initial("p",Path("target"),"r",{})); self.assertEqual(path.name,"context.json"); self.assertTrue(path.is_file()); self.assertFalse((Path(d)/"context.json.tmp").exists())
 def test_large_render_is_valid_bounded_and_marks_omission(self):
  c=initial("p",Path("x"),"r",{"summary":"x"*20000}); text=render(c); self.assertLessEqual(len(text),MAX_CONTEXT_CHARS); self.assertTrue(json.loads(text)["omitted"])
 def test_completed_context_keeps_verified_report_fields(self):
  c=initial("p",Path("x"),"r",{}); add_completed(c,"TASK-1","abc",{"steps":[{"stage":"implementation","report":{"summary":"done","files_changed":["a.py"]}}],"last_test_status":"passed","last_reviewer_verdict":"approved"}); self.assertEqual(c["completed_tasks"][0]["files"],["a.py"])
 def test_individual_context_is_optional(self):
  self.assertIn("omitted",json.loads(render(initial("p",Path("x"),"r",{}))))
 def test_huge_decision_never_exceeds_limit(self):
  c=initial("p",Path("x"),"r",{"decisions":["d"*10000]}); text=render(c); self.assertLessEqual(len(text),MAX_CONTEXT_CHARS); self.assertTrue(json.loads(text)["omitted"])
 def test_four_completed_tasks_mark_omitted(self):
  c=initial("p",Path("x"),"r",{}); c["completed_tasks"]=[{"id":str(i)} for i in range(4)]; self.assertTrue(json.loads(render(c))["omitted"])
 def test_problems_and_recommendations_are_accumulated(self):
  c=initial("p",Path("x"),"r",{}); add_completed(c,"A","a",{"unresolved_issues":["problem"],"steps":[{"stage":"review","report":{"recommendations":["recommend"]}}]}); add_completed(c,"B","b",{}); self.assertEqual((len(c["open_problems"]),len(c["open_recommendations"])),(1,1))
 def test_report_fields_are_read_from_orchestrator_shape(self):
  c=initial("p",Path("x"),"r",{}); add_completed(c,"A","a",{"steps":[{"stage":"implementation","report":{"summary":"done","files_changed":["x"]}}],"last_test_status":"passed","last_reviewer_verdict":"approved"}); self.assertEqual(c["completed_tasks"][0]["summary"],"done")
