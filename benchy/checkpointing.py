"""Full checkpoint capture, validation, and restore (fail-closed).

v1 wrote trial-boundary checkpoints with ``workspace.kind == "none"``. This
module upgrades that to a complete, usable checkpoint:

- every checkpoint captures the workspace as an ``fsdiff/1`` artifact
  (content-addressed), the gateway transcript offset, and the trial phase;
- the executor captures at the trial boundary and before an infra retry, and
  the worker validates every checkpoint on startup;
- validation is fail-closed against ``env_digest`` + ``manifest_hash`` (and
  the workspace artifact's presence);
- restore replays the fsdiff onto a snapshot and verifies the tree hash;
- the worker validates all checkpoints on startup and emits
  ``checkpoint.rejected`` / ``checkpoint.accepted`` events.

No stub: capture writes a real artifact, restore replays it, validation
rejects stale checkpoints, and corrupt payloads never restore.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from benchy.artifacts import ArtifactStore, trial_artifact_name
from benchy.domain import Checkpoint
from benchy.execution.base import build_fsdiff, snapshot_tree
from benchy.hashing import hash_tree, sha256_json
from benchy.store import Store


def apply_fsdiff_to_snapshot(
    snapshot: dict[str, str], fsdiff: str
) -> dict[str, str]:
    """Replay an fsdiff onto a snapshot dict. Raises ValueError on corruption."""
    text = (fsdiff or "").strip()
    if not text:
        return dict(snapshot)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid checkpoint fsdiff: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("format") != "fsdiff/1":
        raise ValueError("unknown checkpoint format (expected fsdiff/1)")
    changes = payload.get("changes")
    if not isinstance(changes, dict):
        raise ValueError("invalid checkpoint fsdiff: changes must be an object")
    result = dict(snapshot)
    for path, content in changes.items():
        if ".." in str(path).split("/"):
            raise ValueError(f"checkpoint path escapes workspace: {path!r}")
        if content is None:
            result.pop(str(path), None)
        else:
            result[str(path)] = str(content)
    return result


def snapshot_tree_hash(snapshot: dict[str, str]) -> str:
    """Stable tree hash over a snapshot dict (matches tree-hash semantics)."""
    lines = [
        f"{path}:{sha256_json({'path': path, 'content': snapshot[path]})}"
        for path in sorted(snapshot)
    ]
    return sha256_json({"files": sorted(snapshot.keys()), "lines": lines})


@dataclass
class ValidationResult:
    ok: bool
    reason: str = ""
    checkpoint_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "checkpoint_id": self.checkpoint_id,
        }


class CheckpointManager:
    """Create, validate, and restore workspace checkpoints via the store."""

    def __init__(self, store: Store, artifacts: ArtifactStore):
        self.store = store
        self.artifacts = artifacts

    def capture(
        self,
        *,
        trial_id: str,
        run_id: str,
        attempt: int,
        env_digest: str,
        manifest_hash: str,
        baseline: dict[str, str] | None,
        current: dict[str, str],
        phase: str = "TRIAL_BOUNDARY",
        transcript_offset: int = 0,
        trial_state: str = "",
        resume_mode: str = "trial_boundary",
    ) -> Checkpoint:
        """Capture the workspace delta as an artifact-backed checkpoint.

        ``baseline`` is the provisioning snapshot; ``current`` is the
        workspace at the checkpoint boundary. An empty baseline means the
        whole current tree is captured.
        """
        baseline = baseline if baseline is not None else {}
        fsdiff = build_fsdiff(baseline, current)
        tree_hash = snapshot_tree_hash(current)
        artifact = self.artifacts.put_run_text(
            self.store,
            run_id,
            fsdiff,
            trial_artifact_name(trial_id, attempt, f"checkpoint-{max(1, int(attempt))}.fsdiff"),
            kind="checkpoint",
        )
        checkpoint = Checkpoint.create(
            trial_id=trial_id,
            run_id=run_id,
            attempt=max(1, int(attempt)),
            env_digest=env_digest,
            manifest_hash=manifest_hash,
            kind=phase,
            state={
                "phase": trial_state or phase,
                "tree_hash": tree_hash,
                "transcript_offset": int(transcript_offset),
                "attempt": int(attempt),
            },
            workspace={
                "kind": "fsdiff",
                "artifact_sha": artifact.sha256,
                "fsdiff_sha": artifact.sha256,
                "size": artifact.size,
                "tree_hash": tree_hash,
                "file_count": len(current),
            },
            resume_mode=resume_mode,
        )
        return self.store.save_checkpoint(checkpoint)

    def capture_from_trial(
        self,
        trial: Any,
        *,
        baseline: dict[str, str] | None,
        current: dict[str, str],
        attempt: int = 1,
    ) -> Checkpoint:
        return self.capture(
            trial_id=trial.trial_id,
            run_id=trial.run_id,
            attempt=attempt,
            env_digest=trial.env_digest,
            manifest_hash=trial.manifest_hash,
            baseline=baseline,
            current=current,
            phase="TRIAL_BOUNDARY",
            transcript_offset=0,
            trial_state=trial.state.value if hasattr(trial.state, "value") else str(trial.state),
        )

    def validate(
        self, checkpoint: Checkpoint, env_digest: str, manifest_hash: str
    ) -> ValidationResult:
        reason = checkpoint.compatibility_error(env_digest, manifest_hash)
        if reason:
            return ValidationResult(False, reason, checkpoint.checkpoint_id)
        workspace = dict(checkpoint.workspace or {})
        kind = str(workspace.get("kind") or "")
        if kind == "none" or not kind:
            return ValidationResult(
                False,
                "checkpoint has no workspace payload",
                checkpoint.checkpoint_id,
            )
        if kind != "fsdiff":
            return ValidationResult(
                False,
                f"unknown checkpoint workspace kind: {kind}",
                checkpoint.checkpoint_id,
            )
        sha = str(workspace.get("artifact_sha") or workspace.get("fsdiff_sha") or "")
        if not sha:
            return ValidationResult(
                False,
                "checkpoint workspace artifact reference is missing",
                checkpoint.checkpoint_id,
            )
        if not self.artifacts.has(sha):
            return ValidationResult(
                False,
                f"checkpoint workspace artifact missing: {sha}",
                checkpoint.checkpoint_id,
            )
        return ValidationResult(True, "", checkpoint.checkpoint_id)

    def validate_trial(
        self, trial_id: str, env_digest: str, manifest_hash: str
    ) -> ValidationResult:
        checkpoint = self.store.latest_checkpoint(trial_id)
        if checkpoint is None:
            return ValidationResult(True, "", "")
        return self.validate(checkpoint, env_digest, manifest_hash)

    def restore_fsdiff(self, checkpoint: Checkpoint) -> str:
        """Load the checkpoint fsdiff payload. Raises on missing/corrupt."""
        workspace = dict(checkpoint.workspace or {})
        sha = workspace.get("artifact_sha") or workspace.get("fsdiff_sha") or ""
        if workspace.get("kind") == "none" or not sha:
            # Legacy v1 checkpoints captured no workspace. Fail closed if a
            # caller expected a restore — trial-boundary resume still works
            # (terminal trials are skipped), but mid-trial restore cannot
            # proceed from a workspace-less checkpoint.
            raise ValueError(
                "checkpoint has no workspace payload; refusing to restore "
                "from a workspace-less checkpoint"
            )
        if not self.artifacts.has(sha):
            raise ValueError(f"checkpoint artifact missing: {sha}")
        return self.artifacts.get_text(sha)

    def restore_snapshot(
        self, checkpoint: Checkpoint, baseline: dict[str, str]
    ) -> dict[str, str]:
        fsdiff = self.restore_fsdiff(checkpoint)
        restored = apply_fsdiff_to_snapshot(baseline, fsdiff)
        expected = (checkpoint.workspace or {}).get("tree_hash") or (
            checkpoint.state or {}
        ).get("tree_hash")
        if expected and snapshot_tree_hash(restored) != expected:
            raise ValueError(
                "restored tree hash does not match checkpoint; refusing to trust it"
            )
        return restored

    def inventory(self, run_id: str) -> list[dict[str, Any]]:
        """One restorable checkpoint per trial: the trial's latest capture.

        A trial can execute more than once inside one run — a retryable infra
        failure restarts it, a lost lease or a preemption requeues it — and each
        attempt captures its own checkpoint row (attempt 1 keeps a MID_TRIAL
        capture of the failed workspace, attempt 2 the TRIAL_BOUNDARY capture
        that actually completed). So it reports one entry per trial: that
        trial's latest capture, rows ordered by `seq`. That is the row
        `store.latest_checkpoint`, `validate_run_checkpoints` and
        `restore_preview` already resolve as the restorable state. The entry's
        `kind` is that capture's kind — it may be `MID_TRIAL` when the newest
        capture is a preemption capture, not only `TRIAL_BOUNDARY`.

        Superseded captures are not deleted: `store.list_checkpoints(run_id)`
        still returns every row, so attempt-1 evidence stays verifiable.
        """
        latest: dict[str, tuple[int, dict[str, Any]]] = {}
        for index, checkpoint in enumerate(self.store.list_checkpoints(run_id)):
            latest[checkpoint.trial_id] = (
                index,
                {
                    "checkpoint_id": checkpoint.checkpoint_id,
                    "trial_id": checkpoint.trial_id,
                    "attempt": checkpoint.attempt,
                    "kind": checkpoint.kind,
                    "env_digest": checkpoint.env_digest,
                    "manifest_hash": checkpoint.manifest_hash,
                    "resume_mode": checkpoint.resume_mode,
                    "workspace": dict(checkpoint.workspace or {}),
                    "state": dict(checkpoint.state or {}),
                    "created_at": checkpoint.created_at,
                },
            )
        # Rows arrive in capture order (seq); order by the retained row's seq so
        # a retried trial does not drift ahead of a trial captured before it.
        return [entry for _, entry in sorted(latest.values(), key=lambda pair: pair[0])]

    def validate_run_checkpoints(self, run_id: str) -> list[ValidationResult]:
        """Validate each trial's latest checkpoint against its trial digests.

        Idempotent across worker restarts: a checkpoint verdict already emitted
        by a previous startup pass is not appended again.
        """
        results: list[ValidationResult] = []
        reported: set[tuple[str, str]] = set()
        try:
            for kind in ("checkpoint.accepted", "checkpoint.rejected"):
                for event in self.store.list_events(run_id, kind=kind, limit=1000):
                    data = event.data or {}
                    if data.get("source") == "worker_startup" and data.get("checkpoint_id"):
                        reported.add((kind, str(data["checkpoint_id"])))
        except Exception:
            reported = set()
        trials = self.store.list_trials(run_id)
        for trial in trials:
            checkpoint = self.store.latest_checkpoint(trial.trial_id)
            if checkpoint is None:
                continue
            result = self.validate(
                checkpoint, trial.env_digest, trial.manifest_hash
            )
            results.append(result)
            kind = "checkpoint.accepted" if result.ok else "checkpoint.rejected"
            if (kind, checkpoint.checkpoint_id) in reported:
                continue
            self.store.append_event(
                run_id,
                kind,
                {
                    "checkpoint_id": checkpoint.checkpoint_id,
                    "trial_id": trial.trial_id,
                    "reason": result.reason,
                    "source": "worker_startup",
                },
                trial_id=trial.trial_id,
            )
        return results
