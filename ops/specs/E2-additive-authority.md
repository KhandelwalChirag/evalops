# E2 — Additive overlay authority + repair-first

**Status:** FROZEN · v1 · 2026-12-05
**Owner:** `lead` · Epic: `t_d2d0c79b` · Spec card: `t_085693e8`
**Code base for every line reference in this document:** `06d5440` (`origin/master`, 2026-12-05)

This document is the contract for E2. It closes every question a worker would
otherwise improvise on. If a worker needs a decision that is not written here,
the card is blocked with the missing decision named — the worker does not choose.

**Change control.** After freeze, any change to a decision in this document
needs a new version (`v2`) and `lead` sign-off in the spec's card. A card body
may narrow a decision but never silently widen one.

**Open questions:** none. Every item below is decided. The one item that depends
on a future measurement — which repos prove the epic — is decided *by rule*
(§6), so no design session is required when the measurement lands.

---

## 0. The rule this whole epic serves

> Would the fix change the object under test? If yes, never. If no, allowed.
> — human directive, 2026-12-05

Three dispositions, and nothing else:

| Bucket | Meaning | Action |
|---|---|---|
| **Setup failure** | deps, base image, entrypoint, headless flag, paths, launch-only config, benchmark task setup, our overlay | the agent may fix it |
| **Measurement outcome** | agent drifts, weak patch, bad tool use | never "fixed"; it is the result |
| **Structural unsupported** | the fix would edit the harness's own prompt, agent loop, or tool design | honest verdict, no run |

Today `fs.write` is in `DENIED_TOOLS` (`benchy/onboarding/agent.py:60-72`), so the
agent can only propose a manifest. E2 gives it a write channel that *cannot* touch
the object under test.

### 0.1 Fixed points — E2 does not change these

- The nine gates, their pass/fail semantics, and `REQUIRED_GATES`
  (`benchy/onboarding/gates.py:28`).
- The verifier, the gold patch, fixtures, retries, and
  `FAILURE_COUNTS_AGAINST_MODEL` (`benchy/states.py:229`) — which stays exactly
  `{FailureClass.MODEL_FAIL}`.
- The evidence bundle layout, artifact naming, and digest scheme
  (`benchy/report.py:1229 def verify_bundle`). E2 adds keys inside existing evidence
  objects and reuses existing artifact kinds; it does not add a bundle format.
- Cost semantics (`KNOWN` / `KNOWN_FREE` / `UNKNOWN`), secret handling, and the
  kernel (`run_service`, `planner`, `domain`).
- No edit to a harness's prompt, agent loop, or tool design. That is
  `STRUCTURAL_UNSUPPORTED` by definition.

---

## 1. D1 — The overlay boundary as a testable object

The overlay is a **build-context and launch layer**. It is not a patch to the
harness source tree. Additive means: files it contributes are *added*, never
overlaid onto a path the harness already owns.

### 1.1 Overlay root — exact path

- Write-time root: `overlay_root = <probe_root>/overlay`, a **sibling** of the
  probe repo and of the existing `proposal` dir.
  - `probe_root` is the existing `AgentSpec.probe_root`
    (`benchy/onboarding/agent.py:442`), whose sibling `proposal/` is already
    created at `benchy/onboarding/agent.py:444`. This is the established
    convention; do not invent a new base directory.
  - The harness clone is `inventory.root`. `overlay_root` MUST NOT be inside
    `inventory.root`, and this is asserted, not assumed:
    `assert not overlay_root.is_relative_to(Path(inventory.root))`.
- Persisted form: the overlay tree is stored as a content-addressed artifact
  (`ArtifactStore.put_bytes`, kind `overlay`, name `overlay-<digest[:12]>.tar`)
  so a frozen manifest can be re-materialised on any machine without the probe
  directory. The runtime re-verifies `hash_tree(materialised_root) == digest`
  before use; mismatch is a hard error (`OverlayIntegrityError`), never a warning.
- Trial form: materialised read-only under the run's state dir, never inside
  `harness_dir` (`/opt/benchy-harness` in Docker, `root/harness` in the process
  driver).

Three zones inside `overlay_root`, and nothing else:

```
overlay_root/
  Dockerfile        # the build recipe; used INSTEAD of the generated one
  context/**        # files the Dockerfile COPYs into the image
  runtime/**        # read-only mount at /opt/benchy-overlay (shims, launch config)
```

Zones exist because the commonest overlay is a generated `Dockerfile` for a repo
that already ships one. A build recipe is not a file in the harness tree, so it
cannot "shadow" anything: zones are disjoint from `harness_dir` and from
`/workspace` by construction.

### 1.2 What `fs.write` may touch — and what it must refuse

`fs.write` moves from `DENIED_TOOLS` to `ALLOWED_TOOLS`
(`benchy/onboarding/agent.py:46-72`) but is scoped to `overlay_root` alone. The
guard has two layers, both required:

