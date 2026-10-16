"""Harness adapters: the contract every agent integration implements.

Adapters are deliberately thin. They install a harness inside a sandbox and
invoke it headlessly against one task, routing model traffic through the
gateway. Everything else (provisioning, patching, verification, evidence) is
the platform's job, not the adapter's.

Capabilities are declared, not assumed: `resume_mode` in particular is a
truthful statement about the harness ("none" is the common case), and it is
recorded in the run manifest (design doc §3, D4).
"""

from evalops.adapters.base import AdapterCapabilities, AgentResult, HarnessAdapter

__all__ = ["AdapterCapabilities", "AgentResult", "HarnessAdapter"]
