"""Supervision: capability lattice, deterministic sentinel, digests, episodes."""

from evalops.supervisor.actions import Action, ActionType, AUTONOMOUS, PROPOSAL_ONLY, validate
from evalops.supervisor.digest import HeartbeatDigest, build_digest
from evalops.supervisor.episodes import count_episodes, record_episode
from evalops.supervisor.llm import LlmSupervisor, LlmSupervisorConfig, LlmSupervisorStub
from evalops.supervisor.sentinel import Sentinel, SentinelConfig

__all__ = [
    "Action",
    "ActionType",
    "AUTONOMOUS",
    "PROPOSAL_ONLY",
    "validate",
    "HeartbeatDigest",
    "build_digest",
    "count_episodes",
    "record_episode",
    "LlmSupervisor",
    "LlmSupervisorConfig",
    "LlmSupervisorStub",
    "Sentinel",
    "SentinelConfig",
]