1. `_guard` (`agent.py:512`) refuses `fs.write` when `self.spec.overlay_root is None`
   (defence in depth: no overlay root configured means no write tool).
2. `ProbeTools.write(path, content)` resolves the target through a new
   `_confine_overlay`, modelled on the existing `_confine`
   (`agent.py:292-297`), and never reuses `_confine(..., allow_proposal=True)`.

Refusal table — every row is a `ToolPolicyError` with a machine-readable
`code` and the attempted path as evidence:

| # | Refused | `code` |
|---|---|---|
| 1 | target resolves outside `overlay_root` (after `.resolve()`, so `..` and symlink escapes are caught) | `overlay.escape` |
| 2 | absolute path, or any path whose first segment is `..` | `overlay.absolute` |
| 3 | path outside the three zones of §1.1 (`Dockerfile`, `context/**`, `runtime/**`) — this is the "additive" rule: the write channel has exactly three destinations and none of them is the harness tree | `overlay.zone` |
| 4 | any segment named `.git`, `node_modules`, `__pycache__`, `.venv`, `venv` | `overlay.excluded_dir` |
| 5 | file name matching the secret patterns already used for bundle scanning (`*secret*`, `*.env`, `*.pem`, `*.key`, `id_rsa*`, `.npmrc`, `.pypirc`, `.netrc`, credentials helpers) | `overlay.secret_path` |
| 6 | non-UTF-8 content, or content containing a NUL byte (v1 is text-only; binary stays unsupported) | `overlay.binary` |
| 7 | per-file > 200 KiB, tree > 1 MiB, > 32 files, path depth > 4 | `overlay.too_large` |
| 8 | symlink target creation (`fs.write` never creates symlinks) | `overlay.symlink` |
| 9 | any write when the repair budget is exhausted (§3) | `overlay.budget_exhausted` |
| 10 | `Dockerfile` whose first instruction is not exactly `FROM <manifest.metadata.probe.base_image>` | `overlay.base_image_mismatch` |
| 11 | `Dockerfile` containing a `COPY`/`ADD` whose destination is under the harness dir (`/opt/benchy-harness`), the task workdir (`/workspace`), or `/tests` | `overlay.dockerfile_destination_denied` |

Rules 3, 10 and 11 are the three that keep the object under test still:

- **Rule 3** makes additivity structural instead of a name comparison: `fs.write`
  has three destinations, all disjoint from the harness tree, so no overlay path
  can ever shadow a harness file. An agent that wants to rewrite one of the repo's
  own files has no tool that can, and the classifier returns
  `STRUCTURAL_UNSUPPORTED` (§2) for that request.
- **Rule 10** stops an overlay from silently swapping the environment for an
  easier one. A different base image is a different measurement.
- **Rule 11** is the decidable check on the one place where an overlay could still
  reach the harness tree (a `COPY … /opt/benchy-harness`). What the lint cannot
  decide — a `RUN` that writes there — is caught by the trial-time byte-identical
  assertion (§1.4), which is the real enforcement.

The agent may not self-declare the overlay digest. At `manifest.propose` time the
runtime **recomputes** `hash_tree(overlay_root)` and overwrites any
agent-supplied value; a mismatch between a supplied and the computed digest is a
`ToolPolicyError` (`overlay.digest_mismatch`), because a declared digest the
runtime cannot reproduce is a fabricated claim.

### 1.3 Overlay digest bound into manifest identity

The overlay digest is recorded in `manifest["metadata"]["overlay"]`
(`benchy/onboarding/scanner.py:626` already builds `metadata`; follow the
`metadata.probe` / `metadata.smoke` pattern):

```json
"overlay": {
  "schema_version": 1,
  "digest": "<64 hex>",              // hash_tree(overlay_root), DEFAULT_EXCLUDES
  "artifact_sha256": "<64 hex>",     // sha256 of the stored overlay tar
  "base_image": "<image ref>",       // must equal metadata.probe.base_image
  "file_count": 3,
  "bytes": 4211,
  "rule_ids": ["R02"]                // sorted, deduplicated; see §2
}
```

`metadata` is part of `HarnessManifest.identity_payload()`
(`evalops/contracts/harness.py:551-567`), so **the overlay digest changes
`content_hash` and therefore `manifest_id`**. That is the point: a run with an
overlay is a different setup identity from the same repo without one, and the
comparability key (§4 item 7) cannot silently mix them.

Deliberate exclusion: the repair log, the attempt count, and the rule history are
**not** in `metadata.overlay`. Two runs that reach the same final overlay by
different paths must produce the same `manifest_id` (otherwise image caching and
comparability break). History lives in evidence, not in identity.

### 1.4 The byte-identical harness-tree assertion

This is a test, not a sentence in a report. Two capture points, one comparison,
one failure class.

