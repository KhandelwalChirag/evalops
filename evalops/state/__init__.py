"""Durable local control-plane state.

The measurement kernel (``orchestrator/``) is intentionally append-only in the
evidence bundle. This package adds the *mutable* operational view a local
operator needs: which run is live, which trials reached a terminal state, what
was spent, and what to do after the host reboots.

SQLite is the store. It ships with Python, supports WAL, and a single local
process can hold a transaction without a service.
"""

from evalops.state.store import RunStateStore, StateStoreError

__all__ = ["RunStateStore", "StateStoreError"]
