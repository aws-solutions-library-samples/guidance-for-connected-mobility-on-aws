"""conftest.py — add the repo root to sys.path so
`from services.vehicle_snapshot.derive import ...` resolves when running
pytest from `services/` (the Verify command in task 1.2).
"""
import os
import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
