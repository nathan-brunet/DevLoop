from __future__ import annotations
import json, tempfile, unittest, subprocess
from pathlib import Path
from unittest.mock import patch
from devloop.agents.global_reviewer import GlobalReviewerAgent, global_reviewer_schema
from devloop.models import CodexRunResult, CodexUsage, RunPaths, RunStatus
from devloop.project_global_review import _agent_command_observations, _historical_blocking, _historical_problem_provenance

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
 def test_global_prompt_has_utf8_and_observation_limits(self):
  client=Client(payload()); GlobalReviewerAgent(client,runs_dir=self.root/'runs').review(self.root,{'agent_command_observations':{'complete':True}},('REQ-1','REQ-2'))
  self.assertIn('Get-Content -Encoding UTF8',client.prompt)
  self.assertIn('sans garantir',client.prompt)
  self.assertIn('sans certification exhaustive',client.prompt)
  self.assertIn('certification exhaustive ne suffit pas',client.prompt)
 def test_global_prompt_distinguishes_scoped_procedural_evidence_from_a_violation(self):
  evidence={'agent_command_observations':{'complete':True,'restricted_host_tool_commands_observed':[]},
            'deterministic_controls':{'checkpoints':[{'created_by':'DevLoop deterministic checkpoint manager','verified':True}]}}
  client=Client(payload()); GlobalReviewerAgent(client,runs_dir=self.root/'runs').review(self.root,evidence,('REQ-1','REQ-2'))
  self.assertIn('preuves pertinentes',client.prompt)
  self.assertIn('violation',client.prompt)
  self.assertIn('journaux sont incomplets, manquants, contradictoires',client.prompt)
  self.assertIn('trace Git ou un journal établissant un commit manuel reste une violation',client.prompt)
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
 def test_command_observations_are_bounded_and_do_not_claim_absence(self):
  runs=self.root/'runs'; planner=runs/'planner'; developer=runs/'developer'
  planner.mkdir(parents=True); developer.mkdir(parents=True)
  planner.joinpath('events.jsonl').write_text(json.dumps({'type':'item.completed','item':{'id':'one','type':'command_execution','command':'powershell Get-Content -Encoding UTF8 PROJECT.md'}})+'\n',encoding='utf-8')
  developer.joinpath('events.jsonl').write_text(json.dumps({'type':'item.started','item':{'id':'pending','type':'command_execution','command':'docker.exe run ignored'}})+'\n'+json.dumps({'type':'item.completed','item':{'id':'two','type':'command_execution','command':'npm install unexpected'}})+'\n',encoding='utf-8')
  summary=_agent_command_observations({'planner_logs':str(planner)},[{'steps':[{'stage':'implementation','logs':str(developer)}]}],runs)
  self.assertEqual(summary['command_events_observed'],2); self.assertEqual(summary['restricted_host_tool_commands_observed'],['npm'])
  self.assertTrue(summary['complete']); self.assertIn('ne constitue pas une garantie technique absolue',summary['limitation'])
 def test_missing_log_is_explicitly_incomplete(self):
  runs=self.root/'runs'; runs.mkdir()
  summary=_agent_command_observations({'planner_logs':str(runs/'missing')},[],runs)
  self.assertFalse(summary['complete']); self.assertEqual(summary['logs_read'],0)
  self.assertEqual(summary['log_issues'],[{'run_id':'missing','reason':'journal_manquant'}])
 def test_command_after_256_kib_is_observed_without_raw_command_exposure(self):
  runs=self.root/'runs'; planner=runs/'planner'; planner.mkdir(parents=True)
  filler=json.dumps({'type':'item.completed','item':{'id':'ignored','type':'agent_message'}})+'\n'
  command=json.dumps({'type':'item.completed','item':{'id':'late','type':'command_execution','command':'C:/trusted/npm.ps1 install'}})+'\n'
  planner.joinpath('events.jsonl').write_text(filler*3500+command,encoding='utf-8')
  summary=_agent_command_observations({'planner_logs':str(planner)},[],runs)
  self.assertGreater((planner/'events.jsonl').stat().st_size,262144)
  self.assertEqual(summary['command_events_observed'],1); self.assertEqual(summary['restricted_host_tool_commands_observed'],['npm'])
  self.assertTrue(summary['complete']); self.assertNotIn('C:/trusted',json.dumps(summary))
 def test_truncated_or_malformed_log_is_never_complete(self):
  runs=self.root/'runs'; planner=runs/'planner'; planner.mkdir(parents=True)
  planner.joinpath('events.jsonl').write_text('{not-json}\n'+json.dumps({'type':'item.completed','item':{'id':'later','type':'command_execution','command':'npm.cmd install'}})+'\n',encoding='utf-8')
  with patch('devloop.project_global_review._MAX_COMMAND_LOG_BYTES',8):
   summary=_agent_command_observations({'planner_logs':str(planner)},[],runs)
  self.assertFalse(summary['complete'])
  self.assertTrue(any(item['reason'] in {'evenement_json_malforme','journal_tronque'} for item in summary['log_issues']))
 def test_duplicate_event_ids_are_deduplicated_per_session(self):
  runs=self.root/'runs'; first=runs/'first'; second=runs/'second'; first.mkdir(parents=True); second.mkdir(parents=True)
  event=lambda command: json.dumps({'type':'item.completed','item':{'id':'same','type':'command_execution','command':command}})+'\n'
  first.joinpath('events.jsonl').write_text(event('npm.cmd install'),encoding='utf-8')
  second.joinpath('events.jsonl').write_text(event('docker.exe build'),encoding='utf-8')
  summary=_agent_command_observations({'planner_logs':str(first)},[{'steps':[{'stage':'review','logs':str(second)}]}],runs)
  self.assertEqual(summary['command_events_observed'],2)
  self.assertEqual(summary['restricted_host_tool_commands_observed'],['docker','npm'])
 def test_resolution_uncertain_non_blocking_history_stays_non_blocking(self):
  context={'open_problems':[{'task':'T3','problem':{'id':'DL-ISSUE-001','status':'resolution_uncertain','history':[{'blocking':False}]}}]}
  self.assertFalse(_historical_blocking(context,'T3','DL-ISSUE-001'))
  self.assertEqual(_historical_problem_provenance(context),[{'task_id':'T3','problem_id':'DL-ISSUE-001','status':'resolution_uncertain','blocking':False,'latest_review_blocking':False}])
 def test_verified_utf8_is_not_confused_with_a_terminal_misdecode(self):
  source=self.root/'source.txt'; source.write_bytes('Dépense française'.encode('utf-8'))
  self.assertEqual(source.read_text(encoding='utf-8'),'Dépense française')
  self.assertNotEqual(source.read_bytes().decode('cp1252'),'Dépense française')
  source.write_bytes(b'\xff')
  with self.assertRaises(UnicodeDecodeError): source.read_text(encoding='utf-8')
 def test_genuine_blocking_historical_problem_remains_blocking(self):
  context={'open_problems':[{'task':'T3','problem':{'id':'DL-ISSUE-002','status':'open','history':[{'blocking':True}]}}]}
  self.assertTrue(_historical_blocking(context,'T3','DL-ISSUE-002'))