- Primitive: a new `harness_tree_hash(group)` in `benchy/execution/base.py` +
  `benchy/execution/factory.py`, because the two drivers address the harness
  differently:
  - Docker: `group.tree_hash("/opt/benchy-harness")` (`benchy/execution/factory.py:158`
    → `evalops/exec/local_docker.py:424`).
  - Process: `group.tree_hash("harness")` (`benchy/execution/base.py:422`).
- The bracket starts **after** the harness image is built and installed (the build
  is setup), at `TrialState.READY`. Before: in `benchy/executor.py` at the point
  that already captures `env_digest = agent_group.tree_hash()` and emits
  `sandbox.ready` (`benchy/executor.py:441-448`) — capture `harness_tree_before`
  there and store it on the trial. After: at the transition into collecting,
  before verification. Both digests therefore describe the same post-build tree.
- Compare with `hash_tree`'s `DEFAULT_EXCLUDES` (`evalops/core/hashing.py:22`),
  so interpreter caches (`__pycache__`, `.pytest_cache`, `node_modules`, `.venv`)
  do not produce false positives.
- Mismatch → `failure_class = FailureClass.HARNESS_TREE_MUTATED` (new, added to
  `FailureClass` and `EXCLUDABLE_FAILURES` in `benchy/states.py:100,212`), the
  trial is `excluded`, its verdict is `ERROR`, and the evidence is
  `{"harness_tree_before", "harness_tree_after", "overlay_digest", "harness_dir",
  "changed_paths": [...] }` where `changed_paths` comes from
  `build_fsdiff(snapshot_tree(before), snapshot_tree(after))`
  (`benchy/execution/base.py:107`) limited to 50 entries.
- `HARNESS_TREE_MUTATED` is **never** scored and **never** `MODEL_FAIL`. A moved
  object under test voids the measurement; it does not make the model wrong.

Existing precedent to extend rather than duplicate: the probe-time
`no_task_mutation` gate already compares `hash_tree(Path(source.local_path))` to
`source.tree_hash` (`benchy/onboarding/gates.py:300-309`), and the assistant path
already has `_assert_repo_unchanged` (`agent.py:1375`). E2's addition is the
*trial-time* assertion on the *harness* tree; the gate-level assertion stays as is
(it protects the canonical clone, which the probe never touches).

### 1.5 How the overlay is consumed

- Build context: `evalops` builds `context/Dockerfile` + `context/harness/`
  (`benchy/execution/harness_image.py:575 prepare_harness_image`, context write at
  `:713`). When an overlay exists:
  - `overlay/Dockerfile` is used **instead of** the generated recipe
    (`render_harness_dockerfile`, `harness_image.py:541`);
  - `overlay/context/**` is copied to `context/overlay/**`, so the recipe's
    `COPY --from` / `COPY overlay/...` resolves;
  - `overlay/runtime/**` is mounted read-only at `/opt/benchy-overlay` and its
    path is exported as `BENCHY_OVERLAY_DIR` to the entrypoint. Launch-only config
    (env, headless flags, shims) is contributed as files there; the manifest's
    `entrypoint.command_template` is never edited in place — a shim is a new file.
- Cache key: `harness_image_identity` (`harness_image.py:494`) gains
  `overlay_digest`. Two overlays never share a cached image; the same overlay
  always hits the cache.
- No zone is ever mounted writable, and none is inside `harness_dir` or
  `/workspace`. If a harness needs writable runtime state, that is a setup defect:
  the overlay points its state env var at `$HOME` / `/workspace` (§1.4's
  diagnosis says so).

---

## 2. D2 — The three-bucket classifier as data

Classification is a **table lookup**, at runtime, with no LLM in the decision.
The LLM may *propose* a new rule offline (a card, reviewed by lead); it may never
decide a bucket for a live failure.

### 2.1 Shape

New module `benchy/onboarding/classify.py`:

```python
@dataclass(frozen=True)
class Rule:
    rule_id: str                 # "R01" … stable, never reused
    bucket: str                  # SETUP_FIXABLE | SETUP_BUDGET | MEASUREMENT | STRUCTURAL | INFRA
    gates: tuple[str, ...]       # gate names this rule applies to
    pattern: str                 # Python re, matched against the gate detail/log excerpt
    action: str                  # OVERLAY_WRITE | RAISE_APPLIED_BUDGET | NONE
    reason: str                  # template, may interpolate {gate} {match} {floor} {applied}
    evidence_keys: tuple[str, ...]  # names that must be present in the evidence dict

@dataclass(frozen=True)
class Classification:
    bucket: str
    rule_id: str                 # "" only for UNCLASSIFIED
    reason: str
    action: str
    evidence: dict[str, Any]
```

