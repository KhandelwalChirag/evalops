"""Task loaders and fixtures."""

from evalops.tasks.local import (
    install_gold,
    load_gold_file,
    load_task_file,
    save_gold_file,
    save_task_file,
)

__all__ = ["install_gold", "load_gold_file", "load_task_file", "save_gold_file", "save_task_file"]
