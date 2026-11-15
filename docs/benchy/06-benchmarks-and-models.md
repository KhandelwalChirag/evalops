# 06 — Benchmarks, models, and cost

**Status:** normative design
**Owner:** engineering
**Depends on:** [03-domain-model.md](03-domain-model.md)

---

## 1. Benchmarks

### 1.1 Benchmark registry

A benchmark is not a name; it is an immutable version.

`BenchmarkVersion` must include:

- benchmark name and version
- source URL and commit
- license and provenance
- task ids and task fingerprints
- verifier mode(s)
- image/build requirements
- resource requirements
- loader version
- content digest

Two benchmark sets with the same display name but different tasks are different
digests. A run cites the digest.

### 1.2 Supported families

| Family | Mode | What crosses the boundary | Verdict |
|---|---|---|---|
| Terminal-Bench / Harbor | artifact | declared artifact paths | `reward.txt` (fallback exit code) |
| SWE-bench style | patch | patch string | test command exit code |
| Custom local suite | patch or artifact | patch/artifacts | declared verifier |

### 1.3 Task selection

- Task ids are sorted before subsetting.
- The same `(benchmark digest, task ids, limit)` selects the same subset every
  time.
- Explicit task lists are preferred over “all tasks” for iteration.
- A run records the exact resolved task set and fingerprints.

### 1.4 Health gates

Before any scored run:

- environment is reproducible (two builds, same digest)
- baseline is deterministic (same exit codes)
- gold passes N times (default 3)
- untouched environment fails
- shared-verifier tasks are rejected

If health fails, the task is excluded from the scored run with a reason.

### 1.5 Provenance and licensing

- Every benchmark records its license and source.
- Terminal-Bench registration propagates the license declared in each task's
  `task.toml` metadata (`[metadata] license`, `[task] license`, or a top-level
  `license`). An explicit registration override wins. Mixed or undeclared task
  licenses are disclosed as `multiple: ...` / `unknown`; there is no
  `check-benchmark-license` placeholder and no permissive assumption.
- Public hosting requires explicit legal review.
- Private use is the default.
- A benchmark catalog entry without provenance cannot be used in a hosted
  public run.
- Task content is never modified by Benchy.
- Task-source commit, per-task health, exclusions, and replacements for the
  `terminal-bench-12-smoke` subset are recorded in
  [`../BENCHMARK-TRIAGE.md`](../BENCHMARK-TRIAGE.md). A task is only called
  healthy after a real 3/3 gold run; unsupported features are excluded with a
  reason, never relabeled.

### 1.6 Async registration and task health

Registration and health can run as durable background jobs
(`benchy/benchmark_jobs.py`) with persisted phases, per-task/per-image
progress, and failure detail (`phase`, `task_id`, exception type/message).
The API exposes `async_job: true` / `?async=true`, job polling, an event list,
and an SSE stream. A job that completes with broken tasks is `succeeded` but
its health result stays `broken`; broken tasks are never relabelled healthy or
silently dropped. A process restart marks an interrupted job `failed`
(`JobInterrupted`) rather than leaving a spinner.

### 1.7 Task image cache and visibility

Task images are content-addressed by loader version, task content, and build
context. `image_cache=reuse` (default) reuses an existing local image;
`rebuild` runs `docker build --no-cache` and says so. `image_visibility=local`
keeps the plain tag; `private` prefixes a local namespace (default
`benchy-private/`) so private task images cannot be confused with public
registry tags. Benchy never pulls or pushes a task image as part of these
controls; both are recorded in task metadata and benchmark provenance.

---

## 2. Models

### 2.1 Model provider vs compute provider

Keep these separate:

- **Model provider:** serves inference (OpenRouter, NVIDIA NIM, OpenAI-compatible,
  local vLLM).
- **Compute provider:** runs containers/sandboxes (local Docker, SSH, Modal,
  Nebius, AWS, GCP, E2B).

A single vendor may offer both, but the contracts are distinct.

### 2.2 ModelEndpoint

```json
{
  "endpoint_id": "mep_...",
  "provider": "openrouter",
  "base_url": "https://openrouter.ai/api/v1",
  "api_key_ref": "secret://projects/proj_.../openrouter",
  "models": [
    {
      "model_id": "vendor/model",
      "label": "vendor-model",
      "context_length": 200000,
      "tools": true,
      "tags": ["chat", "coder"]
    }
  ],
  "pricing": {
    "source": "manual",
    "input_per_1m": 0.27,
    "output_per_1m": 1.10,
    "cached_input_per_1m": 0.07
  },
  "rate_limits": { "rpm": 60, "tpm": 1000000 }
}
```

### 2.3 Model selection per benchmark

A run may map models to benchmarks:

```json
{
  "arms": [
    { "benchmark_version_id": "bmkv_...", "model_ids": ["model-a"] },
    { "benchmark_version_id": "bmkv_...", "model_ids": ["model-b"] }
  ]
}
```

The UI presents this as a matrix. The planner expands it into trials.

### 2.4 Model capabilities

Do not guess. Ask the provider catalog when possible. Record:

- tool/function calling
- streaming
- context length
- reasoning/thinking tokens
- input modalities
- known limitations

Non-chat models (embeddings, guards, parsers) are filtered from agent selection.

### 2.5 Model preflight (entitlement + latency)

A model that cannot answer must never consume a full measurement. Before a run
is queued, `benchy/preflight.py` probes the configured endpoint:

1. `GET /models` must list the model (401/403 are entitlement refusals; a
   provider without a catalog returns 404 and the chat probe continues);
2. a minimal `POST /chat/completions` must return a usable choice;
3. a bounded long request (`max_tokens=128`, ~4k-char prompt, streamed when
   available) measures TTFT and tokens/second, with a non-stream retry and a
   disclosed upper-bound TTFT when the provider cannot stream.