`classify(gate_name: str, detail: str, *, budget: dict | None) -> Classification`
walks `RULES` in order, first match wins. **No match → `bucket="UNCLASSIFIED"`,
`rule_id=""`**, and no repair is attempted (§3). An unmatched signature is a
classifier gap that is counted and reported, never guessed into a bucket.

### 2.2 Rules, v1

Matched against the failing gate's `detail` (bounded to 4000 chars) plus the
gate's log excerpt. Regexes are case-insensitive unless stated.

| id | gate | signature (abridged) | bucket | action | reason |
|---|---|---|---|---|---|
| R01 | `install` | `ModuleNotFoundError\|No module named\|command not found\|not recognized as an internal\|E: Unable to locate package\|npm ERR!\|error: failed to run custom build command` | SETUP_FIXABLE | OVERLAY_WRITE | `install_dependency_missing` |
| R02 | `build_reproducible` | `returned a non-zero code\|exec format error\|no matching manifest for\|failed to solve\|digest mismatch` | SETUP_FIXABLE | OVERLAY_WRITE | `image_build_not_reproducible` |
| R03 | `headless_boot` | `exec format error\|Permission denied\|Cannot find module\|No such file or directory\|not found` | SETUP_FIXABLE | OVERLAY_WRITE | `headless_entrypoint_unusable` |
| R04 | `one_task` | smoke completed but the declared artifact is empty/size 0 **and** `floor_steps > 0` **and** `applied_steps < floor_steps` | SETUP_BUDGET | RAISE_APPLIED_BUDGET | `ceiling_below_floor: applied={applied} floor={floor}` |
| R05 | `one_task` | `timed out\|Timeout` **and** `floor_timeout_s > applied_timeout_s` | SETUP_BUDGET | RAISE_APPLIED_BUDGET | `timeout_below_floor: applied={applied} floor={floor}` |
| R06 | `one_task` | smoke ran, transcript present, artifact not produced, budget at or above floor | MEASUREMENT | NONE | `smoke_failed_at_or_above_floor` |
| R07 | `gateway_transcript` | `401\|403\|invalid api key\|quota\|rate limit\|429` | INFRA | NONE | `model_endpoint_refused` |
| R08 | `gateway_transcript` | `Connection refused\|Could not resolve host\|Temporary failure in name resolution` | INFRA | NONE | `network_unreachable` |
| R09 | `no_task_mutation` | any | MEASUREMENT | NONE | `probe_mutated_its_own_tree` (never repaired; report) |
| R10 | any gate | detail reports a change **inside the harness source tree** or a request to edit a harness source file (`cc_`, `def run_agent`, harness prompt file) | STRUCTURAL | NONE | `fix_would_edit_harness_source` |

Two properties are load-bearing and each gets a test:

1. **R04/R05 inherit E1c2.** A ceiling below the harness's own floor is
   `SETUP_BUDGET`, never `MODEL_FAIL`. This table is downstream of
   `capabilities.budget` (`floor_steps`, `floor_source`, `applied_steps`,
   `floor_timeout_s`, `applied_timeout_s`) produced by `t_ecb81e6f`. If
   `floor_source == "unknown"`, R04/R05 **cannot** match and the failure keeps its
   honest classification — never claim a defect you cannot source.
2. **R06/R09 are measurements.** They produce no repair and no overlay. Their
   verdict is `BLOCKED` with `reason_code = MEASUREMENT_NOT_SETUP` — not
   `UNSUPPORTED`, because the repo is not structurally unsupported.

### 2.3 Verdict mapping (one reason code per outcome)

The verdict object is E1b's `HandoffVerdict` (`benchy/handoff_verdict.py`), used
unchanged except for one **additive** key:

```json
"classification": {
  "bucket": "SETUP_FIXABLE",
  "rule_id": "R01",
  "reason_code": "REPAIR_EXHAUSTED",
  "evidence": { "...": "..." }
}
```

E1b's `to_dict()` exact-shape test is *extended* to assert the new key, never
deleted or loosened; `schema_version` stays `1` (additive optional field).

| Classification | verdict.status | reason_code | Counts in onboarding rate? |
|---|---|---|---|
| SETUP_FIXABLE, gates now pass | — (frozen) | — | yes (as a success) |
| SETUP_FIXABLE, budget/attempts exhausted | `UNSUPPORTED` | `REPAIR_EXHAUSTED` | yes (as not recovered) |
| SETUP_BUDGET | `BLOCKED` | `SETUP_BUDGET` | no — excluded, reported as budget |
| MEASUREMENT | `BLOCKED` | `MEASUREMENT_NOT_SETUP` | yes (as not recovered) |
| STRUCTURAL | `UNSUPPORTED` | `STRUCTURAL` | yes (as not recovered) |
| UNCLASSIFIED | `UNSUPPORTED` | `UNCLASSIFIED_SIGNATURE` | yes, **and** counted as a classifier gap |
| INFRA | `BLOCKED` | `INFRA` (+ `failure_class`) | no — never folded into the rate |

