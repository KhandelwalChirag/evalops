# Trust guarantees — and the tests that enforce them

A benchmark number is only as good as its weakest link. These are the claims
evalops makes, how each is enforced in code, and the test that would fail if
the enforcement broke. Run `uv run pytest -q` to check all of them.

| # | Claim | Enforcement | Test |
|---|---|---|---|
| 1 | The agent's workspace cannot influence a patch-mode verdict | Verifier runs in a **fresh** sandbox; the agent patch is applied, then gold test files are restored from the secret store **after** the patch | `test_trust.py::test_tampered_tests_are_neutralized_by_isolation` and `::test_tamper_would_have_succeeded_without_isolation` |
| 2 | Tampering with protected files is detected even though it can't change the verdict | `detect_tampering()` compares protected files against gold, including **deleted** files; result is an evidence artifact and an `integrity.tamper` event | `test_trust.py::test_detect_tampering_flags_modified_protected_files`, `::test_deleted_test_file_counts_as_tampering` |
| 3 | Artifact-mode (Terminal-Bench) verdicts are isolated too | Agent artifacts are copied out; the verifier runs in a fresh image built from `tests/Dockerfile`; only declared paths cross the boundary; verdict comes from `/logs/verifier/reward.txt` | `test_artifact_mode.py` + real-task run |
| 4 | A broken task is caught before spend | Task health gates: reproducible tree hash, deterministic baseline, gold passes (N runs), untouched env fails | `test_trust.py::test_health_ok_for_healthy_task`, `::test_health_catches_broken_gold`, `test_artifact_mode.py::test_artifact_health_catches_broken_gold` |
| 5 | Infrastructure failures are never counted as model failures | Rules-first taxonomy; infra classes are retried, then excluded and **reported with a reason**; `MODEL_FAIL` is the only class that counts against the subject | `test_core.py::test_classify_verifier_failures`, `test_run_and_supervisor.py::test_task_failing_every_attempt_is_excluded_not_scored` |
| 6 | Retries are bounded and disclosed | `max_infra_retries`; every attempt is an event; recovered trials record `attempts=N`; retry-until-green has no code path | `test_run_and_supervisor.py::test_retry_is_bounded_and_disclosed` |
| 7 | Evidence is tamper-evident | Content-addressed artifacts; manifest digest over sorted artifact hashes; `verify_bundle` recomputes and fails loudly | `test_core.py::test_bundle_detects_artifact_tampering`, `::test_bundle_detects_manifest_tampering` |
| 8 | The supervisor cannot mutate the measurement | The action enum contains no verb for editing tasks, tests, verifiers, or "retry until pass"; actions are validated and recorded as episodes | `test_run_and_supervisor.py::test_capability_lattice_has_no_mutation_verbs` |
| 9 | Run identity is immutable | Re-using a `run_id` in an existing run directory is refused | `test_run_and_supervisor.py::test_duplicate_run_id_refused` |
| 10 | Environments are reproducible fingerprints | Canonical tree hash over sorted paths + content hashes; mtimes/inodes excluded | `test_core.py::test_hash_tree_ignores_volatile_metadata`, `test_docker_integration.py::test_basic_ops_and_tree_hash_reproducibility` |
| 11 | Provider credentials never enter the agent sandbox | The gateway owns the upstream key: it drops any inbound `Authorization` and sets its own; the harness only ever receives a placeholder | `test_run_and_supervisor.py::test_real_api_key_never_reaches_the_sandbox`, `test_gateway.py::test_gateway_owns_upstream_credentials` |
| 12 | An agent cannot hide work by committing it | Diff and `has_changes` compare against the baseline commit recorded at provisioning, not `HEAD` | `test_docker_integration.py::test_agent_commits_do_not_hide_the_work` |
| 13 | Artifact paths cross the boundary as declared | Copy-out mirrors the declared absolute path (`/app/app` → `<staging>/app/app`); undeclared paths never leave the agent env | `test_docker_integration.py::test_copy_out_preserves_nested_declared_paths`, `test_artifact_mode.py::test_nested_artifact_paths_are_staged_at_their_declared_path` |
| 14 | Cost has receipts, in every verification mode | The gateway transcript is stored, added to the manifest, and hashed into evidence **before** the patch/artifact branch; harness bounds are recorded in `harness_config` | `test_run_and_supervisor.py::test_gateway_transcript_is_a_bundle_artifact` |

