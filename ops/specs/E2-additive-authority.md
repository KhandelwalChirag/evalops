# E2 — Additive overlay authority + repair-first

**Status:** FROZEN · v1.4 · 2026-12-09
**Owner:** `lead` · Epic: `t_d2d0c79b` · Spec card: `t_085693e8`
**Code base for every line reference in this document:** `06d5440` (`origin/master`, 2026-12-05)

This document is the contract for E2. It closes every question a worker would
otherwise improvise on. If a worker needs a decision that is not written here,
the card is blocked with the missing decision named — the worker does not choose.

**Change log — v1.3 → v1.4** (2026-12-09, card `t_de335403`, PR #163, `lead`;
the version bump and this entry answer `qa`'s change request on head `d862621` —
docs plus one bounded code + test change, §1.5 only). v1.3 left one case silent:
what a **present** `overlay/Dockerfile` with **zero `RUN`s** means for the install
slot. §1.5 now decides it as **arm (a)**: the install slot is the overlay's iff
the overlay carries a `Dockerfile` file. An absent `Dockerfile`
(launch-config-only overlay, `runtime/**` only) keeps the generated install
`RUN`; a present `Dockerfile` with no `RUN` (rule 10's `FROM` alone) leaves the
slot **empty**, even though the overlay names no package. The rule keys on the
file's presence, never on whether a `RUN` survived validation, so the composed
recipe stays a pure function of the overlay bytes and a repair that deletes its
last `RUN` cannot silently fall back to the manifest's install layer. The splice
previously keyed on `if overlay_runs:`, which could not distinguish "no
`Dockerfile`" from "`Dockerfile` with no `RUN`"; `overlay_run_instructions` now
returns `None` for an absent `Dockerfile` and `[]` for a present one with no
`RUN`, and `render_harness_dockerfile` omits the generated install `RUN`
whenever `overlay_runs is not None` (the default stays `None`, so the no-overlay
golden is byte-identical). One new test row drives a FROM-only overlay through
`prepare_harness_image` and asserts the recipe is the runtime lines only — RED at
`36f2393`, green at `d862621` — and the no-Dockerfile row now asserts the `None`
sentinel. Rules 10–12, the twelve codes, the four-card cut and every other
§1/§2/§3 decision are unchanged; the §1.5 paragraph is the only text added.

**Change log — v1.2 → v1.3** (2026-12-09, card `t_f89fc34d`, PR #161, `lead` +
`qa` sign-off; docs only — no code, no test, no fixture, no ops script). One
defect, found by `lead` on the round-2 execution review of E2a and reproduced
with a direct probe of `benchy/onboarding/overlay.py`
at head `59d9f2d`: **rule 12 constrained only a `RUN`'s leading tokens, so any
shell chain after an allowlisted prefix was expressible** — `RUN pip install foo
&& cp /evil /opt/benchy-harness/x`, `RUN apt-get update && curl … | sh`, and a
continuation that re-entered with `&&` were all accepted. Rule 12 now decides the
**payload**: after the allowlisted leading tokens, a `RUN` must be one
package-manager command, and every shell metacharacter, substitution,
redirection and line continuation is refused (§1.2). That closes the shell
equivalent of the `COPY` vector, so rule 11's build-time write cannot be
re-expressed as `RUN pip install … && cp …`, and rule 12's rationale and
residual 2 no longer claim more than the rule enforces. Rules 10 and 11, the
twelve codes, the four-card cut and every other §1/§2/§3 decision are unchanged;
§7 E2a's rule-12 arm gains one cross-reference sentence naming the new refusal
rows, and its stale "draft PR #112 must not merge" note is corrected (#112
merged as `c89340a`). Everything else in v1.2 is preserved verbatim, so this
delta reviews as one rule.

**Change log — v1.1 → v1.2** (2026-12-09, card `t_a02eac2e`, PR #109, `lead`
sign-off; docs only — no code, no test, no fixture, no ops script). Closes the
three defects and six nits on `[bot:qa]`'s CHANGES REQUESTED review of v1.1; all
of them are local, none changes a decision. (`D1`–`D3` below are the *review's*
defect ids — not this document's §1/§2/§3 epic decisions, which share the letters —
and every in-body reference is written `qa D1`/`qa D2` for that reason.)
**qa D1** §1.4 surface 1 calls
`group.tree_hash("/opt/benchy-harness")` on **both** drivers, and the v1 relative
form is named and forbidden in the text — `map_path` sends a relative path to the
workspace, not the harness tree, where `tree_hash` raises `FileNotFoundError`, so
a literal E2b would die at the `READY` capture. **qa D2** Leg A's baseline is the
same manifest's derived harness image **without** the overlay (§1.5's identity
minus `overlay_digest`, cached per `(base_image_id, harness_content_hash)`), not
the plain `probe.base_image`: the trial image is base **+ harness install**
(`factory.py:536-537`), so a plain-base baseline would charge the harness install's
own `purelib` writes to the overlay and exclude every trial of that harness,
including trials with no overlay. A harness install writing into `purelib` is
therefore explicitly **not** an overlay mutation, and §7 E2b's clean-harness case
must show an **empty** `auto_import` diff against that baseline. **qa D3** §2.3 and
§10 cite card `t_f7d43b5d` + commit `2f30b01` (PR #121) as the source of
`HandoffVerdict` — PR #108 is closed unmerged — and §7 E2c gains the **E1b** edge,
marked documentary because the code is already on `master`. **Nits 1–6:** the
overlay tar is stated to be packed deterministically (§1.3); R2b's exclusion cost
(`__editable__*.pth`, `distutils-precedence.pth`) is stated as a third residual
(§1.2); **rule 11 is evaluated before rule 12** (§1.2, and §7 E2a's assertion rows
use the order to name the expected code); Leg A is Docker-only, the process driver
records Leg B only with a per-host venv cache, and an image with no `python` on
`PATH` records `not_applicable` (§1.4); `benchy/execution/harness_image.py` is
added to E2a's "files likely" so one card owns the build-time splice (§7); and
§1.3's block is labelled JSONC. §7 E2a's acceptance also now covers the **full
rule-12 arm** (allowlist accept/refuse, the `COPY → site-packages` refusal, and the
`ENV`/`ARG`/`USER`/`WORKDIR`/`CMD`/`ENTRYPOINT` refusals), because draft PR #112
implements rules 10 and 11 only. The four-card cut, the twelve refusal rules, the
six §3.1 bounds and every §4/§5/§6/§8/§9 claim are unchanged from v1.1.

**Change log — v1 → v1.1** (2026-12-08, card `t_e98dac47`, PR #109, `lead`
sign-off; docs only, no code, no test, no ops script). Three defects and four
nits from `[bot:qa]`'s review of v1: **R1** `metadata.overlay.rule_ids` is
deleted (§1.3) — rule ids are history and identity must stay a function of
overlay bytes + base image, so they live only in `overlay-repair-log.json`
(§3.4) and `classification` (§2.3); **R2** the write channel's residual reach is
closed on **both** sides — new rule 12 (§1.2) refuses every instruction outside
`FROM <base_image>` + a package-manager-allowlisted `RUN`, and §1.4 asserts a
second surface, the **interpreter**, under the same `HARNESS_TREE_MUTATED`
exclusion, with a build-time auto-import leg (R2b, §1.4) because a legal
`RUN pip install` can also drop an import-time hook; §1.5 was made precise about
what the overlay recipe replaces, and §5/§7/§8/§9 carry the second surface and
the new rule id forward; **R3** `HandoffVerdict` (§2.3) and
`comparison.not_comparable_reason` / `sealed.comparability_key` (§4 item 7, §10)
are attributed to E1b (`t_f7d43b5d`, PR #108 — the code landed as `2f30b01`,
PR #121; see v1.2) and E1c1 (`t_39c5c768`, PR #110)
and marked *not on the base* instead of being cited as `06d5440` facts; **N1**
rule 5 cites the filename sets that actually exist
(`benchy/execution/base.py:159-161`, `benchy/onboarding/agent.py:316`) and says
the spec's set is a stricter superset; **N2** §0 maps `SETUP_BUDGET` and `INFRA`
onto the three dispositions so "and nothing else" is literally true; **N3** §6
eligibility reads E1d's `detail` only; and the `proposal/` creation point is
corrected to `agent.py:383-386`. No decision outside R1–R3 changed; nothing in
§7's four-card cut moved except the rule id and the second surface now named in
E2a/E2b/E2c.

**Change control.** After freeze, any change to a decision in this document
needs a new version (`v1.1`, `v2`, …) and `lead` sign-off in the spec's card
(this re-push is the first exercise of it). A card body may narrow a decision
but never silently widen one.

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

`SETUP_BUDGET` and `INFRA` in §2.2's rule table are **codes inside these three,
not a fourth disposition**: a ceiling below the harness's own floor is a setup
failure the agent may not repair (raising a floor is the harness's decision, so
it exits as an exclusion — §3.3 stop 2), and `INFRA` is not a disposition of the
repo at all — the product did not get a fair attempt, so it is neither a fix nor
a result (§2.3).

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
    (`benchy/onboarding/agent.py:442`), whose sibling `proposal/` is handed to
    `ProbeTools` at `benchy/onboarding/agent.py:444` and created **lazily** on
    the first write into it (`agent.py:383-386`, the `git_clone` destination
    parent). This is the established convention: do not invent a new base
    directory, and do not assume `proposal/` exists before the first tool call.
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
  Dockerfile        # the build recipe; used INSTEAD of the generated install RUN
  context/**        # reserved build-context files — see the note below
  runtime/**        # read-only mount at /opt/benchy-overlay (shims, launch config)
```

Zones exist because the commonest overlay is a generated `Dockerfile` for a repo
that already ships one. A build recipe is not a file in the harness tree, so it
cannot "shadow" anything: zones are disjoint from `harness_dir` and from
`/workspace` by construction.

`context/**` is **reserved in v1**: rule 12 (§1.2) refuses every `COPY`/`ADD`, so
no overlay instruction can import a context file into the image. The zone is kept
rather than removed so that a v2 permitting a destination-restricted `COPY` needs
no new write zone; writing there is legal, is recorded in the overlay digest, and
has **no effect on the image**. `runtime/**` is unaffected — it arrives by
read-only mount, not by `COPY` (§1.5).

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
| 5 | file name on the secret **filename** sets that already exist at the base — `write_harness`'s copy ignore list (`benchy/execution/base.py:159-161`: `.env`, `.env.*`, `*.pem`, `*.key`, `id_rsa*`, `.aws`, `.ssh`) and the probe's read guard (`benchy/onboarding/agent.py:316`: `.env*`, `.pem/.key/.p12/.pfx`, `id_rsa*`) — plus this spec's stricter superset (`*secret*`, `.npmrc`, `.pypirc`, `.netrc`, credential helpers). The bundle scan `_secret_scan` (`benchy/report.py:1354`) is *content*-based (configured endpoint key values + an `sk-…`/`AKIA…` regex) and is **not** the authority for this row | `overlay.secret_path` |
| 6 | non-UTF-8 content, or content containing a NUL byte (v1 is text-only; binary stays unsupported) | `overlay.binary` |
| 7 | per-file > 200 KiB, tree > 1 MiB, > 32 files, path depth > 4 | `overlay.too_large` |
| 8 | symlink target creation (`fs.write` never creates symlinks) | `overlay.symlink` |
| 9 | any write when the repair budget is exhausted (§3) | `overlay.budget_exhausted` |
| 10 | `Dockerfile` whose first instruction is not exactly `FROM <manifest.metadata.probe.base_image>` | `overlay.base_image_mismatch` |
| 11 | `Dockerfile` containing a `COPY`/`ADD` whose destination is under the harness dir (`/opt/benchy-harness`), the task workdir (`/workspace`), or `/tests` | `overlay.dockerfile_destination_denied` |
| 12 | `Dockerfile` containing any instruction outside the package-manager allowlist. After the single `FROM <manifest.metadata.probe.base_image>` (rule 10), the only permitted instruction is a `RUN` whose payload is **one package-manager command**: its leading tokens must be one of `pip`, `pip3`, `python -m pip`, `npm`, `npx`, `apt-get`, `apk`, `uv`, `go`, `cargo`, `bundle`, and the rest of the payload must contain no shell chaining or expansion — `&` (so `&&` and a trailing `&`), `\|` (so `\|\|` and a pipe), `;`, `>` (so `>>`), `<`, a backtick, `$` (so `$(` and `${`), a newline, or a `\` line continuation. Exec/JSON form (`RUN ["pip","install","x"]`) is legal only when its argv begins with one of those allowlisted sequences and no element contains a metacharacter (exec form runs no shell; the check is defence in depth). `COPY`, `ADD`, `ENV`, `ARG`, `USER`, `WORKDIR`, `CMD`, `ENTRYPOINT`, any other instruction, a `RUN` whose leading tokens are not on the list, and an allowlisted `RUN` whose payload chains, redirects, substitutes or continues a line are refused | `overlay.dockerfile_instruction_denied` |

**Evaluation order — rule 11 before rule 12.** The twelve checks run in numeric
order, which makes the exception *code* for a submitted recipe decidable: a
`COPY`/`ADD` whose destination is `/opt/benchy-harness`, `/workspace` or `/tests`
is `overlay.dockerfile_destination_denied` (**rule 11**, evaluated first), and
every other instruction outside the allowlist — including a `COPY`/`ADD` to any
*other* destination — is `overlay.dockerfile_instruction_denied` (**rule 12**).
Rule 12 is the wider refusal and rule 11 the narrower one; the narrower one is
reported first so the error names the most specific defect. No ordering is
reachable from a *legal* overlay (an overlay that passes has neither), so the
order only decides which of two refusals an illegal one gets — which is why §7
E2a asserts the code, not just the refusal. An allowlisted `RUN` whose *payload*
chains, redirects, substitutes or continues a line is also
`overlay.dockerfile_instruction_denied` (rule 12's payload rule, next
paragraph); the order never decides between two rule-12 shapes.

Rules 3, 10, 11 and 12 are the four that keep the object under test still:

- **Rule 3** makes additivity structural instead of a name comparison: `fs.write`
  has three destinations, all disjoint from the harness tree, so no overlay path
  can ever shadow a harness file. An agent that wants to rewrite one of the repo's
  own files has no tool that can, and the classifier returns
  `STRUCTURAL_UNSUPPORTED` (§2) for that request.
- **Rule 10** stops an overlay from silently swapping the environment for an
  easier one. A different base image is a different measurement.
- **Rule 11** is the decidable *destination* check for a `COPY`/`ADD` into the
  harness tree, the task workdir or `/tests`. It is evaluated **before** rule 12
  (see the order note above), so it is the code a submitted recipe receives for
  those destinations even though rule 12 would refuse them too; it never fires
  from a *legal* overlay, and it stays as the first line of defence on the
  composed recipe and as the rule a v2 that permits a restricted copy would have
  to keep.
- **Rule 12** closes the vector v1 left open, at the *instruction* **and
  payload** level. An overlay could legally ship an allowed `RUN pip install …`
  (R01's whole use case) and equally `COPY context/sitecustomize.py
  /usr/local/lib/python3.x/site-packages/`, `RUN printf … >
  /usr/local/bin/python3`, or — the v1.2 hole — `RUN pip install foo && cp /evil
  /opt/benchy-harness/x`, which starts with an allowlisted prefix and does
  anything after it. An import-time hook is loaded by the verifier's own
  `python`, can print the expected output and exit 0, and touches neither the
  harness tree nor any destination rule 11 denies — the agent would have edited
  its way to a pass (AGENTS.md §Trust 1). With v1.3 the reachable instruction
  set is exactly `FROM <base_image>` + one package-manager command per `RUN`,
  which is the overlay's real use case: the `COPY` *instruction* and the shell
  *chain* are both unexpressible, not merely detected.

**The `RUN` payload, not just its prefix (v1.3).** Rule 12 decides the **logical**
payload — the text after the continuation join, which is exactly what the builder
executes — in two required steps. (a) A `RUN` line in the raw file may not end in
`\`: a line continuation is refused outright, so a payload cannot be split across
lines and no parse differential can exist between this lint and the builder. (b)
The joined payload may not contain `&` (so `&&` and a trailing `&`), `|` (so `||`
and a pipe), `;`, `>` (so `>>`), `<`, a backtick, `$` (so `$(` and `${`) or a
newline (after the join a newline can only come from a continuation, already
refused in (a)). This is the metacharacter rule `ProbeTools.shell` already applies
to the probe's own shell tool (`benchy/onboarding/agent.py:352-353` at
`06d5440`: `>`,
`<`, `|`, `;`, `&&`, `||`, `$(`, backtick, newline), closed over its families and
extended to `${`, a bare `&` and the continuation, so the two channels agree
instead of one being looser than the other. Exec/JSON form (`RUN
["pip","install","x"]`) is legal only when every element is part of the one
allowlisted command and no element contains a metacharacter; exec form runs no
shell, so there the check is defence in depth rather than the only barrier. The
accepted forms stay exactly the overlay's real use case — `RUN pip install -e .`
and `RUN apt-get update` are the two that must not regress. A refusal here reuses
rule 12's code, `overlay.dockerfile_instruction_denied`; **no code was added**.

Three residuals are stated rather than papered over, because pretending a lint is
total is how a trust claim rots:

1. A package manager is arbitrary code. Rule 12 constrains the *channel*, not
   every effect of an install: a wheel may carry a `sitecustomize.py`, a
   `usercustomize.py` or a `.pth`, which the interpreter imports without being
   asked. Rule 12 cannot decide that; §1.4's **build-time interpreter leg**
   (§1.4) does, by comparing the auto-import files against the overlay-free
   baseline image — *not* the plain base image, see qa D2 in §1.4.
2. An allowed `RUN` can drive the container's own tooling, and the agent under
   test still has whatever shell the harness gives it *during* the trial. At
   build time, one allowlisted install is still **arbitrary code**: a wheel's
   own installer can write anywhere the build can, *including*
   `/opt/benchy-harness` and the interpreter's `purelib`, and E2b's bracket
   starts *after* the build, so such a write is inside its `before` snapshot.
   v1.3 does not claim otherwise, and v1.2 was wrong to say an allowed `RUN` "is
   not a way to reach the harness tree": that reach is real. What v1.3 changes is
   that it can no longer be *hand-written beside* the install — chaining,
   redirection, substitution and continuation are unexpressible (§1.2), so the
   only remaining build-time path is the package's own install script. That path
   is **setup, not a mutation**: it is inside the frozen overlay digest, it is
   reviewable offline from the stored tar, and Leg A (§1.4) still compares the
   auto-import set against the overlay-free baseline. Leg A compares only
   `sitecustomize.py`, `usercustomize.py` and `*.pth` under `purelib` — not the
   interpreter binary and not the rest of the image — so a wheel that rewrites
   `/usr/local/bin/python3` at install time is a fact in the frozen tar an
   offline reviewer must read, not a check any leg performs; state that rather
   than letting Leg A stand in for it. Everything that happens *during* a trial
   is caught by §1.4's bracket, now over **two** surfaces — the harness tree and
   the interpreter.
3. **R2b's cost is an exclusion, and fail-closed is the chosen direction.** Leg A
   compares the auto-import set, so a *legitimate* overlay `RUN` that installs
   the repo editable (`pip install -e .`) writes `__editable__*.pth`, and a
   setuptools upgrade in the same layer writes `distutils-precedence.pth`. Both
   land under `purelib` and both are executed by the verifier's own interpreter
   without being asked, so Leg A excludes the trial. That is a real cost and it is
   stated, not papered over: such a repo does not reach `FROZEN` until the overlay
   stops producing those files, and `changed_paths` names them, so the repair is
   an offline-reviewable fact rather than a guess.

So §1.4, not the lint, remains the real enforcement — and it now covers the
surface the lint cannot.

The agent may not self-declare the overlay digest. At `manifest.propose` time the
runtime **recomputes** `hash_tree(overlay_root)` and overwrites any
agent-supplied value; a mismatch between a supplied and the computed digest is a
`ToolPolicyError` (`overlay.digest_mismatch`), because a declared digest the
runtime cannot reproduce is a fabricated claim.

### 1.3 Overlay digest bound into manifest identity

The overlay digest is recorded in `manifest["metadata"]["overlay"]`
(`benchy/onboarding/scanner.py:626` already builds `metadata`; follow the
`metadata.probe` / `metadata.smoke` pattern):

JSONC — the `//` comments are exposition only; the value stored in the manifest
is plain JSON and carries no comments:

```jsonc
"overlay": {
  "schema_version": 1,
  "digest": "<64 hex>",              // hash_tree(overlay_root), DEFAULT_EXCLUDES
  "artifact_sha256": "<64 hex>",     // sha256 of the stored overlay tar
  "base_image": "<image ref>",       // must equal metadata.probe.base_image
  "file_count": 3,
  "bytes": 4211
}
```

The tar is **packed deterministically** — entries sorted by path, with `mtime`,
`uid` and `gid` normalised before it is written — because `artifact_sha256` is the
sha256 of the tar *bytes* (`ArtifactStore.put_bytes` hashes whatever it is handed)
and without a fixed packer the same overlay tree would produce different bytes on
two machines, so `artifact_sha256` would not support the promise below.
`digest` needs no such care: `hash_tree` already drops mtime and permissions
(`evalops/core/hashing.py:68-72`).

`metadata` is part of `HarnessManifest.identity_payload()`
(`evalops/contracts/harness.py:551-567`), so **the overlay digest changes
`content_hash` and therefore `manifest_id`**. That is the point: a run with an
overlay is a different setup identity from the same repo without one, and the
comparability key (§4 item 7) cannot silently mix them.

Deliberate exclusion: the repair log, the attempt count, the **rule ids** and the
rest of the rule history are **not** in `metadata.overlay` — rule ids live only in
`overlay-repair-log.json` (§3.4) and in `classification` (§2.3). Two runs that
reach the same final overlay by different paths must produce the same
`manifest_id` (otherwise image caching and comparability break): a run that
matched R02 then R01 and a run that matched R01 then R02 can end with
byte-identical overlay content, so identity is a function of the overlay bytes and
the base image, and nothing else. History lives in evidence, not in identity.

### 1.4 The byte-identical assertion — two surfaces

This is a test, not a sentence in a report. Two surfaces — the **harness tree**
(v1) and the **interpreter** (v1.1, R2/R2b) — one comparison each, one failure
class for both.

#### Surface 1 — the harness tree

- Primitive: a new `harness_tree_hash(group)` in `benchy/execution/base.py` +
  `benchy/execution/factory.py`. Both drivers take the **same** call —
  `group.tree_hash("/opt/benchy-harness")` (qa D1):
  - Docker: `DockerGroup.tree_hash("/opt/benchy-harness")` reaches the provider's
    container-path hash (`benchy/execution/factory.py:158` →
    `evalops/exec/local_docker.py:424`).
  - Process: `LocalGroup.map_path` resolves that exact string to `<root>/harness`
    (`benchy/execution/base.py:262`; `self.harness_dir = root / "harness"` at
    `:213`), and `LocalGroup.tree_hash(path)` hashes the mapped path (`:422`). It
    is the call the gates already make (`benchy/onboarding/gates.py:426`; `:422`
    reaches the same tree through `group.harness_dir`), so one expression covers
    both drivers. `group.harness_dir` is the equivalent fallback — it is set on
    both (`base.py:213`, `factory.py:70`).
  - **Never `group.tree_hash("harness")`** (v1's text, and the reason this line is
    spelled out): `map_path` sends a *relative* path to the **workspace**, not the
    harness tree, so that form hashes `<workspace>/harness` and raises
    `FileNotFoundError` when it is not there — an infra death at the `READY`
    capture on every process-driver trial, not a measurement. The path is absolute
    for that reason; do not "simplify" it back.
- The bracket starts **after** the harness image is built and installed (the build
  is setup), at `TrialState.READY`. Before: in `benchy/executor.py` at the point
  that already captures `env_digest = agent_group.tree_hash()` and emits
  `sandbox.ready` (`benchy/executor.py:441-448`) — capture `harness_tree_before`
  there and store it on the trial. After: at the transition into collecting,
  before verification. Both digests therefore describe the same post-build tree.
- Compare with `hash_tree`'s `DEFAULT_EXCLUDES` (`evalops/core/hashing.py:22`),
  so interpreter caches (`__pycache__`, `.pytest_cache`, `node_modules`, `.venv`)
  do not produce false positives.

#### Surface 2 — the interpreter

Rule 12 (§1.2) constrains what an overlay may *say*; this surface is what catches
what it may *do*. It has two legs. Both are required wherever the driver can run
them; **Leg A is Docker-only** (below, and see the driver split), and on no driver
may a leg that can run be dropped, thinned, or made opt-in.

**Leg A — build-time, the auto-import set (new in v1.1, baseline corrected in
v1.2). Docker-only** — it needs a container of a base image, which the process
driver does not have. After the harness image is built and before
`TrialState.READY`, the runtime compares the interpreter's **auto-import files** —
every `sitecustomize.py`, `usercustomize.py` and `*.pth` under the interpreter's
`purelib` — against the same set captured from **the same manifest's derived
harness image without the overlay**: the image whose `harness_image_identity` /
`harness_image_tag` (§1.5) are computed exactly as they are today, i.e. **minus
`overlay_digest`**, cached under the identity/tag `prepare_harness_image` already
derives for `(base_image_id, harness_content_hash)`
(`benchy/execution/harness_image.py:575`). The evidence key
`auto_import.base_image` names **that baseline's** id/tag — not
`metadata.probe.base_image`.

Why that baseline and not the plain base image (**qa D2**, and do not revert it): the
trial image is base **+ the harness install**, because `factory.py:536-537`
replaces the base image with `prepared.tag` when `prepared.preinstalled`. Against
the *plain* base, every file the harness install legitimately wrote into `purelib`
is charged to the *overlay*: `HARNESS_TREE_MUTATED`, `surface: "interpreter"`,
`leg: "auto_import"`, trial excluded — for every trial of that harness,
**including trials with no overlay at all**, since this section is not conditioned
on one. That is a false exclusion, and it would break §5/§8's clean auto-import
requirement on the clean path itself. Against the overlay-free derived image a
harness install writing into `purelib` is therefore **not** an overlay mutation,
and §7 E2b's clean-harness case must show an **empty** diff against this baseline
(nothing added, changed or removed).

A file that is **added, changed or removed against that baseline** is a mismatch:
`HARNESS_TREE_MUTATED`, `surface: "interpreter"`, `leg: "auto_import"`, with
`changed_paths`. Rationale, stated so nobody re-litigates it: a legal
`RUN pip install …` *must* be allowed to add packages — that is R01's whole use
case — but only these files are executed without the harness naming them, so this
check is exactly the size of the build-time mechanism and no larger. It is what
closes a wheel that carries a `sitecustomize.py`, and its stated cost is §1.2's
third residual.

**Leg B — trial-time, the tree bracket.** Same two capture points as surface 1:
`interpreter_tree_before` at `READY`, `interpreter_tree_after` at the transition
into collecting. Each capture is one digest over three roots, resolved **inside**
the trial environment by running one `python -c` through the group (the same
`docker exec` seam `get_text` uses, so Docker hashes the image and the process
driver hashes its venv with the same code):

- `site_packages` — `sysconfig.get_paths()["purelib"]`;
- `python` — the real path of `sys.executable`, **content sha256 only** (mode and
  mtime are not a mutation of the object under test);
- `bin` — `Path(sys.executable).parent` (`/usr/local/bin` in the image, the venv's
  `bin/` in the process driver).

Sub-hashes come from `hash_tree` with `DEFAULT_EXCLUDES`; a root that does not
exist is recorded as `"absent"` rather than raising, because the two drivers place
the interpreter differently. Mismatch on any root is the same failure class and the
same exclusion as surface 1, with `changed_paths` from
`build_fsdiff(snapshot_tree(before), snapshot_tree(after))` limited to 50 entries.

False-positive control, because this surface hashes thousands of files: importing
a module writes `__pycache__/*.pyc`, which `DEFAULT_EXCLUDES` drops. Today
`DockerGroup.tree_hash` excludes only `.git` and `*.pyc`; E2b extends that
predicate to the same `DEFAULT_EXCLUDES` set so `__pycache__` cannot red a clean
trial on either surface. On Docker the capture is one `python -c` plus three tree
hashes; if E2b measures it as too expensive it may be **cached per (image id,
trial)** — it may not be dropped, thinned to one leg, or made opt-in.

**Which legs run on which driver (the other half of qa D1), and the cache that is
allowed.** Leg A is **Docker-only**: the process driver has no base-image
container to enumerate a baseline from, so it records
`auto_import = {"status": "not_applicable", "reason":
"no_base_image_container"}` and runs **Leg B only**, over the venv it actually
uses. That venv is the shared repo `.venv`
(`.venv/lib/python3.12/site-packages` — measured on the dev host 2026-12-09:
**1,551 files / 29 MB**), it is mutable by any other agent's `pip install`, and
there is no image id to key a cache on. So on this driver a **per-host cache** is
allowed: it stores `{path: (size, mtime_ns, sha256)}` per root, and a capture
re-stats every path, reusing a cached sha256 only where `(size, mtime_ns)` still
match and re-hashing the rest. The walk stays complete, so an added or removed
path is still seen; the cost falls to a stat walk per capture. Nothing thinner is
allowed: the `before` capture is never reused across trials, and no root is
dropped from the bracket.

**An image whose interpreter is not Python.** Leg B resolves its three roots
through `python -c`; on an npm/bundle image with no `python` on `PATH` there is no
such interpreter to bracket, so both legs record `{"status": "not_applicable",
"reason": "no_python_on_path"}` and `integrity.interpreter_tree` is still written,
with `identical: true` — there is nothing to compare, and §4 item 3's presence
check must still pass — leaving surface 1 as that trial's protection. The
node/bundle analogue (`NODE_OPTIONS`, `--require` preloads, a mutated global
`node_modules`) is **not** covered in v1.2: that gap is named here, as a decision
on the record, not left as a silent hole.

**What is legal at trial time.** A trial-time install into the interpreter —
`pip install`, `npm i -g`, a write into `site-packages`, a replaced `python` — is a
**setup defect**, not a legal trial-time action: it belongs in an overlay `RUN`
(which rule 12 permits and which happens *before* the bracket, so it becomes part
of the frozen setup identity instead of part of the measurement). A trial that does
it anyway is `HARNESS_TREE_MUTATED` and excluded. This is the sentence that makes
§1.2's "the real enforcement" literally true, on both surfaces.

#### Shared failure, shared evidence

- Mismatch on **either** surface → `failure_class =
  FailureClass.HARNESS_TREE_MUTATED` (new, added to `FailureClass` and
  `EXCLUDABLE_FAILURES` in `benchy/states.py:100,212`), the trial is `excluded`,
  its verdict is `ERROR`, and the evidence names the surface:
  `{"surface", "leg", "harness_tree_before", "harness_tree_after",
  "interpreter_tree_before", "interpreter_tree_after", "overlay_digest",
  "harness_dir", "changed_paths": [...] }` — only the keys of the surface that
  fired are populated, `changed_paths` comes from
  `build_fsdiff(snapshot_tree(before), snapshot_tree(after))`
  (`benchy/execution/base.py:107`) limited to 50 entries.
- In the bundle, both surfaces are keys inside the existing `integrity` object
  (`benchy/report.py:646-671`), so nothing about the layout changes:
  `report.json["integrity"]["harness_tree"]` (as v1) and
  `report.json["integrity"]["interpreter_tree"]` =
  `{surface, site_packages, python, bin_dir, auto_import, interpreter_tree_before,
  interpreter_tree_after, identical, changed_paths}`, where `auto_import` is
  `{base_image, added, changed, removed}`. §4 item 3 requires both.
- `HARNESS_TREE_MUTATED` is **never** scored and **never** `MODEL_FAIL`. A moved
  object under test voids the measurement; it does not make the model wrong.

Existing precedent to extend rather than duplicate: the probe-time
`no_task_mutation` gate already compares `hash_tree(Path(source.local_path))` to
`source.tree_hash` (`benchy/onboarding/gates.py:300-309`), and the assistant path
already has `_assert_repo_unchanged` (`agent.py:1375`). E2's addition is the
*trial-time* assertion on the harness tree and on the interpreter; the gate-level
assertion stays as is (it protects the canonical clone, which the probe never
touches).

### 1.5 How the overlay is consumed

- Build context: `evalops` builds `context/Dockerfile` + `context/harness/`
  (`benchy/execution/harness_image.py:575 prepare_harness_image`, context write at
  `:713`). When an overlay exists:
  - `overlay/Dockerfile` is used **instead of the generated install `RUN`**, not
    instead of the whole recipe: rule 12 (§1.2) permits only `FROM <base_image>`
    and package-manager `RUN`s, so the runtime keeps everything an overlay may not
    say — `USER root`, the `ENV PIP_…` line, the `COPY harness /opt/benchy-harness`
    + `WORKDIR` pair when `install.needs_source` is set (`harness_image.py:551`),
    and the `_user_restore_lines` tail (`harness_image.py:108,571`) that hands the
    container back to the task image's exec user (`render_harness_dockerfile`,
    `harness_image.py:541`). An overlay therefore replaces the *install layer*; it
    cannot drop the harness from the image or escalate past the base image's user,
    and rule 12's promise (nothing but `FROM` + package `RUN` is expressible) holds
    for the whole composed recipe because the retained lines are runtime-authored,
    not agent-authored;
  - **The install slot is the overlay's iff the overlay carries a `Dockerfile`
    file.** No `Dockerfile` — an overlay that contributes launch config only
    (`runtime/**`) — keeps the generated install `RUN`, exactly as with no
    overlay at all. A present `Dockerfile` with zero `RUN`s (rule 10's `FROM`
    alone) makes the slot **empty**: the composed recipe is the runtime lines
    only and the generated install `RUN` is not emitted, even though the overlay
    names no package. The rule keys on the file's presence, never on whether any
    `RUN` survived validation, so the composed recipe is a pure function of the
    overlay bytes: a repair that deletes its last `RUN` cannot silently fall back
    to the manifest's install layer, which would run a recipe the overlay bytes
    do not describe and attribute the failure to `install` instead of to the
    overlay. `overlay_run_instructions` (`benchy/onboarding/overlay.py:409`)
    returns `None` for an absent `Dockerfile` and `[]` for a present one with no
    `RUN`; `render_harness_dockerfile` (`benchy/execution/harness_image.py:551`)
    reads only `None` as "use the generated install";
  - `overlay/context/**` is copied to `context/overlay/**` so the layout is ready
    for a v2 that permits a destination-restricted `COPY`; under rule 12 nothing
    in it reaches the image (§1.1);
  - `overlay/runtime/**` is mounted read-only at `/opt/benchy-overlay` and its
    path is exported as `BENCHY_OVERLAY_DIR` to the entrypoint. Launch-only config
    (env, headless flags, shims) is contributed as files there; the manifest's
    `entrypoint.command_template` is never edited in place — a shim is a new file.
- Cache key: `harness_image_identity` (`harness_image.py:494`) gains
  `overlay_digest`. Two overlays never share a cached image; the same overlay
  always hits the cache. **The identity without `overlay_digest` is Leg A's
  baseline** (§1.4, qa D2): it is today's `harness_image_tag` (`harness_image.py:522`)
  for the same `(base_image_id, harness_content_hash)`, so a harness install that
  writes into `purelib` is inside the baseline and never charged to the overlay.
- **Owner.** The splice above — the overlay `RUN`s taking the install
  slot in `render_harness_dockerfile`, and `overlay_digest` entering
  `harness_image_identity` / `harness_image_tag` — is **E2a's** code:
  `benchy/execution/harness_image.py` is in E2a's "files likely" (§7), so exactly
  one card owns build-time overlay semantics and no worker is left to invent the
  splice.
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

The verdict object is E1b's `HandoffVerdict` — card `t_f7d43b5d`, landed on
`master` as commit **`2f30b01` (PR #121)**, which supersedes PR #108 (closed
unmerged; its branch head `586549e` carries the identical `benchy/handoff_verdict.py`
— `git diff` between the two is empty). It is **not on the `06d5440` base**, so
read it from `master` at `benchy/handoff_verdict.py`: **there is no PR to open**,
and a worktree that predates `2f30b01` rebases rather than hunting for #108. Used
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
3. **Both tree assertions in the bundle** — each recorded twice, both inside
   existing evidence objects:
   - event `overlay.tree_asserted` in `events.jsonl` (already hashed into the
     bundle manifest), carrying `harness_tree_before`, `harness_tree_after`,
     `identical`, `overlay_digest` **plus, additively,**
     `interpreter_tree_before`, `interpreter_tree_after` and
     `interpreter_identical`;
   - `report.json["integrity"]["harness_tree"]` =
     `{harness_tree_before, harness_tree_after, identical, overlay_digest}` and
     `report.json["integrity"]["interpreter_tree"]` =
     `{surface, site_packages, python, bin_dir, auto_import,
     interpreter_tree_before, interpreter_tree_after, identical, changed_paths}`
     (§1.4). `auto_import` is the diff against the **overlay-free baseline image**,
     not `probe.base_image`: a clean trial shows `added`, `changed` and `removed`
     all empty, and `auto_import.base_image` names that baseline's id/tag (§1.4, qa D2).
   `verify_bundle` gains three additive consistency errors:
   `overlay_artifact_missing` (digest present, artifact absent),
   `overlay_digest_mismatch` (`integrity.harness_tree.overlay_digest` ≠
   `metadata.overlay.digest`), `harness_tree_assertion_missing`
   (`integrity.harness_tree` **or** `integrity.interpreter_tree` absent, or its
   `identical` is not `True`) when the manifest id carries an overlay. These are
   checks on fields that already exist in the evidence; the layout is unchanged.
4. **No exclusion because of the overlay.** An overlay run is scored like any
   other. Exclusions are exactly the E1c2 set plus `HARNESS_TREE_MUTATED`. A repo
   is never excluded, or excluded *less*, because an overlay was used — that
   would be gaming the denominator.
5. **`SETUP_BUDGET` stays an exclusion** per E1c2: class + reason + the six
   budget fields in evidence; not in the scored denominator; not `MODEL_FAIL`.
6. **Cost unchanged.** An overlay adds no model call. Any call an overlay build
   triggers is recorded with its own status; `UNKNOWN` is never `$0.00`.
7. **Comparability.** Reuse E1c1's `comparison.not_comparable_reason` and
   `sealed.comparability_key` — both added by E1c1 (`t_39c5c768`, PR #110) and
   **not on the `06d5440` base** (the base has `compare_runs` at
   `evalops/report/compare.py:230` but neither field); do not fork them. Different
   `overlay.digest` ⇒ not comparable, with the reason naming the digest difference.

---

## 5. D5 — What counts as the epic's proof

The proof is a **rate**, not three anecdotes:

- `reached_frozen_with_overlay = K` of `N` eligible repos, each with:
  a recorded overlay, `metadata.overlay.digest`, a
  `harness_tree_before == harness_tree_after` **and**
  `interpreter_tree_before == interpreter_tree_after` assertion (plus a clean
  build-time `auto_import` leg — an empty diff against the overlay-free baseline
  image, §1.4) in its bundle, a repair log, and
  `benchy verify: OK`.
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
   recorded `failing_gates[].name` + `detail` — **`detail` only**: no gate log
   exists for a repo E2 has not run yet, so do not block looking for one —
   `bucket == SETUP_FIXABLE` with `action == OVERLAY_WRITE`. Record the `rule_id`
   you matched.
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
trial-time assertions are two independent trust surfaces, each separately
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
  `/opt/benchy-harness` is refused with `overlay.dockerfile_destination_denied`
  (**rule 11 is evaluated before rule 12**, §1.2, so that row asserts the rule-11
  code even though rule 12 would also refuse it); the **rule-12 arm is asserted in
  full** — `COPY context/sitecustomize.py
  /usr/local/lib/python3.x/site-packages/`, `ADD` to any destination, a second
  `FROM`, and `ENV`/`ARG`/`USER`/`WORKDIR`/`CMD`/`ENTRYPOINT` are each refused
  with `overlay.dockerfile_instruction_denied`, as is a `RUN` whose leading tokens
  are **not** on the allowlist (`RUN printf … > /usr/local/bin/python3`,
  `RUN curl …`, `RUN python -c …`), and as is an allowlisted `RUN` whose payload
  chains, redirects, substitutes or continues a line (v1.3 §1.2: one refusal row
  per family, plus `RUN pip install -e .` and `RUN apt-get update` as the accept
  rows that must stay legal) — while `FROM <base_image>` +
  `RUN pip install <pkg>` and `RUN npm install -g <pkg>` are accepted. PR #112
  implemented rules 10–12 at the **leading-token** level and merged as `c89340a`
  (2026-12-09); the payload arm above is v1.3's addition (card `t_f89fc34d`), so
  that follow-up adds these rows to the same named test rather than reopening
  #112;
  (ii) a successful write produces `metadata.overlay.digest == hash_tree(overlay_root)`
  and a **different** `manifest_id` than the same manifest without the overlay, and
  `metadata.overlay` carries no `rule_ids` key (R1: identity is bytes + base image);
  (iii) a supplied-but-wrong digest is rejected with `overlay.digest_mismatch`.
- **Non-goals:** no classifier, no repair loop, no trial-time assertion and no
  interpreter leg (§1.4's two surfaces are E2b's — E2a owns rule 12 at write time
  and the build-time splice of the overlay recipe, not the measurement), no bundle
  change, no gate semantics, no LLM in any path.
- **Files likely:** `benchy/onboarding/agent.py` (tool sets, `_confine_overlay`,
  `ProbeTools.write`, `AgentSpec.overlay_root`), `benchy/onboarding/overlay.py`
  (new: limits, write, digest, deterministic tar), `benchy/onboarding/scanner.py`
  (`metadata.overlay`), `benchy/execution/harness_image.py` (the overlay `RUN`s
  spliced into `render_harness_dockerfile` in place of the install `RUN`, and
  `overlay_digest` entering `harness_image_identity`/`harness_image_tag` — §1.5's
  build-time splice belongs to this card, so exactly one card owns build-time
  overlay semantics), `tests/benchy/test_benchy_overlay.py` (new),
  `tests/benchy/test_benchy_onboarding_agent.py`.
- **Size note:** with the rule-12 arm and the `harness_image.py` splice this is the
  largest card in the cut and may exceed the ~400-changed-line bound. If it does,
  **`lead` splits E2a at the card level** before dispatch (write authority +
  digest / Dockerfile lint + image splice); the card is never dispatched oversized
  and the worker does not decide the split.

### E2b — `[E2b] Trial-time tree assertions: harness + interpreter, hash before/after, exclude on mutation, prove it offline in the bundle`

- **Trust-sensitive: `qa` sign-off in addition to `lead` review** (it is the
  assertion that licenses every overlay claim).
- Depends on E2a (a trial with an overlay needs the digest to assert against, and
  rule 12 is what leaves the interpreter bracket as the enforcement).
- **Acceptance test:** `test_harness_tree_byte_identical_after_trial_and_assertion_is_in_bundle`
  — run a trial through a fixture harness that writes a file inside
  `harness_dir`; assert `failure_class is HARNESS_TREE_MUTATED`, `surface ==
  "harness"`, the trial is excluded, verdict `ERROR`, `changed_paths` names the
  file, the run is not scored; then run a fixture harness that installs into the
  interpreter during the trial (a file under `purelib`, then a `python`-binary
  replacement) and assert the **same** exclusion with `surface == "interpreter"`
  and the changed path; then a build-time case (Docker driver — leg A is
  Docker-only, §1.4): an overlay `RUN` that drops an extra `sitecustomize.py` into
  `purelib` fails leg A with `leg == "auto_import"`, and
  `auto_import.base_image` names the **overlay-free baseline** of the same
  manifest (§1.4, qa D2); the same harness **without** the overlay must show an
  **empty** `auto_import` diff against that baseline — no `added`, `changed` or
  `removed` path — which is the case that proves a harness install's own `purelib`
  writes are not mistaken for an overlay mutation; then run the clean harness and
  assert
  `harness_tree_before == harness_tree_after`,
  `interpreter_tree_before == interpreter_tree_after`, `auto_import` clean, the
  event `overlay.tree_asserted` exists with both surface pairs,
  `report["integrity"]["harness_tree"]["identical"] is True`,
  `report["integrity"]["interpreter_tree"]["identical"] is True`, the overlay
  artifact is in the bundle, and `benchy verify` is `OK` offline.
- **Non-goals:** no classifier, no repair, no read-only mount, no write-time lint
  change (rule 12 is E2a's), no change to `no_task_mutation`, no verifier change.
- **Files likely:** `benchy/execution/base.py`, `benchy/execution/factory.py`
  (`harness_tree_hash`, `interpreter_tree_hash`), `evalops/exec/local_docker.py`
  (`tree_hash` exclusion predicate), `benchy/executor.py` (`:441` capture + collect
  compare, both surfaces), `benchy/states.py` (`HARNESS_TREE_MUTATED`,
  `EXCLUDABLE_FAILURES`), `benchy/report.py` (`integrity.harness_tree`,
  `integrity.interpreter_tree`, three `verify_bundle` errors),
  `tests/benchy/test_benchy_execution.py`, new
  `tests/benchy/test_benchy_overlay_evidence.py`.

### E2c — `[E2c] Three-bucket classifier as data + repair-first budget + honest verdict`

- **Trust-sensitive: `qa` sign-off in addition to `lead` review** (it decides
  what is excluded from the denominator).
- Depends on E2a (the write path it drives), `t_ecb81e6f` (the budget fields
  R04/R05 read), and **E1b (`t_f7d43b5d`)** — marked **documentary**: the additive
  `classification` block lands in `HandoffVerdict`, which is already on `master` via
  `2f30b01` (PR #121), so this edge records a dependency on code that exists and
  implies **no rebase** and no PR to open.
- **Acceptance tests:** `test_classifier_requires_a_rule_and_never_llm_judges`
  (an unmatched signature yields `UNCLASSIFIED` and zero repair attempts) and
  `test_repair_stops_at_budget_and_emits_unsupported_with_log`
  (attempts stop at exactly 3 gate runs, the log has 3 entries, the verdict is
  `UNSUPPORTED`/`REPAIR_EXHAUSTED` with the last failing gates). Plus the
  inherited regression `test_sub_floor_ceiling_is_setup_budget_not_model_fail`.
- **Non-goals:** no new gate, no new `ActionType`, no LLM in classification, no
  change to `FAILURE_COUNTS_AGAINST_MODEL`, no overlay-write rule beyond §1.2
  (rule 12 is E2a's) and no tree assertion (§1.4's two surfaces are E2b's);
  `HARNESS_TREE_MUTATED` is consumed unchanged as a non-repairable exclusion.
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
  `harness_tree_before == harness_tree_after`,
  `interpreter_tree_before == interpreter_tree_after` with a clean build-time
  `auto_import` leg, a repair log, and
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
   accepts offline, a `harness_tree_before == harness_tree_after` **and**
   `interpreter_tree_before == interpreter_tree_after` assertion with a clean
   build-time `auto_import` leg, the overlay digest in the manifest, and a repair
   log.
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
| an overlay silently becomes a fork of the harness | three disjoint zones, the rule 12 instruction allowlist, the rule 11 destination lint, 32 files / 1 MiB / text-only, both trial-time tree assertions |
| the agent edits its way to a pass through the interpreter (`sitecustomize.py`, a `.pth`, a replaced `python`) | §1.2 rule 12 refuses `COPY`/`ADD`/`ENV`; §1.4's interpreter surface adds a build-time auto-import check against the **overlay-free baseline image** (§1.4, qa D2) and a trial-time bracket → `HARNESS_TREE_MUTATED` |
| a different base image makes the run easier | §1.2 rule 10, `overlay.base_image_mismatch` |
| an overlay run is compared with a clean run | digest ∈ `manifest_id` ⇒ different comparability key |
| a sub-floor ceiling is reported as a model failure | §2.2 R04/R05 + E1c2's exclusion, regression test |
| an LLM decides a bucket to get a repo to freeze | §2.1 table lookup; no rule id ⇒ no repair |
| a repair loop runs forever | §3.1 constants, §3.3 stop point, gate-run count asserted |
| an overlay run is quietly excluded to protect a rate | §4 item 4: no overlay-based exclusion |
| the tree assertion is written in prose and never computed | §1.4's two surfaces, capture points on both, `HARNESS_TREE_MUTATED`, bundle fields |

## 10. Appendix — code map at `06d5440`

Line numbers are frozen at this base commit. `origin/master` advances; if a
number no longer lands on the symbol, **search by symbol name** — the symbol and
its behaviour are the contract, the number is a convenience. Two rows are
**not** on the base and are marked so: they arrive with the E1 card named in the
row, and v1 cited them as base facts (R3).

| Surface | Where |
|---|---|
| `ALLOWED_TOOLS` / `DENIED_TOOLS` | `benchy/onboarding/agent.py:46,60` |
| `_guard` (tool policy) | `benchy/onboarding/agent.py:512` |
| `ProbeTools` / `_confine` | `benchy/onboarding/agent.py:284,292-297` |
| `AgentSpec.probe_root` / proposal dir | `benchy/onboarding/agent.py:442,444` (root, `ProbeTools`); `:383-386` (lazy `proposal/` creation) |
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
| harness image identity / tag / Dockerfile / context | `benchy/execution/harness_image.py:494,522,541,575,713` |
| bundle export + `verify_bundle` | `benchy/report.py:1032,1229` |
| `compare_runs` | `evalops/report/compare.py:230` |
| `comparison.not_comparable_reason` / `sealed.comparability_key` | **not on `06d5440`** — added by E1c1 (`t_39c5c768`, PR #110); do not fork |
| `HandoffVerdict` | **not on `06d5440`** — on `master` since `2f30b01` (PR #121, card `t_f7d43b5d`; supersedes the closed #108) as `benchy/handoff_verdict.py`; the base has `benchy/handoff.py` (`HandoffService`, `:59`) |