`UNSUPPORTED` means "this repo cannot be onboarded without changing the object
under test". `BLOCKED` means "the product did not get a fair attempt". The two are
never interchanged.

---

## 3. D3 — Repair-first: budget, audit trail, stop point

### 3.1 Bounds (constants, not config)

| Bound | Value | Why |
|---|---|---|
| repair attempts per repo (attempt 0 = manifest-only) | 3 | beyond this the overlay is guesswork, not a fix |
| overlay writes across all attempts | 24 | one file per observed setup defect, plus shims |
| per-attempt wall clock | 120 s | gates dominate; a stuck attempt is a bug |
| setup phase wall clock (all attempts) | 600 s | leaves ≥20 min of E1d's 30-min per-repo bound for the trial |
| files / tree / per file | 32 / 1 MiB / 200 KiB (§1.2 row 7) | an overlay is a shim layer, not a fork |
| gate runs | exactly one full nine-gate run per attempt | no partial re-runs; partial passes hide regressions |

An attempt is: classify → (if `SETUP_FIXABLE`) apply the action → full gate run →
record. The counter increments on the *gate run*, not on the write, so a failed
classification never burns an attempt.

### 3.2 Repair actions

Only two action types exist, both from §2.2:

- `OVERLAY_WRITE` — `fs.write` into `overlay_root` (§1.2), then a full gate run.
- `RAISE_APPLIED_BUDGET` — set `capabilities.budget.applied_steps` /
  `applied_timeout_s` to the E1c2-derived applied value. The agent may only
  **raise to the derived value**; it may never lower a floor, invent
  `floor_steps`, or change `floor_source`. A sub-floor ceiling that survives this
  raise is `SETUP_BUDGET` and exits as an exclusion.

No other mutation is a repair. `manifest.propose` remains the only way a manifest
changes, and every proposed manifest is re-gated.

### 3.3 Stop point — exactly one of these, in this order

1. All nine required gates pass → `FROZEN`, overlay recorded in
   `metadata.overlay`, repair log persisted. This is the success path.
2. Classification is `MEASUREMENT`, `STRUCTURAL`, `SETUP_BUDGET`, or `INFRA` →
   stop **immediately**, no further attempt, emit the verdict from §2.3.
3. Classification is `UNCLASSIFIED` → stop immediately, emit
   `UNSUPPORTED` / `UNCLASSIFIED_SIGNATURE` with the gate detail as evidence.
4. Attempts reach 3, or writes reach 24, or the 600 s setup clock expires →
   emit `UNSUPPORTED` / `REPAIR_EXHAUSTED` with the last failing gates and the
   last overlay digest.

There is no fifth outcome and no "try one more thing". The stop is code, and the
test asserts the exact number of gate runs.

### 3.4 Audit trail — every decision, replayable

Two artifacts, both content-addressed:

1. `overlay-repair-log.json` — one JSON object per attempt:
   ```json
   {"attempt": 1, "rule_id": "R01", "bucket": "SETUP_FIXABLE", "action": "OVERLAY_WRITE",
    "files": [{"path": "Dockerfile", "sha256": "...", "bytes": 412}],
    "overlay_digest_after": "...", "gate_runs": 2,
    "failing_before": [{"name": "install", "detail": "..."}],
    "failing_after": [], "at": 1796470000.0}
   ```
2. `handoff-verdict-<manifest_id>.json` — E1b's verdict, for every non-frozen exit.

Both are persisted through `ArtifactStore` and copied into the run bundle when a
run follows onboarding (§4 item 3), so the trail is offline-verifiable with the same
`verify_bundle` that checks every other artifact.

---

## 4. D4 — Denominator and evidence rules

1. **Overlay digest in the manifest** — `metadata.overlay.digest` (§1.3), which
   changes `manifest_id` and therefore the comparability key. A frozen manifest
   with an overlay is a distinct setup identity.
2. **Overlay artifact in the bundle** — at run finalize, the overlay tar is
   written into the run's artifacts (`put_run_bytes`, kind `overlay`) so
   `export_bundle` copies it and `verify_bundle` checks its `sha256` with no new
   bundle format. Offline chain: `manifest_id` → `metadata.overlay.digest` →
   `artifact_sha256` → bytes → recompute `hash_tree` == `digest`.
3. **Harness-tree assertion in the bundle** — recorded twice, both inside existing
   evidence objects:
   - event `overlay.tree_asserted` in `events.jsonl` (already hashed into the
     bundle manifest), carrying `harness_tree_before`, `harness_tree_after`,
     `identical`, `overlay_digest`;
   - `report.json["integrity"]["harness_tree"]` =
     `{harness_tree_before, harness_tree_after, identical, overlay_digest}`.
   `verify_bundle` gains three additive consistency errors:
   `overlay_artifact_missing` (digest present, artifact absent),
   `overlay_digest_mismatch` (`integrity.harness_tree.overlay_digest` ≠
   `metadata.overlay.digest`), `harness_tree_assertion_missing` (or `identical`
   is not `True`) when the manifest id carries an overlay. These are checks on
   fields that already exist in the evidence; the layout is unchanged.
