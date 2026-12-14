from __future__ import annotations
import tempfile, unittest, subprocess
from pathlib import Path
from devloop.agents.global_reviewer import GlobalReviewerAgent, global_reviewer_schema
from devloop.models import CodexRunResult, CodexUsage, RunPaths, RunStatus

class Client:
 def __init__(self,value): self.value=value; self.calls=0
 def run(self,*args,**kwargs):
  self.calls+=1; self.prompt=args[0]; d=Path(kwargs['runs_dir'])/'run'; d.mkdir(parents=True,exist_ok=True); p=RunPaths(d,d/'p',d/'e',d/'s',d/'r',d/'m')
  return CodexRunResult(RunStatus.SUCCEEDED,'',0,.1,p,structured_response=self.value,usage=CodexUsage(input_tokens=1,output_tokens=1))
def payload(statuses=('passed','passed'),verdict='approved'):
 return {'verdict':verdict,'summary':'ok','requirements':[{'requirement_id':'REQ-1','status':statuses[0],'evidence':'code'},{'requirement_id':'REQ-2','status':statuses[1],'evidence':'tests'}],'omitted_requirements':[],'blocking_problems':[],'non_blocking_problems':[],'recommendations':[],'historical_reassessment':[],'limitations':[]}
class GlobalReviewerTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory(); self.root=Path(self.temp.name); (self.root/'x').write_text('x')
  for args in (('init',),('config','user.email','t@x'),('config','user.name','t'),('add','x'),('commit','-m','x')): subprocess.run(['git','-C',str(self.root),*args],check=True,capture_output=True)
 def tearDown(self): self.temp.cleanup()
 def test_global_approval_has_exact_requirements(self):
  client=Client(payload()); run=GlobalReviewerAgent(client,runs_dir=self.root/'runs').review(self.root,{},('REQ-1','REQ-2'))
  self.assertEqual(run.report.verdict,'approved'); self.assertEqual(client.calls,1)
 def test_prompt_distinguishes_devloop_checkpoints_from_agent_operations(self):
  client=Client(payload()); GlobalReviewerAgent(client,runs_dir=self.root/'runs').review(self.root,{'deterministic_controls':{'checkpoints':[]}},('REQ-1','REQ-2'))
  self.assertIn('ne constitue donc pas un commit réalisé par un agent IA',client.prompt)
  self.assertIn('commit, push ou déploiement réellement établi',client.prompt)
 def test_prompt_describes_the_selected_technical_profile_as_data(self):
  client=Client(payload()); GlobalReviewerAgent(client,runs_dir=self.root/'runs').review(self.root,{'technical_profile':{'identifier':'python-unittest','evidence_kind':'unittest-text'}},('REQ-1','REQ-2'))
  self.assertIn('"identifier": "python-unittest"',client.prompt)
  self.assertIn('technical_profile',client.prompt)
 def test_global_unmet_requirement_requires_changes(self):
  value=payload(('failed','passed'),'changes_required'); value['blocking_problems']=['missing']; run=GlobalReviewerAgent(Client(value),runs_dir=self.root/'runs').review(self.root,{},('REQ-1','REQ-2'))
  self.assertEqual(run.report.requirements[0].status,'failed')
 def test_global_report_rejects_omitted_requirement(self):
  value=payload(); value['requirements'].pop(); run=GlobalReviewerAgent(Client(value),runs_dir=self.root/'runs').review(self.root,{},('REQ-1','REQ-2'))
  self.assertIsNone(run.report); self.assertIn('exactly once',run.validation_error)
 def test_global_report_rejects_inconsistent_verdict(self):
  value=payload(('failed','passed'),'approved'); run=GlobalReviewerAgent(Client(value),runs_dir=self.root/'runs').review(self.root,{},('REQ-1','REQ-2'))
  self.assertIsNone(run.report); self.assertIn('inconsistent',run.validation_error)
 def test_real_historical_pair_fixture_is_accepted(self):
  value=payload(); value['historical_reassessment']=[{'task_id':'TASK-01','problem_id':'DL-ISSUE-001','status':'resolved','evidence':'Preuve explicite'}]; value['omitted_requirements']=[]
  run=GlobalReviewerAgent(Client(value),runs_dir=self.root/'runs').review(self.root,{},('REQ-1','REQ-2'),historical_ids=(('TASK-01','DL-ISSUE-001'),))
  self.assertEqual(run.report.verdict,'approved'); self.assertIn('omitted_requirements',global_reviewer_schema()['required'])
 def test_historical_pair_rejects_wrong_or_duplicate_members(self):
  for rows in ([{'task_id':'TASK-X','problem_id':'DL-ISSUE-001','status':'resolved','evidence':'x'}],[{'task_id':'TASK-01','problem_id':'OTHER','status':'resolved','evidence':'x'}],[{'task_id':'TASK-01','problem_id':'DL-ISSUE-001','status':'resolved','evidence':'x'},{'task_id':'TASK-01','problem_id':'DL-ISSUE-001','status':'resolved','evidence':'x'}]):
   with self.subTest(rows=rows):
    value=payload(); value['historical_reassessment']=rows; value['omitted_requirements']=[]
    run=GlobalReviewerAgent(Client(value),runs_dir=self.root/'runs').review(self.root,{},('REQ-1','REQ-2'),historical_ids=(('TASK-01','DL-ISSUE-001'),))
    self.assertIsNone(run.report); self.assertIn('exactly once',run.validation_error)
