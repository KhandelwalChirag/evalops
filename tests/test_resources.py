"""Local node capacity: admission control for parallel task execution."""

from __future__ import annotations

from evalops.core.resources import Capacity, fits, host_capacity, task_requirements


def test_host_capacity_is_reported():
    capacity = host_capacity()
    assert capacity.cpus >= 1
    assert capacity.memory_mb > 0
    assert "cpu" in capacity.describe()


def test_task_requirements_default_when_undeclared():
    assert task_requirements(None) == (1.0, 1024.0)
    assert task_requirements({}) == (1.0, 1024.0)
    assert task_requirements({"cpus": 2, "memory_mb": 4096}) == (2.0, 4096.0)


def test_tasks_fit_while_capacity_remains():
    capacity = Capacity(cpus=8, memory_mb=8192)
    assert fits(capacity, used_cpus=0, used_memory_mb=0, want_cpus=2, want_memory_mb=4096)
    assert fits(capacity, used_cpus=4, used_memory_mb=4096, want_cpus=2, want_memory_mb=4096)


def test_a_task_is_held_back_when_the_node_is_full():
    capacity = Capacity(cpus=4, memory_mb=4096)
    assert not fits(capacity, used_cpus=4, used_memory_mb=4096, want_cpus=2, want_memory_mb=2048)
    assert not fits(capacity, used_cpus=0, used_memory_mb=0, want_cpus=2, want_memory_mb=8192)


def test_a_task_bigger_than_the_machine_never_fits():
    """Running it anyway would measure it under resources it did not ask for."""
    capacity = Capacity(cpus=2, memory_mb=2048)
    assert not fits(capacity, used_cpus=0, used_memory_mb=0, want_cpus=8, want_memory_mb=16384)
    assert not fits(capacity, used_cpus=1, used_memory_mb=1024, want_cpus=8, want_memory_mb=16384)