4. **No exclusion because of the overlay.** An overlay run is scored like any
   other. Exclusions are exactly the E1c2 set plus `HARNESS_TREE_MUTATED`. A repo
   is never excluded, or excluded *less*, because an overlay was used — that
   would be gaming the denominator.
5. **`SETUP_BUDGET` stays an exclusion** per E1c2: class + reason + the six
   budget fields in evidence; not in the scored denominator; not `MODEL_FAIL`.
6. **Cost unchanged.** An overlay adds no model call. Any call an overlay build
   triggers is recorded with its own status; `UNKNOWN` is never `$0.00`.
7. **Comparability.** Reuse E1c1's key (`sealed.comparability_key`) and
   `compare_runs`' `not_comparable_reason` (`evalops/report/compare.py:230`); do
   not fork them. Different `overlay.digest` ⇒ not comparable, with the reason
   naming the digest difference.

---

## 5. D5 — What counts as the epic's proof

The proof is a **rate**, not three anecdotes:

- `reached_frozen_with_overlay = K` of `N` eligible repos, each with:
  a recorded overlay, `metadata.overlay.digest`, a
  `harness_tree_before == harness_tree_after` assertion in its bundle, a repair
  log, and `benchy verify: OK`.
- `N` is the number of repos the selection rule (§6) admits, capped at 3.
  The epic reports `K of N`; it never reports `K of 3` when `N < 3`.
- A deliberately drifting harness must additionally produce a legitimate scored
  `FAIL`/`ERROR` that the agent does **not** "fix". This is the anti-gaming
  control and it is part of E2d's acceptance, not optional.
- The rate is measured against the frozen E1d list; a repo substituted mid-run
  invalidates it.

---

## 6. D6 — Which 3 repos prove it (selection rule, binding)

The repos are chosen **only** from E1d's non-success verdicts
(`ops/reports/qa/2026-W50-E1-zero-touch.json`, card `t_908a9274`). This is a
procedure, not a judgement call, and it is executed by E2d *after* E1d lands.

1. **Source.** The E1d JSON is the only admissible input. A repo not in its
   frozen 10 is ineligible, even if it looks easier.
2. **Eligibility.** `outcome ∈ {BLOCKED, UNSUPPORTED}` AND, applying §2.2 to the
   recorded `failing_gates[].name` + log excerpt, `bucket == SETUP_FIXABLE` with
   `action == OVERLAY_WRITE`. Record the `rule_id` you matched.
3. **Ineligible, by rule.** `INFRA_*` (not a harness defect), `MEASUREMENT`
   (never repaired), `STRUCTURAL` (the fix is forbidden), `SETUP_BUDGET`-only
   failures (not overlay-fixable), and any repo whose fix needs a harness-source
   edit.
4. **Ranking.** (a) distinct failing gate first, (b) distinct primary language,
   (c) fewest estimated attempts, (d) lowest `time_to_first_trial_s`. Ties are
   broken by that order; no other criterion may be introduced.
5. **Pinning.** For each selected repo record: `repo_url`, `commit` exactly as
   E1d pinned it, `failing_gate`, `rule_id`, and the E1d verdict artifact
   `{path, sha256}` verbatim. These five fields are copied into the E2d card
   before the first run.
6. **Shrink, do not invent.** If `k < 3` eligible, E2d's list is `k` repos and the
   acceptance is `k of k`; the epic's claim shrinks with it, in the report and in
   `NORTH_STAR.md`'s wording. If `k == 0`, E2d blocks with the E1d report as
   evidence and E2 is re-scoped by `lead` — no repo is ever added to make the
   number.

---

## 7. Card cut

Four cards. The requested three-card cut (E2a/E2b/E2c) became four because the
400-changed-line rule and the one-concern rule both bind: write authority and the
trial-time tree assertion are two independent trust surfaces, each separately
testable and separately reviewable, and bundling them puts the card at ~480
changed lines. This is the redecomposition trigger from E1 applied to E2, not a
scope change.

Every card: one concern, ≤400 changed lines, one named acceptance test that fails
without the change, explicit non-goals, files likely to change, branch from
`origin/master` in a worktree, PR title `[<card-id>] …`, and the standard
`kanban_complete` metadata.

### E2a — `[E2a] Overlay write authority: fs.write confined to an overlay root, digest bound into the manifest`

- **Trust-sensitive: `qa` sign-off in addition to `lead` review** (it creates a
  write channel inside the onboarding agent).
