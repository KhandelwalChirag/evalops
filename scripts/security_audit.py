#!/usr/bin/env python3
"""Dependency audit entry point (OSS-011).

Usage::

    python scripts/security_audit.py            # lockfile invariants (offline)
    python scripts/security_audit.py --live     # + pip-audit advisory query
    python scripts/security_audit.py --json

Exit codes: 0 = clean (or live audit honestly skipped), 1 = findings.
The implementation lives in :mod:`benchy.supply_chain` so tests import the
same code the CLI runs.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchy.supply_chain import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
