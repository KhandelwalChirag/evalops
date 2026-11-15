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

## 7. A real harness runs a setup wizard and then waits forever

**Symptom:** the mini-swe-agent trial aborted after printing its system prompt,
with `Warning: Input is not a terminal` / `Aborted`, and produced no patch.

**Cause:** two v2 behaviours that only appear without a TTY:
- With no global config it launches an interactive setup wizard. There is no
  TTY in a sandbox, so it aborts. `MSWEA_CONFIGURED=true` suppresses it.
- When the agent says it has finished, the default `interactive` agent prompts
  for another task. `--exit-immediately` turns "finished" into "exit".

A third, unrelated landmine: the litellm path imports `mcp`, so a bare
`pip install mini-swe-agent` fails every model call with `ModuleNotFoundError`
and retries with exponential backoff.

**Fix:** the adapter builds the environment explicitly and pins the install.
Harness retries are bounded (`MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT=2`): retry
policy belongs to evalops, which classifies and discloses it.

## 8. An agent's commit is not an escape hatch, but it was invisible

**Symptom:** mini-swe-agent created the solution, committed it (its own
recommended workflow runs `git commit`), and exited. evalops then reported
`harness exited without producing a patch`.

**Cause:** the patch was `git add -A && git diff --cached`, which diffs against
`HEAD`. After the agent commits, `HEAD` *is* the work, so the diff is empty.

**Fix:** provisioning records the baseline commit SHA; diff and `has_changes`
compare the index against that SHA. Anything the agent did — committed or not —
is in the patch. Regression test: `test_agent_commits_do_not_hide_the_work`.

**Lesson:** the harness owns the workspace, including its git history. A
measurement that trusts `HEAD` hands the agent a trivial way to produce nothing.

## 9. The gateway was proxying nothing of its own

**Symptom (found while wiring the first real model):** two independent faults,
either of which makes real-provider runs impossible.

- The sandbox's placeholder key was relayed upstream (only replaced when the
  request had **no** `Authorization` header), so OpenRouter returned 401.
- Provider responses arrive gzipped (the client advertises gzip); parsing them
  as UTF-8 raised `UnicodeDecodeError` inside the relay thread and reset the
  connection mid-trial.

**Fix:** the gateway is the sole owner of upstream credentials — it drops any
inbound `Authorization` and sets its own. Response bodies are decompressed for
usage capture only; the relayed bytes are untouched, and a parse failure can no
longer raise into the request path.

**Also fixed at the same boundary:** the real key was being exported into the
agent sandbox as `OPENAI_API_KEY`. It now only ever sees a placeholder.

**Lesson:** "pass-through proxy" is a claim to test, not assume. Both faults
were invisible to unit tests that used a cooperative upstream.

## 10. A whole benchmark is the wrong unit for iteration

Health gates sample gold twice, plus a baseline pair and an untouched run. On a
task with a 30-minute verifier that is hours before the first agent token.

**Change:** `tb-run` and `tb-health` accept repeated `--task-dir` and an
optional `--limit N`. The subset is sorted by task id, so "the first two" is
the same two every time, and each task gets its own health report. A subset run
still reports denominator integrity per task: excluded tasks never quietly
disappear from the score.

## 11. Two tasks failed health for a reason that was ours

**Symptom:** `session-window-debug` and `embedding-drift-monitor` both reported
`gold_passes: FAIL` with `no declared artifacts were produced by the agent`,
while gold had demonstrably written files. The env hash, baseline, and
empty-run gates all passed.

**Cause:** artifact staging in the Docker provider used `docker cp` into an
existing directory, which stages a tree under its **basename**. The caller then
looked for `<staging>/<declared path>` — `/app/app` and `/app/drift_monitor` —
and found nothing. Only single-component paths (`/app/`) worked, which is what
the previously validated task used.

**Fix:** copy each declared path to `<staging>/<declared path>` explicitly, and
lock with `test_copy_out_preserves_nested_declared_paths` plus a fake-provider
artifact test.

