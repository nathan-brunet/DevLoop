from __future__ import annotations
import tempfile, unittest
from pathlib import Path
from devloop.project_config import load_profiles, profile
class ProjectConfigTests(unittest.TestCase):
 def test_loads_multiple_profiles_and_resolves_paths(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d); (p/'cfg.toml').write_text('[projects.one]\nproject="repo"\ntask="TASK.md"\nmode="repair"\n[projects.two]\nproject="other"\ntask="x.md"\n',encoding='utf-8')
   items=load_profiles(p/'cfg.toml'); self.assertEqual(items['one'].project,p/'repo'); self.assertEqual(items['one'].task,p/'repo'/'TASK.md'); self.assertEqual(len(items),2)
 def test_rejects_unknown_invalid_and_missing_profiles(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'c.toml'; p.write_text('[projects.x]\nproject="r"\ntask="t"\nunknown=true\n',encoding='utf-8')
   with self.assertRaisesRegex(ValueError,'unknown'):load_profiles(p)
   p.write_text('[projects.x]\nproject="r"\ntask="t"\nmode="bad"\n',encoding='utf-8')
   with self.assertRaisesRegex(ValueError,'invalid'):profile('x',p)
if __name__=='__main__':unittest.main()
