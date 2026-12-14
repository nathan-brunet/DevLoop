"""Fixed entry point shipped inside the DevLoop web-static Docker image."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from .web_static_validator import WEB_STATIC_VALIDATOR_CONTRACT, WebStaticValidator


def main() -> int:
    """Validate only the read-only project mount with the embedded validator."""
    if os.environ.get("DEVLOOP_WEB_STATIC_CONTRACT") != WEB_STATIC_VALIDATOR_CONTRACT:
        payload = {
            "format": WEB_STATIC_VALIDATOR_CONTRACT,
            "inspected_files": [],
            "controls_executed": 1,
            "controls_passed": [],
            "controls_failed": [{"file": "validator", "message": "Contrat du validateur Docker incompatible."}],
            "limitations": [],
        }
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 1
    execution = WebStaticValidator().run(Path("/workspace"), timeout_seconds=86400.0)
    print(execution.stdout)
    if execution.stderr:
        print(execution.stderr, file=sys.stderr)
    return 0 if execution.exit_code == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
