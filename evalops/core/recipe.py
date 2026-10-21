"""Environment recipes.

A recipe is the *frozen, minimal description* of how to build a task
environment. Everything downstream cites the recipe hash; nothing may mutate a
frozen recipe (design doc §3 D7/D8, §4). Repairs are new recipes that must pass
the same gates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from evalops.core.hashing import hash_json
from evalops.core.models import Task


@dataclass
class Recipe:
    recipe_id: str
    base_image: str
    setup: list[str] = field(default_factory=list)
    test_command: str = "python -m pytest -q"
    workdir: str = "/workspace"
    network: bool = False
    timeout_seconds: int = 600
    adapter: str = "generic"
    adapter_version: str = "0"
    metadata: dict[str, Any] = field(default_factory=dict)
    # Optional image build (Terminal-Bench / Harbor style). When set, the image
    # is built from `dockerfile` + `build_context` and `image_tag` is its
    # content-addressed cache key.
    build_context: Optional[str] = None
    dockerfile: Optional[str] = None
    image_tag: Optional[str] = None
    # Artifact-mode tasks don't need a git baseline in the workspace.
    manage_git: bool = True
    # Declared environment resources (cpus, memory_mb). Applied by providers
    # that support limits, so a benchmark runs under the resources it specifies.
    resources: dict[str, Any] = field(default_factory=dict)
    # Starting workspace for patch-mode tasks (path -> contents), seeded before
    # setup and before the baseline commit. Part of the recipe identity: a
    # different starting tree is a different environment.
    seed_files: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe_id": self.recipe_id,
            "base_image": self.base_image,
            "setup": list(self.setup),
            "test_command": self.test_command,
            "workdir": self.workdir,
            "network": self.network,
            "timeout_seconds": self.timeout_seconds,
            "adapter": self.adapter,
            "adapter_version": self.adapter_version,
            "metadata": dict(self.metadata),
            "build_context": self.build_context,
            "dockerfile": self.dockerfile,
            "image_tag": self.image_tag,
            "manage_git": self.manage_git,
            "resources": dict(self.resources),
            "seed_files": dict(self.seed_files),
        }

    def hash(self) -> str:
        """Deterministic identity of the recipe. Once produced, it never changes
        for a given artifact; a repair creates a new recipe with a new hash."""
        return hash_json(self.to_dict())

    @classmethod
    def from_task(
        cls,
        task: Task,
        *,
        adapter: str = "generic",
        adapter_version: str = "0",
        extra_setup: Optional[list[str]] = None,
        baseline_files: Optional[dict[str, str]] = None,
    ) -> "Recipe":
        setup = list(task.setup)
        if extra_setup:
            setup.extend(extra_setup)
        metadata: dict[str, Any] = {"task_id": task.task_id, "benchmark": task.benchmark}
        if baseline_files is not None:
            # Provider-specific seed data (used by the fake provider). Real
            # providers receive their baseline from the image/checkout, so this
            # is inert metadata for them.
            metadata["baseline_files"] = baseline_files
        recipe_id = hash_json(
            {"task": task.fingerprint(), "adapter": adapter, "adapter_version": adapter_version}
        )[:16]
        return cls(
            recipe_id=recipe_id,
            base_image=task.base_image,
            setup=setup,
            test_command=task.test_command,
            workdir=task.workdir,
            network=task.network,
            timeout_seconds=task.timeout_seconds,
            adapter=adapter,
            adapter_version=adapter_version,
            metadata=metadata,
            seed_files=dict(task.files),
        )
