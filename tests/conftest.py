"""Suite-wide isolation: leave the product's live console alone.

Every test in this tree runs while the *product* may be serving on the default
port -- the console a stranger opens after the launch post. The guard installed
here makes the two ways a test could hurt it fail loudly instead of silently:

* a bind on the product default port raises (tests start their own server on an
  ephemeral or explicitly pinned port);
* a signal to a pid this session did not spawn raises (a test may stop its own
  children only).

The end-of-session check reports whether the socket that owned the default port
at session start still owns it. It *reports* rather than fails, because the two
in-process routes to that server are already refused above, while an operator
running ``benchy-service restart`` must not turn an unrelated PR red; set
``BENCHY_TEST_GUARD=strict`` to make a change fatal for an audit.

Background: t_64ffb812 -- the live API was shut down cleanly three times inside
gate windows. This guard is what caught the third one (a foreign ``kill -TERM``
at 18:37:20) in the gate log, and it makes the next one attributable.
"""

from __future__ import annotations

import os
import sys
import warnings

import pytest

from _isolation import IsolationGuard, product_default_port


@pytest.fixture(scope="session", autouse=True)
def product_default_port_is_sacred():
    """Guard the live console's port and process for the whole session."""
    strict = os.environ.get("BENCHY_TEST_GUARD", "").strip().lower() == "strict"
    guard = IsolationGuard(product_default_port(), strict=strict)
    guard.install()
    try:
        yield guard
    finally:
        guard.uninstall()
        changed = guard.verify_untouched()
        if changed:
            # Loud on stderr (the gate redirects it into ops/reports/ci/*.log)
            # and in the warnings summary, without charging this PR for it.
            print(f"\nisolation guard: {changed}", file=sys.stderr, flush=True)
            warnings.warn(changed, stacklevel=1)
