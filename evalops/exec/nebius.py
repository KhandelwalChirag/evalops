"""Nebius execution provider — registry stub with an honest unsupported reason.

Nebius Compute (VM lifecycle, image build, networking, quota) needs a
different adapter shape from the Modal sandbox API, and the Nebius API
surface drifts faster than a stub should fake. This provider exists so the
registry can name it, ``provider check`` can explain it, and conformance
never reports green for work that was not done.

``startup_check`` returns the reason; ``create`` raises ``SandboxError``
with the same reason. That is the whole contract — no sandboxes, no scores,
no silent success. When a real adapter lands, it must pass the same
conformance suite as Modal (fresh sandbox, parent writes, tree hash,
path-preserving copy-out, idempotent destroy, missing-loud, security
profile, orphan reconcile) before it can be marked supported.
"""

from __future__ import annotations

import os
from typing import Any, Optional

from evalops.core.recipe import Recipe
from evalops.exec.base import ExecutionProvider, Sandbox, SandboxError

NEBIUS_TOKEN = "NEBIUS_IO_TOKEN"

UNSUPPORTED_REASON = (
    "nebius: the Nebius Compute adapter is not implemented yet. Nebius VMs "
    "(lifecycle, images, networking, quota) are a separate adapter shape from "
    "the Modal sandbox API, and an unimplemented provider must not fake green. "
    "Use the Modal, SSH, or local Docker provider for remote runs; the Nebius "
    "adapter must pass the provider conformance suite before it is supported."
)


def nebius_credentials_present() -> bool:
    return bool(os.environ.get(NEBIUS_TOKEN, "") or os.environ.get("NEBIUS_API_KEY", ""))


class NebiusProvider(ExecutionProvider):
    """Registry placeholder: supported=False, every entry point fails loudly."""

    name = "nebius"
    supported = False
    unsupported_reason = UNSUPPORTED_REASON

    def security_profile(self) -> dict[str, Any]:
        return {
            "provider": "nebius",
            "isolation": "not implemented",
            "hard_boundary": False,
            "host_mounts": False,
            "docker_socket": False,
            "non_root": False,
            "network": "not applicable",
            "reason": UNSUPPORTED_REASON,
        }

    def startup_check(self) -> Optional[str]:
        return UNSUPPORTED_REASON

    def create(
        self,
        recipe: Recipe,  # noqa: ARG002 - intentionally unused
        purpose: str,  # noqa: ARG002
        *,
        run_id: str = "",  # noqa: ARG002
        trial_id: str = "",  # noqa: ARG002
    ) -> Sandbox:
        raise SandboxError(UNSUPPORTED_REASON)

    def reconcile(self, run_id: str) -> int:  # noqa: ARG002
        return 0