**Lesson:** the fake provider already staged paths correctly, so the offline
suite was green while real tasks were broken. A test double that is *more*
correct than production hides exactly this class of bug; the fix belongs in the
contract (declared path in, declared path out), not in the caller.

## 12. A cost number without receipts is not evidence

**Symptom:** artifact-mode trials reported `cost_usd` and `agent spend`, but
their evidence bundles contained no gateway transcript. Only patch-mode trials
stored `trial/<id>/gateway.jsonl`.

**Cause:** the transcript artifact was added inside the patch-mode branch of the
trial runner. The artifact-mode branch computed and reported cost, then returned
early.

**Fix:** `record_gateway_log()` runs once, before either branch: it stores the
transcript, adds it to the manifest, records the hash in evidence, and returns
the spend. `test_gateway_transcript_is_a_bundle_artifact` asserts the bytes are
retrievable by hash.

**Lesson:** evidence has to be a property of the trial, not of the code path
that happened to need it. Two branches that both report a number must both ship
its receipts.

## 13. An unbounded harness defeats a bounded platform

**Symptom:** the first scored real-agent trial ended with `Exit:
LimitsExceeded` after 40 steps and 386 s — and that was the *bounded* run.
mini-swe-agent v2 ships `agent.step_limit: 0` (unbounded) and `cost_limit: 3.`,
which free models never reach because each call costs $0.

**Why it matters:** evalops bounds *retries*, not the agent's own loop. On a
free tier with a daily request cap, an unbounded harness can consume the entire
quota in one trial and still produce an exclusion rather than a measurement.

**Fix:** the adapter bounds steps (`mini -c mini.yaml -c agent.step_limit=N`,
default 60, `--max-steps`), and records the bound in
`RunConfig.harness_config`, so the report says what the agent was allowed to do.
`LimitsExceeded` is a legitimate end state: the artifacts are still verified and
scored, and the run is still a measurement.

**Result of the first bounded run:** `embedding-drift-monitor`, 40 steps,
**7/11 tests passed, reward 0, scored FAIL** — no exclusion, no retry, no
laundering. That is the platform doing its job on a weak model.

## 14. Parallelism must not change what a run means

**Symptom:** the first parallel implementation dispatched a whole *task* (all
its trials) as one unit, so the quarantine check — which fires when a task
fails infrastructure repeatedly — ran once per task instead of once per trial.
`test_quarantine_after_repeated_infra_failures` failed: the second and third
trial of a broken task ran instead of being excluded as quarantined.

**Cause:** the scheduling decision was hoisted from "per trial" to "per task"
to make groups schedulable. The trial was the unit of scheduling, not the
task.

**Fix:** sequential mode (the default, `max_workers == 1`) keeps the original
per-trial scheduling exactly. Parallel mode groups a task's trials into one
worker job, so a task is checked once, when it is dispatched — quarantine and
budget then apply to work that has not started. That difference is documented
rather than hidden.

**Also required:** the event log is written from several threads now, so
`EventLog.append`/`read_all` take a lock; without it, sequence numbers and
line writes interleave and the log stops being the source of truth. A test
asserts sequence numbers stay unique and contiguous under three workers.

**Lesson:** "make it concurrent" is where a measurement quietly changes
meaning. The concurrency knob must not move the unit of scheduling, and the
one place where it does must be stated in the docs.

## 15. A failing test that mentions a missing file is a loss, not an outage

**Symptom:** the first suite run against a real local task failed its health
gates with `empty_fails: baseline cannot run the verifier: verifier path
missing` — even though the baseline had simply failed the test.

**Cause (two bugs, one trigger):**

1. The taxonomy rule `verifier: no such file or directory → VERIFIER (retryable)`
   matched pytest's own error text for a test whose body raised
   `FileNotFoundError: [Errno 2] No such file or directory: 'solution.txt'`.
   A genuine model failure was classified as a retryable verifier fault —
   the precise inversion of "infrastructure failures are never counted as
   model failures".
