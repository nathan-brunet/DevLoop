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
 def test_accepts_docker_values_but_not_authorization(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'c.toml'; p.write_text('[projects.x]\nproject="r"\ntask="t"\ntest_backend="docker"\ndocker_image="python:3.12-slim"\ndocker_memory="256m"\ndocker_cpus="0.5"\ndocker_pids_limit=64\n',encoding='utf-8')
   item=profile('x',p); self.assertEqual(item.values['test_backend'],'docker')
   p.write_text('[projects.x]\nproject="r"\ntask="t"\nallow_docker_test_execution=true\n',encoding='utf-8')
   with self.assertRaisesRegex(ValueError,'unknown'): load_profiles(p)
 def test_persists_explicit_laravel_database_selection_without_authorizing_docker(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'c.toml'; p.write_text('[projects.api]\nproject="r"\ntask="t"\ntest_preset="laravel-api"\ntest_backend="docker"\ndocker_image="devloop-laravel-api:local"\nlaravel_database_engine="mysql"\nmysql_image="mysql:8.4"\n',encoding='utf-8')
   item=profile('api',p); self.assertEqual(item.values['laravel_database_engine'],'mysql'); self.assertEqual(item.values['mysql_image'],'mysql:8.4')
   p.write_text('[projects.api]\nproject="r"\ntask="t"\nlaravel_database_engine="mysql"\n',encoding='utf-8')
   with self.assertRaisesRegex(ValueError,'mysql_image'): load_profiles(p)
if __name__=='__main__':unittest.main()
