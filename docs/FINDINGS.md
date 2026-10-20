# Findings from running a real benchmark task

Engineering log from the first real Terminal-Bench run
(`wal-recovery-ordering`, v2.0.3). Each finding changed the implementation.

## 1. Gold must live outside the artifact tree

**Symptom:** the task's structural gate crashed while parsing Python under
`/app`, but only on the gold run; the untouched environment passed.

**Cause:** we wrote the gold solution to `/app/.evalops/solution/...`. The task
declares `artifacts = ["/app/"]`, so the gold files were copied into the
verifier and scanned by the verifier's own gates. A verifier that scans the
workspace will treat your tooling as agent output.

**Fix:** gold goes to `/tmp/evalops-gold/`, outside any declared artifact path.
**Regression test:** `test_gold_never_lands_inside_the_artifact_tree`.

**Lesson:** the artifact boundary is sacred. Anything you place in the
workspace is agent output as far as the verifier is concerned.

## 2. Verifier flakiness is real, and must not be laundered

**Symptom:** the oracle run failed on the task's internal determinism run 8/10
with `privilege-dropped worker did not report success` — 96/97 tests passed in
the other runs.

**Cause:** this task's verifier forks each test into a `nobody` child and
decides pass/fail from a single byte over a pipe. Under this runner it
intermittently loses the byte. That is a **task-level flake**, not an agent
failure.

**What the platform did:** reported `FAIL` with the full verifier output and
evidence. It did **not** retry the verifier until it passed. That behaviour is
the product.

**What changed:**
- Task health samples gold more than once (`tb-health --gold-runs`, default 2)
  so flakiness surfaces before a scored run.
- The task's declared `cpus`/`memory_mb` are now applied to both agent and
  verifier containers, matching the benchmark's environment spec.

**Lesson:** a failure that only disappears on retry is a broken measurement,
not a pass. Surface it; do not smooth it.

## 3. Agent and verifier timeouts are different budgets

Terminal-Bench tasks can declare an 8-hour agent timeout and a 10-minute
verifier timeout. Using the agent's timeout for the verifier means a hung
verifier takes hours to surface. Verifier invocations now use the verifier's
declared budget; patch modes keep their own task timeout.

## 4. `docker cp` does not create parent directories

Writing `/tmp/evalops-gold/files/x.py` fails if `/tmp/evalops-gold/files`
doesn't exist. `put_text` now creates the parent chain before copying.
(Obvious in hindsight; only real containers expose it.)

## 5. An empty tree hash is a valid hash

`sha256("")` is a legitimate fingerprint of an empty workspace. Early Docker
checks compared two empty workspaces and "passed" without exercising the hash
at all. The committed integration test writes real content and checks both
equality (same content) and inequality (different content).

**Lesson:** test the property, not the plumbing. A trivially-true assertion is
worse than no assertion.

## 6. Reproducibility is a spectrum, not a boolean

The environment fingerprint is reproducible (identical tree hashes across
fresh builds). The *verifier* is not perfectly deterministic — that's the
benchmark's property, not ours. The honest claim is: "the environment and the
evidence are reproducible; the measurement's own flakiness is sampled and
reported."

This distinction is now baked into the trust documentation rather than
papered over.