- **Acceptance test:** `test_overlay_write_is_confined_and_digest_is_manifest_identity`
  — (i) `fs.write` to `../escape`, to an absolute path, to `repo/README.md`
  (outside the three zones) and to `overlay/.git/config` each raise
  `ToolPolicyError` with the §1.2 code and leave `overlay_root` and
  `inventory.root` byte-identical; a `Dockerfile` that `COPY`s to
  `/opt/benchy-harness` is refused with `overlay.dockerfile_destination_denied`;
  (ii) a successful write produces `metadata.overlay.digest == hash_tree(overlay_root)`
  and a **different** `manifest_id` than the same manifest without the overlay;
  (iii) a supplied-but-wrong digest is rejected with `overlay.digest_mismatch`.
- **Non-goals:** no classifier, no repair loop, no trial-time assertion, no
  bundle change, no gate semantics, no LLM in any path.
- **Files likely:** `benchy/onboarding/agent.py` (tool sets, `_confine_overlay`,
  `ProbeTools.write`, `AgentSpec.overlay_root`), `benchy/onboarding/overlay.py`
  (new: limits, write, digest), `benchy/onboarding/scanner.py` (`metadata.overlay`),
  `tests/benchy/test_benchy_overlay.py` (new),
  `tests/benchy/test_benchy_onboarding_agent.py`.

### E2b — `[E2b] Trial-time harness-tree assertion: hash before/after, exclude on mutation, prove it offline in the bundle`

- **Trust-sensitive: `qa` sign-off in addition to `lead` review** (it is the
  assertion that licenses every overlay claim).
- Depends on E2a (a trial with an overlay needs the digest to assert against).
- **Acceptance test:** `test_harness_tree_byte_identical_after_trial_and_assertion_is_in_bundle`
  — run a trial through a fixture harness that writes a file inside
  `harness_dir`; assert `failure_class is HARNESS_TREE_MUTATED`, the trial is
  excluded, verdict `ERROR`, `changed_paths` names the file, the run is not
  scored; then run the clean harness and assert
  `harness_tree_before == harness_tree_after`, the event `overlay.tree_asserted`
  exists, `report["integrity"]["harness_tree"]["identical"] is True`, the overlay
  artifact is in the bundle, and `benchy verify` is `OK` offline.
- **Non-goals:** no classifier, no repair, no read-only mount, no change to
  `no_task_mutation`, no verifier change.
- **Files likely:** `benchy/execution/base.py`, `benchy/execution/factory.py`
  (`harness_tree_hash`), `benchy/executor.py` (`:441` capture + collect compare),
  `benchy/states.py` (`HARNESS_TREE_MUTATED`, `EXCLUDABLE_FAILURES`),
  `benchy/report.py` (`integrity.harness_tree`, three `verify_bundle` errors),
  `tests/benchy/test_benchy_execution.py`, new
  `tests/benchy/test_benchy_overlay_evidence.py`.

### E2c — `[E2c] Three-bucket classifier as data + repair-first budget + honest verdict`

- **Trust-sensitive: `qa` sign-off in addition to `lead` review** (it decides
  what is excluded from the denominator).
- Depends on E2a (the write path it drives) and `t_ecb81e6f` (the budget fields
  R04/R05 read).
- **Acceptance tests:** `test_classifier_requires_a_rule_and_never_llm_judges`
  (an unmatched signature yields `UNCLASSIFIED` and zero repair attempts) and
  `test_repair_stops_at_budget_and_emits_unsupported_with_log`
  (attempts stop at exactly 3 gate runs, the log has 3 entries, the verdict is
  `UNSUPPORTED`/`REPAIR_EXHAUSTED` with the last failing gates). Plus the
  inherited regression `test_sub_floor_ceiling_is_setup_budget_not_model_fail`.
- **Non-goals:** no new gate, no new `ActionType`, no LLM in classification, no
  change to `FAILURE_COUNTS_AGAINST_MODEL`, no overlay-write rules beyond §1.2.
- **Files likely:** `benchy/onboarding/classify.py` (new), `benchy/onboarding/agent.py`
  (repair loop, stop point), `benchy/handoff.py` / `benchy/handoff_verdict.py`
  (additive `classification` block), `benchy/states.py` (`SETUP_BUDGET` consumer),
  `tests/benchy/test_benchy_classify.py` (new),
  `tests/benchy/test_benchy_handoff.py`.

### E2d — `[E2d] Proof: N eligible repos from E1d's verdicts onboard via a recorded overlay`

