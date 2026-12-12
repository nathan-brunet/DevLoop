from __future__ import annotations
import unittest
from devloop.budget import BudgetLimits, BudgetManager
from devloop.models import CodexUsage
class BudgetTests(unittest.TestCase):
 def test_disabled_and_calls_limit(self):
  budget=BudgetManager(BudgetLimits()); self.assertIsNone(budget.allowed())
  budget=BudgetManager(BudgetLimits(max_agent_calls=1)); budget.record('a','developer',CodexUsage(10,4,0,3,2)); self.assertEqual(budget.allowed(),'max_agent_calls')
 def test_cached_and_reasoning_are_not_double_counted(self):
  b=BudgetManager(BudgetLimits()); b.record('a','developer',CodexUsage(10,4,0,3,2)); s=b.snapshot()
  self.assertEqual((s.input_tokens,s.cached_input_tokens,s.uncached_input_tokens,s.output_tokens),(10,4,6,3))
 def test_unknown_and_duplicate_usage(self):
  b=BudgetManager(BudgetLimits(max_input_tokens=1)); b.record('a','reviewer',CodexUsage()); b.record('a','reviewer',CodexUsage(10,0,0,1,0))
  self.assertEqual(b.snapshot().agent_calls,1); self.assertEqual(b.snapshot().unknown_usage_calls,1); self.assertEqual(b.allowed(),'unknown_usage')
 def test_zero_token_limit_and_invalid_usage_are_refused(self):
  self.assertEqual(BudgetManager(BudgetLimits(max_input_tokens=0)).allowed(),'max_input_tokens')
  b=BudgetManager(BudgetLimits())
  with self.assertRaisesRegex(ValueError,'invalid'):
   b.record('bad','developer',{'input_tokens':-1})
  with self.assertRaisesRegex(ValueError,'cached'):
   b.record('bad-cache','developer',CodexUsage(1,2,0,0,0))
  b.record('zero','developer',CodexUsage(0,0,0,0,0)); self.assertEqual(b.snapshot().unknown_usage_calls,0)
if __name__=='__main__': unittest.main()
