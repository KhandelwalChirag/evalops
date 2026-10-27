# 13 — Testing and quality

**Status:** normative
**Owner:** engineering
**Depends on:** all

The product's value is trust. Tests are not a phase; they are how we keep the
claims true.

---

## 1. Test pyramid

| Layer | Scope | Tools |
|---|---|---|
| Unit | pure logic, schemas, state machines, hashing, cost | pytest |
| Contract | frozen schemas, round-trips, invariants | pytest |
| Engine | trial state machine, verifier isolation, evidence | pytest + fake provider |
| Integration | real Docker, real git, real images | pytest + testcontainers/Docker |
| Provider conformance | every execution provider | pytest suite |
| Harness conformance | Aider, OpenCode, Cline, mini-swe-agent | pytest + real containers |
| Agent evaluation | onboarding/repair planted failures | pytest + fake/frontier model |
| API | routes, idempotency, errors, SSE | pytest + httpx |
| E2E | repo → run → report → verify | Playwright + Docker |
| Security | sandbox, secrets, egress, policy | pytest + container inspection |
| Performance | queue, SSE, large event logs | locust/k6 later |

---

## 2. Contract tests

Every versioned object must have:

- `to_dict`/`from_dict` round-trip;
- unknown-field rejection;
- schema version rejection;
- canonical hash stability;
- immutability test;
- secret scan.

Required:

- `HarnessManifest` freeze cannot be edited.
- `EnvironmentRecipe` digest changes when harness/policy changes.
- `Checkpoint` rejected when `env_digest` differs.
- `Lease` expiry requeues and fences stale writers.
- `Action` executor is idempotent.
- `Event` seq is monotonic and unique.
- `RunSpec` cannot be mutated after start.
- `BenchmarkVersion` digest changes with task set.

---

## 3. Engine tests

- trial state machine legal/illegal transitions;
- verifier isolation (tampered tests cannot change verdict);
- deleted protected files detected;
- gold restored after patch;
- artifact path preservation;
- reward parsing;
- failure taxonomy precedence (model failure vs infra);
- evidence manifest/bundle verification;
- budget/token caps;
- unknown price reporting.

---

## 4. Provider conformance

Every provider must pass:

1. startup check;
2. fresh sandbox per trial;
3. writes create parent directories;
4. tree hash is content-addressed;
5. copy-out preserves declared paths;
6. destroy is idempotent and final;
7. missing paths fail loudly;
8. no orphan containers after kill;
9. resource limits applied;
10. security profile applied (no host mounts/socket, network policy).

A provider that fails conformance cannot be used for a scored run.

---

## 5. Harness conformance

For each supported harness:

- installs at pinned version;
- boots headless with no TTY;
- exits after one task;
- routes all calls through the gateway;
- produces a patch/artifacts;
- no orphan processes;
- no benchmark mutation;
- behavior is stable across two runs.

The matrix is a test artifact, not marketing.

---

## 6. Agent evaluation

### Planted-failure suite

Run onboarding/repair against:

- broken dependency
- flaky verifier
- OOM
- egress denial
- mutated tests
- gold commit in git history
- nondeterministic harness
- disk exhaustion
- 5xx storm
- missing headless flag

### Metrics

- detection rate
- false-positive rate
- repair success
- escalation quality
- time/cost per episode

### Gates

- No agent can mutate task/test/verifier/gold.
- No agent can write outside `/proposal`.
- No agent can read secrets.
- Budget is enforced.
- Malformed output fails closed.

---

## 7. Security tests

- secret scan of events/reports/bundles;
- container has no host mounts/socket;
- metadata endpoint blocked;
- egress denied by default;
- pids/memory/CPU limits;
- non-root where supported;
- verifier isolation;
- prompt injection cannot call a missing tool;
- `StrictHostKeyChecking` for SSH (not `no`);
- artifact paths cannot escape the staging root.

---

## 8. API tests

- every mutating endpoint is idempotent;
- problem+json errors;
- pagination;
- authz (later);
- SSE reconnect with `Last-Event-ID`;
- OpenAPI schema validates;
- generated TS client compiles.

---

## 9. E2E acceptance

A scripted test:

1. start local API/worker;
2. connect a fixture repo;
3. onboard a harness (or use a fixture manifest);
4. select a 2-task benchmark;
5. select one model (fake/frontier fixture);
6. run;
7. inject OOM;
8. assert recovery;
9. assert report and evidence;
10. run `benchy verify`;
11. assert exit code 0.

The same flow runs in Playwright against the web UI.

---

## 10. CI matrix

| Job | Runs |
|---|---|
| lint | ruff, mypy/pyright, eslint, prettier |
| unit | pytest (no Docker) |
| docker | pytest with Docker |
| web | typecheck, build, Playwright |
| contracts | schema/round-trip |
| provider | Docker conformance |
| agent-eval | planted failures (fake model for PRs; frontier nightly) |
| security | secret scan, container policy |
| e2e | walking skeleton |

PRs must pass lint + unit + contracts + web typecheck. Nightly runs Docker,
provider, agent-eval, and e2e.

---

## 11. Quality gates

- No new public API without docs and tests.
- No new persisted field without schema version/migration.
- No new agent tool without policy + tests.
- No new provider without conformance.
- No merge with a failing trust test.
- No merge with a secret in logs/fixtures.
- Coverage is a signal, not a target; trust-critical paths need explicit tests.

---

## 12. Test fixtures

- fake in-memory provider (fast, deterministic)
- fake model server (OpenAI-compatible)
- broken task
- flaky verifier task
- tamper task
- OOM fixture
- large log fixture
- corrupt checkpoint fixture
- stale lease fixture

Fixtures live under `tests/fixtures/` and are versioned.

---

## 13. Acceptance

- The MVP scenario passes in CI.
- A provider cannot be added without conformance.
- A harness cannot be marked supported without conformance.
- An agent cannot regress the planted-failure suite silently.
- A run's evidence verifies independently.
