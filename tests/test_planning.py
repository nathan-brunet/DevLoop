from __future__ import annotations
import json, tempfile, unittest
from pathlib import Path
from importlib.resources import files
from devloop.planning import load_specification,plan_from_json,validate_plan,PlanStatus,PlanStore

def payload() -> dict:
 return {"project_name":"Demo","summary":"Résumé","objectives":["Objectif"],"architecture":"stdlib","technologies":["Python"],"decisions":["simple"],"requirements":[{"id":"REQ-001","text":"faire","source":"specification"}],"assumptions":[],"blocking_questions":[],"risks":[],"validation_strategy":"unittest","tasks":[{"id":"TASK-001","title":"Base","description":"Créer base","objective":"base","scope":["app.py"],"requirement_ids":["REQ-001"],"dependencies":[],"acceptance_criteria":["fonctionne"],"constraints":["stdlib"],"test_strategy":"unittest"}]}
class PlanningTests(unittest.TestCase):
 def test_loads_specification_preserving_original_and_fingerprint(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/"PROJECT.md"; p.write_text("# Démo\n\nTexte\n\n## Objectifs\n- A\n\n## Fonctionnalités\n- B\n",encoding="utf-8")
   spec=load_specification(p); self.assertEqual(spec.original,p.read_text(encoding="utf-8")); self.assertEqual(spec.objectives,("A",)); self.assertEqual(spec.features,("B",)); self.assertEqual(len(spec.fingerprint),64)
 def test_valid_plan_and_deterministic_topological_order(self):
  data=payload(); data["tasks"].append({**data["tasks"][0],"id":"TASK-002","title":"Suite","dependencies":["TASK-001"]})
  plan=plan_from_json(data); validation=validate_plan(plan); self.assertEqual(validation.status,PlanStatus.VALID); self.assertEqual(validation.task_order,("TASK-001","TASK-002"))
 def test_rejects_duplicate_unknown_self_and_cycle_dependencies(self):
  data=payload(); data["tasks"][0]["dependencies"]=["TASK-404","TASK-001"]
  data["tasks"].append({**data["tasks"][0],"id":"TASK-002","dependencies":["TASK-001"]})
  result=validate_plan(plan_from_json(data)); self.assertEqual(result.status,PlanStatus.INVALID); self.assertTrue(any("unknown" in x for x in result.errors)); self.assertTrue(any("itself" in x for x in result.errors))
  data=payload(); data["tasks"].append({**data["tasks"][0],"id":"TASK-002","dependencies":["TASK-001"]}); data["tasks"][0]["dependencies"]=["TASK-002"]
  self.assertTrue(any("cycle" in x for x in validate_plan(plan_from_json(data)).errors))
 def test_rejects_uncovered_requirements_and_blocks_questions(self):
  data=payload(); data["requirements"].append({"id":"REQ-002","text":"autre","source":"specification"}); data["blocking_questions"]=["Choix important ?"]
  result=validate_plan(plan_from_json(data)); self.assertEqual(result.status,PlanStatus.BLOCKED); self.assertEqual(result.uncovered_requirements,("REQ-002",))
 def test_store_lists_and_opens_without_agent(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d); spec=(root/"P.md"); spec.write_text("Projet",encoding="utf-8"); store=PlanStore(root/"plans"); paths=store.create(load_specification(spec),root,"head","fingerprint",{})
   self.assertEqual(store.list(),(paths.directory.name,)); self.assertEqual(store.open(paths.directory.name).specification.read_text(encoding="utf-8"),"Projet")
 def test_blocked_plan_keeps_decisions_and_hypotheses(self):
  data=payload(); data["decisions"]=["Conserver les espaces internes"]; data["assumptions"]=["ValueError pour entrée vide"]; data["blocking_questions"]=["Deux exigences incompatibles"]
  plan=plan_from_json(data); result=validate_plan(plan); self.assertEqual(result.status,PlanStatus.BLOCKED); self.assertEqual(plan.decisions,("Conserver les espaces internes",)); self.assertEqual(plan.assumptions,("ValueError pour entrée vide",))
 def test_prompt_contains_autonomy_and_independent_test_policy(self):
  prompt=files("devloop").joinpath("prompts","planner.md").read_text(encoding="utf-8")
  self.assertIn("décisions techniques courantes et réversibles",prompt); self.assertIn("blocking_questions",prompt); self.assertIn("chaque tâche doit donc livrer un incrément cohérent",prompt); self.assertIn("{technical_profile}",prompt); self.assertNotIn("python -B -m unittest discover -s tests -v",prompt)
if __name__=="__main__":unittest.main()
