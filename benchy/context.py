"""Application context: one composition root for API, worker, CLI, and demo."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Optional

from benchy import storage
from benchy.artifacts import ArtifactStore
from benchy.benchmark_jobs import BenchmarkJobService
from benchy.benchmarks import ensure_builtins
from benchy.checkpointing import CheckpointManager
from benchy.config import Settings
from benchy.domain import Project
from benchy.execution.factory import GroupManager
from benchy.fake_model import FakeModel
from benchy.onboarding.service import OnboardingService
from benchy.model_preflight import ModelPreflight
from benchy.report import EvidenceService
from benchy.run_service import RunService
from benchy.store import Store
from benchy.verification import VerificationService
from benchy.worker import Worker
from benchy.executor import TrialExecutor


@dataclass
class AppContext:
    settings: Settings
    store: Store
    artifacts: ArtifactStore
    fake_model: FakeModel
    groups: GroupManager
    verifier: VerificationService
    evidence: EvidenceService
    runs: RunService
    executor: TrialExecutor
    worker: Worker
    onboarding: OnboardingService
    project: Project
    checkpoints: CheckpointManager
    preflight: ModelPreflight
    benchmark_jobs: BenchmarkJobService
    # Selected storage/artifact backends (safe to surface in /health once the
    # API route reads it; api.py is not owned by this branch).
    storage_backend: dict[str, str] = field(default_factory=dict)
    _closed: bool = False
    _lock: threading.RLock = field(default_factory=threading.RLock)

    @classmethod
    def create(
        cls,
        settings: Optional[Settings] = None,
        *,
        runtime: Optional[str] = None,
        start_worker: bool = False,
    ) -> "AppContext":
        settings = settings or Settings.load()
        # Env-selected adapters: SQLite/FS by default. BENCHY_DATABASE_URL /
        # BENCHY_ARTIFACT_S3 (or the explicit *_BACKEND overrides) select a
        # cloud adapter seam, which fails closed with a named error: the
        # driver's absence names the driver, and its presence names the
        # not-implemented backend. SQLite + filesystem is the shipped backend.
        store = storage.get_store(settings)
        backend = storage.backend_description()
        project = store.default_project()
        fake_model = FakeModel().start()
        artifacts = storage.get_artifact_store(settings)
        groups = GroupManager(settings, store, runtime=runtime or settings.runtime)
        verifier = VerificationService(settings, store, groups)
        evidence = EvidenceService(settings, store, artifacts)
        preflight = ModelPreflight(settings, store)
        runs = RunService(settings, store, artifacts, groups, evidence, preflight)
        executor = TrialExecutor(
            settings=settings,
            store=store,
            artifacts=artifacts,
            groups=groups,
            verifier=verifier,
            fake_model=fake_model,
        )
        worker = Worker(
            settings=settings,
            store=store,
            groups=groups,
            executor=executor,
            runs=runs,
        )
        onboarding = OnboardingService(
            settings=settings,
            store=store,
            artifacts=artifacts,
            groups=groups,
            fake_model=fake_model,
            runtime=runtime or settings.runtime,
        )
        ensure_builtins(store, settings, project.project_id)
        checkpoints = CheckpointManager(store, artifacts)
        benchmark_jobs = BenchmarkJobService(
            settings=settings,
            store=store,
            groups=groups,
            verifier=verifier,
        )
        context = cls(
            settings=settings,
            store=store,
            artifacts=artifacts,
            fake_model=fake_model,
            groups=groups,
            verifier=verifier,
            evidence=evidence,
            runs=runs,
            executor=executor,
            worker=worker,
            onboarding=onboarding,
            project=project,
            checkpoints=checkpoints,
            preflight=preflight,
            benchmark_jobs=benchmark_jobs,
            storage_backend=backend,
        )
        # The worker executes setup jobs through the lazy setup service; the
        # indirection avoids a context ↔ setup import cycle.
        context.worker.setup_runner = lambda job_id: context.setup().run_job(job_id)
        if start_worker:
            try:
                context.worker.start()
            except BaseException:
                # A refused home must not leak the half-built context (an
                # in-process fake-model server) on its way out. `benchy demo`
                # and `benchy up` both reach this when another worker owns the
                # home (t_84f3c7ef).
                context.close()
                raise
        return context

    def handoff(self):
        """Lazily-built handoff evaluator (avoids a context ↔ handoff cycle)."""
        from benchy.handoff import HandoffService

        return HandoffService(self)

    def setup(self):
        """Lazily-built guided setup service (avoids a context ↔ setup cycle)."""
        from benchy.setup import SetupService

        return SetupService(self)

    def provider_check(self):
        """Lazily-built connection/key validation service (OSS-016)."""
        from benchy.provider_check import ProviderCheckService

        return ProviderCheckService(self)

    def assistant_ops(self):
        """Lazily-built incident copilot (proposal-only; no execution path)."""
        from benchy.assistant_ops import AssistantIncidentService

        return AssistantIncidentService(self)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self.worker.stop()
        except Exception:
            pass
        try:
            self.benchmark_jobs.shutdown()
        except Exception:
            pass
        try:
            self.fake_model.stop()
        except Exception:
            pass
        try:
            self.store.close()
        except Exception:
            pass

    def __enter__(self) -> "AppContext":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