2. A local task's gold patch is an `fsdiff/1` tree diff, which only the fake
   provider could apply. On Docker, `git apply` rejected it, so the gold gate
   failed for a format reason. The offline suite passed and the real one did
   not — the same shape as finding 11.

**Fix:** the verifier scope now orders its rules so that *tests ran and failed*
wins over any infrastructure-looking pattern, `[Errno 2]` is a model failure,
and collection errors stay verifier faults. The Docker provider applies
`fsdiff/1` patches directly (no git needed), so one gold format works on every
provider.

**Lesson:** the failure taxonomy is a measurement device; a rule that is
"obviously right" in isolation (`no such file or directory` → missing infra)
can invert a score. Each rule needs a case where it must *not* fire, and the
fake provider must not be the only place a format works.

## 16. A provider is not a catalogue

**Symptom:** adding NVIDIA NIM produced two failures that looked like "the key
is wrong", and one that looked like "the model is wrong".

**What actually happened:**

1. The key had been pasted **twice** into `.env` (138 characters: one 68-char
   token repeated, plus two stray characters). The full string failed with
   `403 Authorization failed`; the authenticating copy — the last 70 characters
   — was accepted and even identified the account. A truncated prefix returned
   `401` (malformed) rather than `403` (well-formed but rejected), which is
   how you tell "wrong key" from "not entitled".
2. The account routes only **some** of the 83 models the catalogue advertises.
   The rest answer `404 Function '<uuid>' … Not found for account '<id>'` — a
   routing problem, not an auth problem. Two models worked
   (`nvidia/nemotron-3-ultra-550b-a55b`, `nvidia/nemotron-3.5-lightning-30b-a3b`);
   the famous ones (`nemotron-3-super-120b`, `nemotron-4-340b`,
   `llama-3.1-nemotron-70b`) did not. `evalops models list --probe` is now the
   tool that answers this in one command instead of thirty guesses.
3. The first agent run failed with `litellm.BadRequestError: LLM Provider NOT
   provided. You passed model=nvidia/nemotron-3-ultra-550b-a55b`. litellm reads
   the first path segment as a **provider** name, so a plain model id on an
   OpenAI-compatible endpoint is rejected. The adapter now routes model ids
   through litellm's `openai` provider (`openai/nvidia/nemotron-…`), which is
   also what keeps every call on the evalops gateway where it is transcribed
   and costed. Users write plain ids; the report shows plain ids.

**Lesson:** a provider is a *routing table*, not a list. "The model exists" and
"this account may call it" are different questions, and only the second one
decides whether your benchmark runs. Probe before you promise.

**What it bought us:** the same hard Terminal-Bench task, the same verifier, two
providers — the small free model 7/11 tests, Nemotron-3-Ultra 8/11, both
scored FAIL, neither excluded. `evalops compare` now shows *which* test
differed (the 550B model fixed the reference-window test the small one broke)
instead of two identical FAILs.

## 17. A benchmark image is not a harness runtime

**Symptom:** a 12-task Terminal-Bench run hit two blockers: many agent images
had no git, so the source-pinned harness install failed, and every trial was
hard-capped at the manifest's 900 s even when the task declared a multi-hour
agent timeout.

**Cause:** the harness was treated as task setup. That made each trial depend
on tools the task image never promised (git, a compiler, PyPI egress), and it
made the manifest's capability timeout an accidental universal cap. The exact
PyPI fallback unblocked the canary, but it still installed at trial time.

**Fix:** Docker agent groups now use a derived image
(`benchy-harness-<name>-<content hash>`) built from the benchmark image with the
harness preinstalled and cached by `(base image id, harness name/version/hash)`.
A missing base image or failed build is `INFRA_ENV` with the build error, never
a silent harness-less trial. Trial timeouts now resolve
run override → task-declared agent timeout → manifest fallback, then clamp by
the run wall-clock budget and an 8-hour ceiling; every input is disclosed in
events and the report. See [`HARNESS-PORTABILITY.md`](HARNESS-PORTABILITY.md).

