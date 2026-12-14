from __future__ import annotations

import builtins
import importlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch


class WebStaticContainerTests(unittest.TestCase):
    def test_container_entrypoint_imports_without_agent_dependencies(self) -> None:
        original_import = builtins.__import__
        saved = {name: value for name, value in sys.modules.items() if name == "devloop" or name.startswith("devloop.")}
        for name in tuple(saved):
            sys.modules.pop(name, None)
        try:
            def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
                if name.startswith("jsonschema"):
                    raise ModuleNotFoundError("jsonschema intentionally unavailable")
                return original_import(name, globals, locals, fromlist, level)
            with patch("builtins.__import__", side_effect=guarded_import):
                module = importlib.import_module("devloop.web_static_container")
            self.assertTrue(callable(module.main))
            with (
                patch.dict("os.environ", {"DEVLOOP_WEB_STATIC_CONTRACT": module.WEB_STATIC_VALIDATOR_CONTRACT}),
                patch.object(module, "WebStaticValidator") as validator,
            ):
                validator.return_value.run.return_value = SimpleNamespace(stdout="{}", stderr="", exit_code=0)
                self.assertEqual(0, module.main())
                validator.return_value.run.assert_called_once()
        finally:
            for name in tuple(sys.modules):
                if name == "devloop" or name.startswith("devloop."):
                    sys.modules.pop(name, None)
            sys.modules.update(saved)


if __name__ == "__main__":
    unittest.main()
