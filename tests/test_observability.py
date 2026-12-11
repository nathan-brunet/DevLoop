from __future__ import annotations
import json, tempfile, unittest
from pathlib import Path
from devloop.codex_client import CodexClient
from devloop.workflow_reports import classify_issues, list_workflows

class ObservabilityTests(unittest.TestCase):
 def test_known_and_malformed_stream_events_are_safe(self):
  received=[]
  CodexClient._notify(received.append,'{"type":"item.completed","item":{"type":"command"}}\n')
  CodexClient._notify(received.append,'not json\n')
  CodexClient._notify(received.append,'{"type":3}\n')
  self.assertEqual([item.event_type for item in received],["item.completed"])
 def test_stable_issue_ids_do_not_trust_reviewer_ids(self):
  steps=[{"stage":"review","report":{"issues":[{"id":"ISSUE-001","file":"a.py","description":"bug","suggested_fix":"fix","category":"bug"}]}},
         {"stage":"review","report":{"issues":[{"id":"ISSUE-001","file":"b.py","description":"other","suggested_fix":"fix","category":"bug"}]}}]
  _, unresolved=classify_issues(steps)
  self.assertEqual([item["id"] for item in unresolved],["DL-ISSUE-001","DL-ISSUE-002"])
 def test_list_tolerates_incomplete_and_corrupt_workflows(self):
  with tempfile.TemporaryDirectory() as directory:
   root=Path(directory); good=root/'workflow-good'; good.mkdir()
   (good/'config.json').write_text(json.dumps({'original_project_dir':'C:/proj','mode':'repair','workspace_mode':'worktree'}),encoding='utf-8')
   (good/'state.json').write_text(json.dumps({'phase':'tested','corrections':1}),encoding='utf-8')
   bad=root/'workflow-bad'; bad.mkdir(); (bad/'report.json').write_text('{',encoding='utf-8')
   rows=list_workflows(root)
   self.assertEqual(len(rows),2); self.assertEqual(rows[0].workflow_id,'workflow-good')

if __name__ == '__main__': unittest.main()