**Lesson:** an evaluation platform's runtime belongs outside the thing being
evaluated. Cache it, version it, and make its failure an infrastructure
failure — not a reason to run a different experiment.

## 18. A binary gold fixture is not optional

**Symptom:** `layout-config-recreation2` failed health with `FileNotFoundError:
'/solution/fixtures/target_render.png'`, even though the file exists in the
task's `solution/` directory.

**Cause:** the loader read gold files as UTF-8 and silently skipped anything
that raised `UnicodeDecodeError` ("v0: text-only gold payloads"). The oracle's
`target_render.png` is a PNG, so the gold sandbox was missing the reference the
solution opens.

**Fix:** binary solution files are stored base64-encoded in the secret store
and decoded back to bytes when the gold sandbox is seeded. Text files remain
strings. Regression tests cover the loader round-trip and the health seam.

**Lesson:** "gold is text" is an assumption about task authors, not a fact
about tasks. If a solution reads a file, the runner must deliver the file's
bytes.

## 19. A non-root task image cannot create `/solution`

**Symptom:** `risk-scorer-replay` failed gold with `SandboxError: mkdir for
/solution failed: mkdir: cannot create directory '/solution': Permission
denied`.

**Cause:** the task image ends with `USER nobody`, while the harness stages
gold at the Harbor convention `/solution`. `docker exec` inherits the image
user, so the parent directory could not be created.

**Fix:** parent creation for harness-owned inputs retries once as root
(`docker exec -u 0 mkdir -p`), and the chmod fallback does the same. Only the
staging directory is created by root; the task's own user remains the default
for the gold command. The fallback is covered by a unit test so a real image is
not required to assert the contract.

**Lesson:** "the harness owns provisioning" has to include the image's user
boundary. A task that hardens its runtime must not accidentally block the
oracle from starting.

## 20. Harbor artifacts are a union, not a list of strings

**Symptom:** `vpp-loss-divergence` failed with `docker cp` looking for
`/workspace/{'source': '/usr/local/...', 'exclude': [...]}`. `payments-pipeline-fix`
had a second, different problem: its artifact needs a Kafka service.

**Cause:** the loader kept `task.toml`'s `artifacts` entries as raw Python
objects and the collector called `str()` on each one. Harbor's mapping form
(`{source, exclude}`, `{source, service}`) is not a path. The scored executor
had a duplicate copy of the same stringification bug, so fixing only health
would have left real runs broken.

**Fix:** the loader normalises artifact mappings into explicit specs, records
service-backed artifacts as `unsupported_features`, and both health and the
scored executor use one collector. It preserves the declared source path,
applies `exclude` globs relative to that source, and refuses service artifacts
with a precise reason instead of inventing a path.

**Lesson:** a format that exists in the upstream contract must be parsed once,
in the loader, and shared by every consumer. Two copies of a collector is two
chances to stringify a mapping.

## 21. A run budget is not a request size

**Symptom:** the first real 12-task run never reached a model. Every call
returned HTTP 402 from OpenRouter (`requested up to 128000 tokens, but can only
afford 3915`) and, on NVIDIA NIM, HTTP 400. The gateway transcript showed
`max_tokens: 2000000` on a 983-token request.

**Cause:** `benchy.gateway` treated the run-wide completion budget (2,000,000)
as the per-call `max_tokens` whenever the client did not send one. Providers
validate that number against the account's affordable output before running the
model; asking for two million tokens is rejected before a single token is
generated.

**Fix:** `max_tokens` is now the smaller of the remaining run budget and a
32,768-token per-call ceiling. A client-supplied lower value is preserved; a
larger one is clamped. The ceiling is recorded in `gateway.started` and in the
transcript, and regression tests pin all three cases
(`tests/benchy/test_benchy_gateway.py`).

