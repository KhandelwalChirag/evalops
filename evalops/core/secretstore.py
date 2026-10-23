"""Secret store for gold patches and gold tests.

These artifacts are the answer key: they must never ship into an agent
sandbox, and they are the reason verifier isolation is possible (design doc
§3 D2, §4 §4 "gold never in-sandbox").

v0 is a local filesystem store with restrictive permissions. The interface is
deliberately narrow so a KMS/Vault-backed implementation can replace it
without touching call sites.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from evalops.core.hashing import sha256_bytes, sha256_text


class SecretStore:
    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        tenant_id: str | None = None,
    ):
        if tenant_id:
            if "/" in tenant_id or "\\" in tenant_id or tenant_id in {".", ".."}:
                raise ValueError(f"invalid tenant_id: {tenant_id!r}")
            self.root = Path(root) / f"tenant.{tenant_id}"
        else:
            self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass  # best-effort on exotic filesystems

    def _path(self, name: str) -> Path:
        if not name or "/" in name or "\\" in name or name in {".", ".."} or name.startswith("."):
            raise ValueError(f"invalid secret name: {name!r}")
        return self.root / f"{name}.secret"

    def exists(self, name: str) -> bool:
        return self._path(name).exists()

    def put_bytes(self, name: str, data: bytes) -> str:
        path = self._path(name)
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return sha256_bytes(data)

    def get_bytes(self, name: str) -> bytes:
        path = self._path(name)
        if not path.exists():
            raise KeyError(f"secret not found: {name}")
        return path.read_bytes()

    def put_text(self, name: str, text: str) -> str:
        return self.put_bytes(name, text.encode("utf-8"))

    def get_text(self, name: str) -> str:
        return self.get_bytes(name).decode("utf-8")

    def put_json(self, name: str, obj: Any) -> str:
        return self.put_text(name, json.dumps(obj, sort_keys=True, separators=(",", ":")))

    def get_json(self, name: str) -> Any:
        return json.loads(self.get_text(name))

    # --- convenience for the gold artifacts ---------------------------------

    def put_gold(self, task_id: str, *, gold_patch: str, gold_tests: dict[str, str]) -> None:
        self.put_text(f"{task_id}.gold_patch", gold_patch)
        self.put_json(f"{task_id}.gold_tests", gold_tests)
        self.put_text(
            f"{task_id}.gold_verify",
            sha256_text(gold_patch) + ":" + sha256_text(json.dumps(gold_tests, sort_keys=True)),
        )

    def put_gold_script(self, task_id: str, *, files: dict[str, str], command: str) -> None:
        """Gold as a script run inside the agent env (artifact-mode tasks).

        `files` are written relative to the task workdir; `command` is executed
        there. Used only by health/validation paths, never by grading.
        """
        self.put_json(f"{task_id}.gold_files", files)
        self.put_text(f"{task_id}.gold_command", command)

    def has_gold(self, task_id: str) -> bool:
        patch_gold = self.exists(f"{task_id}.gold_patch") and self.exists(f"{task_id}.gold_tests")
        script_gold = self.exists(f"{task_id}.gold_files") and self.exists(f"{task_id}.gold_command")
        return patch_gold or script_gold

    def get_gold_patch(self, task_id: str) -> str:
        return self.get_text(f"{task_id}.gold_patch")

    def get_gold_tests(self, task_id: str) -> dict[str, str]:
        return self.get_json(f"{task_id}.gold_tests")

    def get_gold_script(self, task_id: str) -> tuple[dict[str, str], str]:
        return self.get_json(f"{task_id}.gold_files"), self.get_text(f"{task_id}.gold_command")
