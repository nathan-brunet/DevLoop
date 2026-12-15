"""Fixed entry point shipped inside the trusted React/Vite Docker image."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from .react_vite import REACT_VITE_BUILD_EVIDENCE, REACT_VITE_TOOLCHAIN_CONTRACT, ReactViteBuilder


def main() -> int:
    """Compile only the read-only snapshot through the DevLoop toolchain."""
    if os.environ.get("DEVLOOP_REACT_VITE_CONTRACT") != REACT_VITE_TOOLCHAIN_CONTRACT:
        print(json.dumps({
            "format": REACT_VITE_BUILD_EVIDENCE,
            "toolchain_lock_sha256": "0" * 64,
            "controls_executed": 1,
            "controls_passed": [],
            "controls_failed": [{"file": "toolchain", "message": "Contrat React/Vite Docker incompatible."}],
            "artifacts": [],
        }, ensure_ascii=False, sort_keys=True))
        return 1
    execution = ReactViteBuilder().build(Path("/workspace"),
                                         trusted_lock=Path("/opt/devloop-toolchain/package-lock.json"),
                                         trusted_vite_config=Path("/opt/devloop-toolchain/vite.config.js"),
                                         timeout_seconds=86400.0)
    print(execution.stdout)
    if execution.stderr:
        print(execution.stderr, file=sys.stderr)
    return execution.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