**Lesson:** a platform's aggregate budget must never be delegated as a single
provider request parameter. Clamp at the boundary where policy becomes
protocol.

## 22. A harness install must not upgrade the task's own packages

**Symptom:** `embedding-drift-monitor`'s derived harness image failed to build
with `ERROR: Cannot uninstall numpy 1.26.4, RECORD file not found. Hint: The
package was installed by debian.` Other images would have installed the harness
but silently replaced distro `numpy` with 2.x.

**Cause:** mini-swe-agent's dependency tree (via litellm) pulls `numpy` and
`pandas`. Installing it into the benchmark image's system Python either fails on
Debian-managed files or succeeds by contaminating the environment the task is
about to measure.

**Fix:** the derived image installs the harness into `/opt/benchy-harness` with
`--ignore-installed`, and a small launcher at `/usr/local/libexec/benchy-mini`
inserts that prefix on `sys.path` and removes `PYTHONPATH` before `app()` runs.
The agent's shell commands therefore see the task's original interpreter:
system `numpy` stayed at 1.26.4 and `scipy` at 1.11.4 while `mini --help`
succeeded. The install plan and portability test assert the prefix and launcher.

**Lesson:** the harness runtime is an overlay, not a dependency upgrade. Shared
system Python is part of the benchmark's environment contract.

## 23. Free credits and model entitlement are different questions

**Symptom:** the OpenRouter key listed every model and answered a tiny probe,
but `/credits` reported `total_credits: 0`. The first real harness call failed
with 402. NVIDIA NIM advertised 83 models; one probe returned 404
`Function ... Not found for account`, and a second model hung past a 120 s
timeout.

**What worked:** OpenRouter free-tier models (50 requests/day) answered, and
NVIDIA NIM `nvidia/nemotron-3-ultra-550b-a55b` and
`nvidia/nemotron-3.5-lightning-30b-a3b` answered repeatedly. A probe with
`max_tokens: 20` is not a budget check: the provider only validates the
affordable output when the requested maximum is large.

**Lesson:** probe with the request shape the harness will actually send, and
check `/credits` separately from `/models`. An entitled model on a zero-credit
account is not a usable endpoint.

## 24. Declared task memory can exceed detected host memory

**Symptom:** four of the twelve healthy tasks declare `memory_mb = 8192`
(`layout-config-recreation2`, `pretrain-shard-corruption`,
`vf2-speedup-networkx`, `vpp-loss-divergence`). `/proc/meminfo` reports 7,641
MiB, the planner applies 15% headroom (6,495 MiB), and excluded all four before
a container started — although each had already passed 3/3 gold health under
the same 8,192 MiB cgroup on this node.

**Fix:** `BENCHY_NODE_CPUS` / `BENCHY_NODE_MEMORY_MB` let the operator declare
the enforced sandbox capacity explicitly. The values are used as declared and
recorded in the plan; they do not change a task's own floor. The override is
tested in `tests/benchy/test_benchy_planner.py`.

**Lesson:** detection is a default, not a fact about the runtime. When the
enforced cgroup limit is larger than MemTotal/0.85, an explicit declaration is
more honest than relabeling the task or running it under-provisioned silently.

## 25. Preflight overwrote the disk record it had just written

**Symptom:** `test_run_service_records_disk_warning` failed with `KeyError:
'disk'` even though `start()` had written a `warn` disk record. The full suite
surfaced it during OSS-004; the run itself was unaffected.

**Cause:** `start()` wrote `recovery["disk"]` and then called
`_preflight_run(run)` with the `Run` object loaded *before* that write.
`_preflight_run` merged `preflight` into the stale recovery document and saved
it, silently dropping `disk`.

**Fix:** `_preflight_run` re-reads the run and merges into the current recovery
document. The existing retention test is the regression check; `62 passed` in
the e2e/retention/gateway/planner/cost/portability slice after the fix.

**Lesson:** a lifecycle step that writes two records must merge into current
state, not into the snapshot it was called with.
