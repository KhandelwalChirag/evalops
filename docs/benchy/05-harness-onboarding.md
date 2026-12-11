# 05 — Harness onboarding

**Status:** normative design
**Owner:** engineering
**Depends on:** [04-agent-runtime.md](04-agent-runtime.md), [06-benchmarks-and-models.md](06-benchmarks-and-models.md)

The onboarding subsystem turns an arbitrary GitHub repository into a frozen,
gated `HarnessManifest` that Benchy can execute.

---

## 1. Goal

Given:

- a repo URL and exact commit,
- an optional benchmark-family hint,

produce:

- a `HarnessManifest` describing install, entrypoint, headless flags, model
  contract, artifacts, resources, and capabilities;
- a `HarnessGateReport` proving it works;
- a human-readable `OnboardingReport` with confidence, evidence, and unresolved
  questions.

The user should not need to write adapter code for the common case.

---

## 2. Non-goals

- Automating a GUI-only harness.
- Letting the agent author or modify benchmark tests/verifiers.
- Claiming support for a harness that failed its gates.
- Installing arbitrary software on the host. Everything happens in a probe
  sandbox.

---

## 3. Pipeline

```
repo URL + commit
  → clone in probe sandbox
  → deterministic inventory
  → agent exploration
  → draft HarnessManifest
  → gate run
      pass → freeze + register
      fail → agent repair loop (max 3)
  → human review (if low confidence or repeated failure)
  → frozen manifest
```

### 3.1 Clone

- Clone the exact commit; never a tag.
- Verify the commit is 40-hex and resolves to the expected tree.
- Record license and subdirectory.
- Store a repo tree hash as evidence.

### 3.2 Deterministic inventory

Before the LLM runs, a scanner collects:

- `README`, `AGENTS.md`, `CONTRIBUTING`, docs
- `package.json`, `pyproject.toml`, `setup.cfg`, `Cargo.toml`, `go.mod`
- lockfiles
- `Dockerfile`, `docker-compose.yml`
- CI workflows
- binary/console entrypoints
- test commands
- obvious headless flags in docs/help
- environment variable names in docs/config
- existing benchmark/eval references

This inventory is the agent's initial context and the fallback manifest source.

The harness family (which chooses the install command, the entrypoint template
and the probe image) is decided by **declared identity only** — a console
script / npm `bin`, a distribution / package name from the python or node
metadata the recipe can install, or the exact repository slug — and the manifest
records the signal that won under `metadata.detection`. Prose is not identity: a
README that says the project *drives* another agent, or a dependency on one, is
recorded in `metadata.detection.prose_hints` and never selects that agent's
recipe. A `Cargo.toml` bin or a go module is not identity either: no current
recipe can build that checkout, so a Rust crate whose binary happens to share a
product name stays generic rather than getting a source install it cannot
satisfy. A repo that declares no supported harness takes the generic path; two
declarations of equal strength, or an `exact-package` pin whose version the repo
does not declare for that package, fail closed as `UNSUPPORTED` with the
conflict named.

A generic recipe names only an executable its install step provides: the
console script `pip install .` writes for a python package, or a checked-in npm
`bin` script run through `node`. `npm install` installs dependencies but never
links the package's own bin onto `PATH`, so the declared bin *name* alone is not
a command. A bin whose target is absent from the checkout is build output, and
it is accepted only when `package.json` declares one of the named build scripts
(`build`, `bundle`, `compile`) — preferring one whose name matches the target's
directory (`bundle` for `bundle/gemini.js`): the install command then runs
dependencies and that script
(`npm install --no-fund --no-audit && npm run <script>`), and the chosen script,
the file it must produce and the shared timeout are recorded in
`metadata.install_build` — the `install` schema itself is unchanged. Without a
declared build script the repo stays `UNSUPPORTED` with the missing file named,
rather than shipped as an entrypoint nothing installs. The `install` gate then
verifies the entrypoint's program exists **after** the build before `one_task`
runs, so a recipe defect — including a build script that does not produce the
target — is reported against the install step instead of surfacing later as
`exit: 127`.

