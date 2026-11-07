"""Small Python SDK over the same REST API used by the web app and CLI.

It is intentionally dependency-free (urllib) so a CI container or test runner can
use it without installing a browser/HTTP stack.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional


class BenchyApiError(RuntimeError):
    def __init__(self, status: int, payload: Any):
        self.status = status
        self.payload = payload
        super().__init__(str(payload))


class BenchyClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8787", *, timeout: float = 120.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(
        self, method: str, path: str, body: Any = None, *, idempotency_key: str = ""
    ) -> Any:
        url = self.base_url + "/api/v1" + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"detail": raw}
            raise BenchyApiError(exc.code, payload) from exc

    # -- lifecycle --------------------------------------------------------

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def stats(self) -> dict[str, Any]:
        return self._request("GET", "/stats")

    def create_run(
        self,
        *,
        harness_manifest_id: str,
        benchmark_version_id: str,
        arms: list[dict[str, Any]],
        task_ids: list[str],
        trials_per_task: int = 1,
        budget: Optional[dict[str, Any]] = None,
        concurrency: Optional[dict[str, Any]] = None,
        retries: Optional[dict[str, Any]] = None,
        verification: Optional[dict[str, Any]] = None,
        metadata: Optional[dict[str, Any]] = None,
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/runs",
            {
                "harness_manifest_id": harness_manifest_id,
                "benchmark_version_id": benchmark_version_id,
                "arms": arms,
                "task_ids": task_ids,
                "trials_per_task": trials_per_task,
                "budget": budget or {"max_usd": 5.0},
                "concurrency": concurrency or {"max_trials": 2, "max_per_node": 2},
                "retries": retries or {"max_infra": 2, "max_verifier": 1},
                "verification": verification or {"repeats": 2},
                "metadata": metadata or {},
            },
            idempotency_key=idempotency_key,
        )

    def plan_run(self, run_id: str) -> dict[str, Any]:
        return self._request("POST", f"/runs/{urllib.parse.quote(run_id)}:plan", {})

    def start_run(self, run_id: str, *, reason: str = "sdk start") -> dict[str, Any]:
        return self._request(
            "POST", f"/runs/{urllib.parse.quote(run_id)}:start", {"reason": reason}
        )

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/runs/{urllib.parse.quote(run_id)}")

    def get_trials(self, run_id: str) -> list[dict[str, Any]]:
        return self._request("GET", f"/runs/{urllib.parse.quote(run_id)}/trials")["items"]

    def get_events(self, run_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        return self._request(
            "GET", f"/runs/{urllib.parse.quote(run_id)}/events?after_seq={after_seq}"
        )["items"]

    def get_report(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/runs/{urllib.parse.quote(run_id)}/report?format=json")

    def verify_run(self, run_id: str) -> dict[str, Any]:
        return self._request("POST", f"/runs/{urllib.parse.quote(run_id)}:verify", {})

    def cancel_run(self, run_id: str, *, reason: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/runs/{urllib.parse.quote(run_id)}:cancel", {"reason": reason}
        )

    def retry_trial(self, run_id: str, trial_id: str, *, reason: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/runs/{urllib.parse.quote(run_id)}/actions",
            {"type": "RETRY_TRIAL", "trial_id": trial_id, "reason": reason},
        )


__all__ = ["BenchyApiError", "BenchyClient"]
