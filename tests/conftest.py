"""Suite-wide isolation: leave the product's live console alone.

Every test in this tree runs while the *product* may be serving on the default
port -- the console a stranger opens after the launch post. The guard installed
here makes the two ways a test could hurt it fail loudly instead of silently:

* a bind on the product default port raises (tests start their own server on an
  ephemeral or explicitly pinned port);
* a signal to a pid this session did not spawn raises (a test may stop its own
  children only);
* the socket that owns the default port before the run must still own it after,
  or the session fails.

Background: t_64ffb812 -- the live API was shut down cleanly twice inside gate
windows and nothing in the suite could prove the suite was innocent.
"""

from __future__ import annotations

import pytest

from _isolation import IsolationGuard, product_default_port


@pytest.fixture(scope="session", autouse=True)
def product_default_port_is_sacred():
    """Guard the live console's port and process for the whole session."""
    guard = IsolationGuard(product_default_port())
    guard.install()
    try:
        yield guard
    finally:
        guard.uninstall()
        guard.verify_untouched()