### 3.3 Agent exploration

The Onboarding Agent may:

- list/read files;
- run safe shell commands (`--help`, `--version`, package scripts);
- inspect CLI output;
- try install commands in the probe sandbox;
- fetch public docs via allowlisted HTTP.

It may not:

- read secrets;
- read benchmark gold;
- write outside `/proposal`;
- modify the repo;
- access the control plane.

### 3.4 Manifest proposal

The agent emits a `HarnessManifestDraft`:

```json
{
  "name": "aider",
  "version": "0.86.0",
  "source": { "repo_url": "...", "commit": "....", "subdir": "." },
  "install": { "kind": "pip", "command": "...", "workdir": "/workspace" },
  "entrypoint": {
    "command_template": "aider --message {instruction} --yes --model {model} --openai-api-base {base_url}",
    "workdir": "/workspace",
    "env": {
      "OPENAI_API_BASE": "{base_url}",
      "OPENAI_API_KEY": "{api_key}"
    }
  },
  "model_contract": {
    "api": "openai-chat",
    "base_url_env": "OPENAI_API_BASE",
    "api_key_env": "OPENAI_API_KEY",
    "model_env": "AIDER_MODEL"
  },
  "headless": {
    "stdin": "closed",
    "tty": false,
    "non_interactive_flags": ["--yes"],
    "exit_after_run": true
  },
  "artifacts": { "collect": [{ "path": "/workspace", "required": true, "mode": "diff" }] },
  "capabilities": { "resume": "none", "network": true, "max_steps": 0, "timeout_s": 900 },
  "resources": { "cpus": 2, "memory_mb": 4096 },
  "health": { "version_command": "aider --version", "smoke_command": "aider --help" }
}
```

The manifest is a proposal. It becomes frozen only after gates pass.

### 3.5 Gate run

Required gates are fixed:

| Gate | Checks |
|---|---|
| `clone` | Exact commit, tree hash |
| `install` | Install command succeeds in a clean image **and provides the executable `entrypoint.command_template` names** (a PATH binary, or a script inside the harness tree) |
| `build_reproducible` | Two builds produce the same env digest |
| `headless_boot` | Runs with no TTY, exits 0 on version/help |
| `one_task` | Completes a smoke task and produces a transcript |
| `gateway_transcript` | Every model call is seen by the gateway |
| `clean_exit` | No orphan processes/containers |
| `no_task_mutation` | Task/test/verifier tree unchanged |
| `resources_declared` | CPU/memory/timeout present |

Optional gates:

- `resume_supported` (only if the manifest claims it)
- `multi_container`
- `gpu_available`
- `network_policy`

### 3.6 Repair loop

On failure, the gate report is fed back to the agent:

- max 3 repair attempts;
- each attempt gets the failing gate, logs, and diff;
- the agent may change install/entrypoint/env/headless/artifacts;
- it may not change benchmark content;
- repeated identical proposals stop the loop.

If the loop fails, the user sees:

- the proposed manifest;
- the gate report;
- the logs;
- a diff editor to fix it manually;
- a button to retry gates.

### 3.7 Freeze and register

A frozen manifest:

- has `status: frozen`;
- has a content hash and `manifest_id`;
- cites the gate report;
- is immutable;
- can be superseded by a new manifest.

---

## 4. Manifest fields and rules

See `evalops/contracts/harness.py` for the canonical schema.

| Field | Rule |
|---|---|
| `source.commit` | 40-hex resolved SHA; tags are never identity |
| `install.command` | Shell command, cacheable by `cache_key` |
| `entrypoint.command_template` | Only known placeholders: `{instruction}`, `{model}`, `{base_url}`, `{api_key}`, `{max_steps}`, `{workdir}`, `{task_dir}`; runner quotes them |
| `entrypoint.env` | Literal, `{base_url}`, `{api_key}`, or `secret://` refs; never a real key |
| `headless.stdin` | `closed` or `empty`; a TTY-requiring harness fails onboarding |
| `capabilities.resume` | A claim, verified by gates; default `none` |
| `capabilities.network` | If false, no egress; gateway reached through internal route |
| `artifacts.collect` | Only declared paths cross the boundary |
| `resources` | Hard limits; task floor wins if greater |