The verdict is `pass`, `warn`, or `fail`, with a stable `failure_class`
(`unauthorized`, `forbidden`, `not_found`, `timeout`, `model_not_listed`, ...).
A run with at least 12 selected tasks is full and is refused on `fail`; a
subset proceeds with a recorded warning. Below-band latency warns but does not
refuse. The latest probe and pricing/free-tier metadata (only when configured
or explicitly known-zero) are stored on the endpoint's `rate_limits`.

Surface: `POST /api/v1/models:preflight`, `benchy models preflight`, and the
run-start gate shared by the API, CLI, guided setup, and handoff.

Before start, the guided setup uses `POST /api/v1/setup/provider:test-connection`
(alias `/models:test-connection`): it validates the provider/model/base URL
shape and probes the catalog plus one minimal chat completion (no latency
measurement, no persistence). It returns a classified result with actionable
copy and never renders the key back. See `docs/benchy/setup-api.md`.

---

## 3. Gateway

Every model call made by an evaluated harness goes through a per-trial gateway.

### Responsibilities

- OpenAI-compatible proxy
- inject the real upstream credential (the sandbox never sees it)
- record request/response metadata
- capture usage and streaming usage
- estimate or compute cost
- enforce token caps and budget
- classify 429/5xx/timeouts
- optionally rotate keys
- emit gateway events

### Rules

- The sandbox receives a placeholder key.
- The gateway drops inbound `Authorization` when it owns the upstream key.
- The gateway never mutates the response body.
- Logging must never break the call.
- The transcript is an evidence artifact.
- Unknown model price is explicit.

### Cost truth

This is a non-negotiable requirement:

1. Every cost surface carries an explicit status: `KNOWN`, `KNOWN_FREE`, or
   `UNKNOWN`.
2. If the price is unknown, the report says **cost unknown**, not `$0.00`.
   Unknown-price calls still count prompt/completion tokens.
3. `KNOWN_FREE` is used only when the provider explicitly declares a zero price
   (for example a free tier with `{"free": true}` or known zero rates). `$0.00`
   is then the true cost, and the report says **known free**.
4. `unknown_price_calls` and token counts are always shown.
5. Budget enforcement also works on **token caps**, independent of price. When
   any call is unpriced, the USD cap is reported as not enforceable; token caps
   remain the hard limit.
6. A price source is recorded: provider, manual, or user override.
7. Changing a price table does not retroactively change a stored run.

### Cost preflight

Before a run starts, estimate full-benchmark vs task-subset cost without
creating a container:

```bash
benchy run preflight --benchmark bmkv_... --model vendor/model \
  --tasks write-greeting --trials 1 --json
# or: POST /api/v1/runs:preflight
```

The result is labelled `is_estimate: true`, includes token and cost ranges,
a confidence level (`high` / `medium` / `low`), and the token basis
(`observed` trials where available, otherwise configured task hints). Unknown
prices produce `cost_usd: null` and `cost_status: "UNKNOWN"`, never `$0.00`.

### Budget model

```json
{
  "max_usd": 5.0,
  "max_prompt_tokens": 2000000,
  "max_completion_tokens": 200000,
  "max_wall_clock_s": 3600
}
```

Kill order: token cap → USD cap → wall clock.

---

## 4. Verification modes

### 4.1 Patch mode

1. Agent works in a sandbox.
2. Collect a diff against the baseline commit.
3. Create a fresh verifier sandbox from the same recipe.
4. Apply the patch.
5. Restore gold test files **after** the patch.
6. Run the test command.
7. Verdict = exit code / test report.

### 4.2 Artifact mode

1. Agent works in a sandbox built from the task environment.
2. Copy only declared artifact paths out.
3. Create a fresh verifier sandbox from the tests image.
4. Copy artifacts in at the declared paths.
5. Run `test.sh`.
6. Read `reward.txt`; fallback to exit code.

### 4.3 Verifier repeatability

A single verifier run is not enough for a trustworthy number.

- `verification.repeats` (default 2 for scored runs, 3 for health).
- Re-run the verifier on the **same artifacts**.
- If verdicts disagree:
  - mark `VERIFIER_UNSTABLE` / `TASK_FLAKY`;
  - exclude from the score;
  - include all verifier runs in evidence;
  - never classify as `MODEL_FAIL`.
- Record `verdict_confidence` (e.g., `2/2 PASS`, `1/2 FAIL`).

This is the core of denominator integrity.

---

## 5. Run matrix

A run is a set of arms:

```
benchmark A × model 1
benchmark A × model 2
benchmark B × model 2
```

Trials are the Cartesian product of `(task, arm, trial_index)`.

The plan records:

- task count
- arm count
- trials per task
- estimated cost/time
- capacity requirements
- warnings (unpaired baseline, unknown price, insufficient capacity)

---

## 6. Implementation contract

- `BenchmarkLoader` interface with Terminal-Bench, SWE-bench, and local suite
  implementations.
- `BenchmarkVersion` is content-addressed and immutable.
- `ModelProvider` interface with catalog, chat, and pricing.
- `Gateway` is per-trial and content-addressed transcripts.
- `CostAccountant` returns `(usd, known, tokens)`; never a bare float.
- `Verifier` returns repeat results and a confidence value.
- Every model and benchmark object has a schema version.

---

## 7. Acceptance

- A Terminal-Bench subset and a patch-mode suite both run end to end.
- A run can compare two models on the same benchmark version.
- Unknown price cannot be displayed as known zero.
- A token cap stops a runaway trial even without a price.
- A verifier that alternates PASS/FAIL produces an exclusion, not a model loss.
- Every verdict has at least two verifier runs (or an explicit reason why not).
