from __future__ import annotations
import unittest
from devloop.orchestrator import _persisted_problems
from devloop.workflow_reports import classify_issues

class BudgetResumeRegressionTests(unittest.TestCase):
 def _state(self, pending=None):
  return {'pending_problems': pending or [], 'last_test_report': {'status':'failed','exit_code':1},
   'last_reviewer_report': {'report_status':'changes_required','report': {'issues':[{'id':'ISSUE-001','blocking':True,'description':'broken','suggested_fix':'fix'}]}}}
 def test_reconstructs_correction_from_valid_persisted_reviewer_report(self):
  problems=_persisted_problems(self._state())
  self.assertEqual(len(problems),2); self.assertIn('ISSUE-001',problems[0])
 def test_refuses_incoherent_persisted_review(self):
  state=self._state(); state['last_reviewer_report']['report_status']='approved'
  self.assertEqual(_persisted_problems(state),[])
 def test_blocking_issue_remains_open_without_a_new_review(self):
  steps=[{'stage':'review','report':{'issues':[{'id':'ISSUE-001','blocking':True,'file':'a','description':'broken','suggested_fix':'fix','category':'bug'}]}}]
  _, open_issues=classify_issues(steps)
  self.assertEqual(open_issues[0]['status'],'open')

if __name__ == '__main__': unittest.main()