- **Assignee `qa`. Measurement only — no product code.**
- Depends on E2b, E2c, and `t_908a9274` (E1d's verdicts).
- **Acceptance:** for each of the `N` repos selected by §6 (pinned in the card
  body before the first run), a bundle with `verify: OK`, `metadata.overlay.digest`,
  `harness_tree_before == harness_tree_after`, a repair log, and
  `reason_code`/`classification` recorded; plus the drifting-harness control that
  scores a legitimate `FAIL` and is not repaired. Report `K of N`, the rule id
  per repo, and the failure-class histogram.
- **Non-goals:** no product/test/fixture changes; no editing `NORTH_STAR.md`
  (`chief` is the single writer); no repo outside E1d's frozen list; no retry into
  a pass.
- **Files likely:** `ops/reports/qa/2026-W50-E2-additive-authority.md` (new),
  `ops/reports/qa/2026-W50-E2-additive-authority.json` (new).

---

## 8. Epic acceptance (what "E2 done" means)

1. `K of N` (N ≤ 3) unseen repos that failed manifest-only onboarding reach
   `FROZEN` with a recorded overlay, each with a bundle that `benchy verify`
   accepts offline, a `harness_tree_before == harness_tree_after` assertion, the
   overlay digest in the manifest, and a repair log.
2. A deliberately drifting harness scores a legitimate `FAIL`/`ERROR` and no
   repair is attempted for it.
3. No exclusion exists without class + reason + evidence; `SETUP_BUDGET` is an
   exclusion and never `MODEL_FAIL`; `HARNESS_TREE_MUTATED` voids rather than
   scores.
4. No harness prompt, agent loop, tool design, verifier, gold, or fixture was
   edited to make any repo pass. A diff that touches one is a failed review.
5. Every claim in the report is reproducible from the bundle alone.

## 9. Failure modes this spec exists to prevent

| Failure | Guard |
|---|---|
| the agent "fixes" a weak patch by editing the repo | §1.2 rule 3 zone confinement (no write path reaches the repo); §2.2 R10 → STRUCTURAL |
| an overlay silently becomes a fork of the harness | three disjoint zones, Dockerfile destination lint, 32 files / 1 MiB / text-only, trial-time tree assertion |
| a different base image makes the run easier | §1.2 rule 10, `overlay.base_image_mismatch` |
| an overlay run is compared with a clean run | digest ∈ `manifest_id` ⇒ different comparability key |
| a sub-floor ceiling is reported as a model failure | §2.2 R04/R05 + E1c2's exclusion, regression test |
| an LLM decides a bucket to get a repo to freeze | §2.1 table lookup; no rule id ⇒ no repair |
| a repair loop runs forever | §3.1 constants, §3.3 stop point, gate-run count asserted |
| an overlay run is quietly excluded to protect a rate | §4 item 4: no overlay-based exclusion |
| the tree assertion is written in prose and never computed | §1.4 capture points + `HARNESS_TREE_MUTATED` + bundle fields |

## 10. Appendix — code map at `06d5440`

Line numbers are frozen at this base commit. `origin/master` advances; if a
number no longer lands on the symbol, **search by symbol name** — the symbol and
its behaviour are the contract, the number is a convenience.

| Surface | Where |
|---|---|
| `ALLOWED_TOOLS` / `DENIED_TOOLS` | `benchy/onboarding/agent.py:46,60` |
| `_guard` (tool policy) | `benchy/onboarding/agent.py:512` |
| `ProbeTools` / `_confine` | `benchy/onboarding/agent.py:284,292-297` |
| `AgentSpec.probe_root` / proposal dir | `benchy/onboarding/agent.py:442-444` |
| assistant tree assertion (precedent) | `benchy/onboarding/agent.py:1375` |
| `REQUIRED_GATES` (nine) | `benchy/onboarding/gates.py:28` |
| `no_task_mutation` gate | `benchy/onboarding/gates.py:300-309` |
| manifest `metadata` assembly | `benchy/onboarding/scanner.py:626` |
| manifest identity (`metadata` hashed in) | `evalops/contracts/harness.py:551-567` |
| `Capabilities` (rejects unknown keys) | `evalops/contracts/harness.py:303-341` |
| `FailureClass` / `EXCLUDABLE_FAILURES` / `FAILURE_COUNTS_AGAINST_MODEL` | `benchy/states.py:100,212,229` |
| `hash_tree` + `DEFAULT_EXCLUDES` | `evalops/core/hashing.py:22,68` |
| `snapshot_tree` / `build_fsdiff` | `benchy/execution/base.py:91,107` |
| `LocalGroup.tree_hash` | `benchy/execution/base.py:422` |
| `DockerGroup.tree_hash` → provider | `benchy/execution/factory.py:158`, `evalops/exec/local_docker.py:424` |
| trial `env_digest` + `sandbox.ready` | `benchy/executor.py:441-448` |
| harness image identity / Dockerfile / context | `benchy/execution/harness_image.py:494,541,575,713` |
| bundle export + `verify_bundle` | `benchy/report.py:1032,1229` |
| compare keys | `evalops/report/compare.py:230` |
