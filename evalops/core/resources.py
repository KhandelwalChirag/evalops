"""Local node capacity: what this machine can run at once.

A suite that fans out over local workers must not oversubscribe the box: a
Terminal-Bench task declares `cpus` and `memory_mb`, and running four of them
on a 2-core laptop is how a benchmark turns into a flaky one. The scheduler
uses this module to hold back a task whose declared resources do not fit, and
to report the node it planned for.

This is also the seam where a remote provider will plug in later: a "node" is
a place with a capacity, and a provider is a way to reach one. Today there is
exactly one node — the local machine.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# Defaults for a task that declares nothing: assume it is small but not free.
DEFAULT_CPUS = 1
DEFAULT_MEMORY_MB = 1024


@dataclass(frozen=True)
class Capacity:
    cpus: float
    memory_mb: float

    def describe(self) -> str:
        return f"{self.cpus:g} cpu / {self.memory_mb / 1024:.1f} GB"


def host_capacity() -> Capacity:
    """Best-effort capacity of the machine running the orchestrator."""
    cpus = float(os.cpu_count() or 1)
    memory_mb = 0.0
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                memory_mb = float(line.split()[1]) / 1024
                break
    except (OSError, ValueError, IndexError):
        memory_mb = 0.0
    if memory_mb <= 0:
        # No /proc (macOS, containers): assume 4 GB rather than pretending.
        memory_mb = 4096
    return Capacity(cpus=cpus, memory_mb=memory_mb)


def task_requirements(resources: Optional[dict]) -> tuple[float, float]:
    """(cpus, memory_mb) a task declares, with sane defaults for the blanks."""
    resources = resources or {}
    cpus = float(resources.get("cpus") or DEFAULT_CPUS)
    memory_mb = float(resources.get("memory_mb") or DEFAULT_MEMORY_MB)
    return cpus, memory_mb


def fits(
    capacity: Capacity,
    used_cpus: float,
    used_memory_mb: float,
    want_cpus: float,
    want_memory_mb: float,
) -> bool:
    """Would this task fit next to what is already running?

    A task that declares more than the machine has never fits. Running it
    anyway would measure it under resources it did not ask for — a benchmark
    that silently under-provisions a task is a benchmark that lies.
    """
    if want_cpus > capacity.cpus or want_memory_mb > capacity.memory_mb:
        return False
    return (
        used_cpus + want_cpus <= capacity.cpus
        and used_memory_mb + want_memory_mb <= capacity.memory_mb
    )
