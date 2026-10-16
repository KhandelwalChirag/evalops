"""LLM supervisor seam (Phase 4).

Intentionally empty. The deterministic sentinel must be able to safe-hold a
run without this component; the LLM supervisor only ever *proposes* actions
from the capability lattice, and every proposal is recorded as an episode.

Implementation sketch for Phase 4:
- consume `HeartbeatDigest`
- propose actions of type from the lattice only (validated by `actions.validate`)
- fetch raw evidence lazily via the artifact store when a proposal needs it
- proposals flow through the same episode log; nothing is auto-applied unless
  its type is in `AUTONOMOUS`
"""

from __future__ import annotations

from evalops.supervisor.actions import Action
from evalops.supervisor.digest import HeartbeatDigest


class LlmSupervisorStub:
    def propose(self, digest: HeartbeatDigest) -> list[Action]:
        return []
