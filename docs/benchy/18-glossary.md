# 18 — Glossary

**Status:** reference

| Term | Meaning |
|---|---|
| **Benchy** | The end-to-end product: onboarding, runs, live UI, evidence. |
| **evalops** | The measurement kernel: task, recipe, trial, verifier, gateway, evidence. |
| **Harness** | The coding-agent CLI/SDK being evaluated (Aider, OpenCode, Cline, mini-swe-agent). |
| **Benchmark** | A versioned set of tasks plus verifier material and provenance. |
| **Task** | One benchmark problem with environment, instruction, and verification. |
| **Recipe / EnvironmentRecipe** | Frozen composition of task environment + harness overlay + policy. |
| **HarnessManifest** | Declarative, frozen description of how to install and run a harness headlessly. |
| **Gate** | Deterministic check that must pass before a manifest/run is accepted. |
| **RunSpec** | Immutable request: harness, benchmark, models, tasks, trials, budget. |
| **RunPlan** | Pre-flight estimate and resolved task/recipe plan. |
| **Run** | One execution of a RunSpec. |
| **Trial** | One `(task, model, trial_index)` unit of measurement. |
| **Attempt** | One execution attempt of a trial. |
| **Sandbox / SandboxGroup** | Ephemeral isolated environment(s) for one trial or verifier. |
| **Node** | A machine or provider endpoint that can run sandboxes. |
| **NodeManager** | Placement, reservation, lifecycle, and GC for nodes. |
| **Lease** | Time-bounded ownership of a trial by a worker, with a fencing token. |
| **Fence** | Monotonic token that prevents stale workers from writing. |
| **Checkpoint** | Durable restart source, keyed to environment digest and manifest hash. |
| **Evidence bundle** | Portable, content-addressed proof of a run. |
| **Manifest digest** | Hash over the run manifest and artifacts. |
| **Artifact** | Content-addressed blob (transcript, log, patch, report, etc.). |
| **Gateway** | Per-trial OpenAI-compatible proxy recording calls, usage, cost, and caps. |
| **Verifier** | Isolated process/image that grades agent artifacts. |
| **Patch mode** | SWE-bench style: apply a diff in a fresh sandbox, run tests. |
| **Artifact mode** | Terminal-Bench/Harbor style: copy declared paths into a verifier image. |
| **Gold** | The reference patch/solution used for task health, never given to the agent. |
| **Health gate** | Pre-flight check that a task is reproducible and grades correctly. |
| **Denominator integrity** | Excluded trials are disclosed and not counted as failures. |
| **Failure class** | Taxonomy value: `MODEL_FAIL`, `INFRA_ENV`, `VERIFIER_UNSTABLE`, etc. |
| **Guardian** | Reliability subsystem: monitor + diagnosis + recovery. |
| **Action** | Typed, audited intervention (retry, requeue, quarantine, etc.). |
| **Proposal** | Agent output that requires a deterministic gate/executor. |
| **AgentSpec** | Versioned definition of an agent's model, tools, budgets, permissions. |
| **AgentRun** | One execution of an AgentSpec. |
| **Probe sandbox** | Disposable sandbox for onboarding exploration, with no secrets/gold. |
| **Planted-failure suite** | Test suite that injects known failures to evaluate agents/recovery. |
| **CTRF** | Common Test Report Format; per-test results from pytest. |
| **SSE** | Server-Sent Events; one-way live stream from API to web. |
| **BYOK** | Bring your own key (model provider credentials). |
| **BYOC** | Bring your own cloud (customer-run deployment). |
| **RTO / RPO** | Recovery time/point objectives for state. |
| **SLO** | Service-level objective. |
| **SBOM** | Software bill of materials. |
| **Sigstore / cosign** | Signing/verification for artifacts and bundles. |
| **Fencing / stale writer** | A worker whose lease expired cannot overwrite a requeued trial. |
| **Idempotency key** | Client/worker key that makes a create/action replay-safe. |
| **Projection** | A queryable view built from events (run summary, queue, audit). |
| **Content address** | Identity = hash of content, not path or name. |
| **Frozen** | Immutable and content-addressed; a change is a new object. |
| **Verifier repeat** | Re-running the verifier on the same artifacts to detect instability. |
| **Verdict confidence** | e.g. `2/2 PASS`, `1/2 FAIL`, used to classify disagreement. |
| **Mid-trial resume** | Resuming inside a trial from harness-native state; not default. |
| **Trial-boundary resume** | Resuming between trials; the default restart unit. |