---

## 5. Harness matrix

These are hypotheses to verify, not hardcoded truth. The onboarding agent must
discover the actual flags; the gates decide.

| Harness | Language | Expected headless path | Priority | Notes |
|---|---|---|---|---|
| **mini-swe-agent** | Python | existing adapter | P0 | Baseline; already validated |
| **Aider** | Python | `aider --message ... --yes ...` with OpenAI-compatible base URL | P0 | Most predictable; first new target |
| **OpenCode** | TypeScript/Bun | `opencode run ...` + config/env | P0/P1 | Verify exit behavior, config discovery, artifacts |
| **Cline** | VS Code extension / CLI | only if a documented headless CLI/SDK exists | P1 | Do not automate the GUI; mark unsupported if no headless mode |
| **Claude Code** | CLI | later | P2 | Commercial comparison |
| **Codex CLI** | CLI | later | P2 | Commercial comparison |

### 5.1 Aider notes

- Python package; install with pip.
- Headless via a message + yes flag.
- OpenAI-compatible endpoint; model id mapping may need a provider prefix.
- Writes to the workspace; patch collection via baseline diff.
- Watch for auto-commit behavior; disable or account for it.
- Good first target because the failure modes are simple.

### 5.2 OpenCode notes

- TypeScript/Bun; install via npm/bun.
- Verify the headless `run` command, non-interactive exit, model config, and
  whether it starts a server or TUI.
- Config discovery may read home-directory config; the manifest must pin it.
- Artifacts are workspace changes.
- Test with a no-TTY probe.

### 5.3 Cline notes

- Primarily a VS Code extension. GUI automation is explicitly out of scope.
- Support only if Cline ships a documented headless CLI/SDK with stable flags.
- If not, the onboarding result is `UNSUPPORTED_HEADLESS` with a clear message.
- Do not use pseudo-TTY hacks to “make it work”; that is fragile and dishonest.

### 5.4 mini-swe-agent notes

- Existing adapter is the reference implementation.
- Keep it as a built-in manifest/adapter and use it for regression tests.
- It exercises install, headless run, gateway, patch collection, and verification.

---

## 6. Onboarding report

The user-facing report contains:

- repo and commit
- detected language/framework
- proposed manifest (diffable)
- confidence and rationale
- gates with pass/fail and evidence
- unresolved questions
- next action: approve, edit, or choose another harness

Low-confidence or repeated failures require human review. High-confidence,
all-gates-pass manifests can be auto-approved if the project enables it.

---

## 7. Failure handling

| Failure | Behavior |
|---|---|
| Repo unreachable | Fail with auth/network diagnosis |
| Commit not found | Fail; do not fall back to a branch |
| No headless mode | Mark unsupported; suggest SDK/CLI alternative |
| Install fails | Agent repair loop; then human |
| Headless boot hangs | Kill probe; report timeout and last output |
| Gateway bypass | Gate fails; inspect endpoint env |
| Mutates tests | Gate fails; report paths |
| Non-deterministic build | Gate fails; report digest mismatch |

---

## 8. Implementation contract

- `OnboardingService` orchestrates clone → proposal → gate → freeze.
- `Scanner` is deterministic and has no LLM dependency.
- `AgentRuntime` is optional; the scanner + manual manifest is the fallback.
- `HarnessGateRunner` is deterministic and runs in a fresh probe sandbox.
- `ManifestRepository` stores drafts, gate reports, and frozen manifests.
- All evidence is content-addressed.
- Every step emits `onboarding.*` events.

---

## 9. Acceptance

- Aider onboards end-to-end with no manual adapter code.
- mini-swe-agent remains green.
- OpenCode either passes gates or reports a precise unsupported reason.
- Cline is not claimed as supported without a headless gate pass.
- A failed gate returns actionable logs and a retry path.
- A frozen manifest is immutable and reproducible.
