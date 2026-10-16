"""Execution layer: provider abstraction + implementations.

The only things the rest of the system knows about execution:

- `ExecutionProvider.create(recipe, purpose)` -> fresh `Sandbox`
- `Sandbox.exec / put_text / get_text / exists / tree_hash / diff / apply_patch`

The patch contract deserves emphasis: `diff()` returns an opaque string that
only the matching `apply_patch()` must understand. The Docker provider uses git
unified diffs; the fake provider uses a JSON file-tree diff. Nothing above the
execution layer parses patches.
"""

from evalops.exec.base import ExecResult, ExecutionProvider, Sandbox, SandboxError

__all__ = ["ExecResult", "ExecutionProvider", "Sandbox", "SandboxError"]