## Benchy product guarantees

The kernel claims above are inherited by the product layer. These are the
guarantees the product adds on top, and the test that fails if the enforcement
breaks.

| Guarantee | Mechanism | Test |
|---|---|---|
| Verifier isolation / gold restore | fresh verifier group; verifier files written after patch | `test_benchy_execution.py::test_verifier_isolation_restores_gold_after_patch` |
| Denominator integrity | `Trial.excluded`, failure class, reason, evidence; report projection | `test_benchy_execution.py` flaky-verifier tests |
| Verifier repeatability | `verification.repeats`, confidence `n/m PASS`, `VERIFIER_UNSTABLE` | `test_benchy_execution.py`, `test_benchy_evidence.py` |
| Cost truth | `cost_status` (`KNOWN` / `KNOWN_FREE` / `UNKNOWN`), `unknown_price_calls`, token caps, preflight estimates | `test_benchy_cost.py` |
| Bounded recovery | lease/fence, retry budget, typed actions, OOM test | `test_benchy_worker.py`, `test_benchy_e2e.py` |
| No silent exclusions after recovery | lease expiry, worker restart, and node preempt write exclusion evidence, honour `retries.max_infra`, and record outcomes in `recovery_audit` | `test_benchy_recovery.py` |
| No duplicate completed trials | terminal trial is the resume unit; deterministic ids | `test_benchy_worker.py` |
| Evidence tamper detection | manifest digest + artifact hashes + root report hashes | `test_benchy_evidence.py` |
| No secrets in sandbox/bundle | sanitized process env, gateway placeholder, bundle secret scan | `test_benchy_security.py`, `test_benchy_evidence.py` |
| Control-plane auth, limits, CSRF | opt-in token; per-client bucket; origin + signed double-submit guard; hardening headers | `test_benchy_auth.py` |
| Keys stay references | `env://`/`secret-file://`/`keyring://`; raw key rejected; `0600` files; redacted logs | `test_benchy_security.py`, `test_benchy_setup.py` |
| No telemetry by default | OTel off unless enabled; no analytics in the SPA | `test_benchy_security.py` |
| Dependencies pinned and audited | exact versions + sha256 in `uv.lock`; offline audit + `pip-audit` hand-off | `test_benchy_dependencies.py` |
| Agent cannot mutate measurement | typed tool allowlist; no write/test/verifier/gold verbs | `test_benchy_onboarding.py` |
| Checkpoints fail closed | digest/hash compatibility; reject and restart clean | `test_benchy_worker.py::test_corrupt_checkpoint…` |
| Egress posture is disclosed | verifier `--network none`; Docker agent metadata pinning is real, destination filtering is modeled and audited | `test_benchy_egress.py`, report `security` block |
| Task health before scoring | reproducible env, gold 3×, untouched fails | `test_benchy_health.py` |

## What "reproducible" does and does not mean

- **Does:** the environment fingerprint, task definition, harness commit, model
  id, and every artifact are pinned in the manifest; a bundle can be verified
  independently; the score's denominator and exclusions are explicit.
- **Does not:** it does not claim the model is deterministic, that the
  benchmark's verifier is perfect, or that the score is ground truth. The
  platform's claim is *auditable execution*, not omniscience.

## The automation audit

Every report ends with a block generated from the event log, not from any
agent's self-report:

```
Automation audit (from the event log, not self-report)
  infra retry attempts:          ...
  trials with retries:           ...
  quarantined tasks:             ...
  escalations / budget kills:    ...
  tamper events / paths:         ...
  semantic mutations detected:   0   (structurally impossible)
  excluded trials:               ... (by class)
  agent spend:                   $...
```

If `semantic mutations detected` is ever nonzero, the system has been
compromised; there is no action type capable of producing one.
