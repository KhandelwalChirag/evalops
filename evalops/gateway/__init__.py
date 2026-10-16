"""Model gateway: transcripts, usage capture, cost accounting, retries.

All model traffic in a trial flows through a per-trial proxy (design doc §3,
D3). That is what makes cost attribution, budget kill-switches, and transcript
capture work regardless of harness.
"""

from evalops.gateway.base import GatewayRecorder, ModelCallRecord, read_costs
from evalops.gateway.pricing import estimate_cost
from evalops.gateway.proxy import GatewayConfig, GatewayProxy

__all__ = [
    "GatewayRecorder",
    "ModelCallRecord",
    "read_costs",
    "estimate_cost",
    "GatewayConfig",
    "GatewayProxy",
]
