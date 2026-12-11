# Assistant-driven environment setup

**Status:** implemented (T4, OSS-007)
**Owner:** onboarding
**Related:** [05-harness-onboarding.md](05-harness-onboarding.md), [09-security-and-isolation.md](09-security-and-isolation.md)

Benchy can use an external coding assistant to explore a repository and propose
a `HarnessManifest` draft. The assistant is deliberately not trusted: it reads a
bounded prompt and returns JSON. The deterministic scanner remains the fallback,
and the nine gates are still the only authority that can let a manifest freeze.

This is the difference between a scanner named "agent" and a real setup agent:

```
inventory + benchmark rules + harness rules
        │
        ▼
 SetupAssistant (claude-code | codex | opencode | builtin | fake in tests)
        │  one JSON proposal, or ≤5 safe read-only commands
        ▼
 schema + manifest policy validation
        │
        ▼
 gates (the same nine gates used everywhere)
        │  fail → repair prompt with failing gate details, max 2 repairs
        ▼
 proposal + trace + gate evidence
        │
        ▼
 human review / explicit freeze
```

## 1. Selection

The default is the deterministic scanner. No assistant is configured and no
network call is made unless an operator asks for one.

| Seam | Value |
|---|---|
| CLI | `benchy harness scan --repo ... --assistant {deterministic,builtin,claude-code,codex,opencode}` |
| CLI overrides | `--assistant-command`, `--assistant-model`, `--assistant-base-url`, `--assistant-version`, `--assistant-timeout`, `--assistant-home` |
| environment | `BENCHY_SETUP_ASSISTANT=deterministic|builtin|claude-code|codex|opencode` |
| environment | `BENCHY_SETUP_ASSISTANT_COMMAND`, `BENCHY_SETUP_ASSISTANT_MODEL`, `BENCHY_SETUP_ASSISTANT_HOME` |
| environment | `BENCHY_SETUP_ASSISTANT_VERSION`, `BENCHY_SETUP_ASSISTANT_VERSION_COMMAND` |
| environment | `BENCHY_SETUP_BASE_URL`, `BENCHY_SETUP_MODEL`, `BENCHY_SETUP_API_KEY_REF`, `BENCHY_SETUP_API_KEY` |
| Python | `OnboardingService.start_scan(..., assistant=..., assistant_options={...})` |
| hints | `{"assistant": "codex", "assistant_command": "...", "harness_family": "aider", "benchmark_family": "swe-bench"}` |
| tests | pass any object with a compatible `propose()`/`describe()` (see `FakeAssistant`) |

`assistant=None` keeps the old behaviour: read the environment selection, else
use the deterministic scanner. An explicitly injected assistant bypasses
environment selection.

The selected assistant, whether it was available, how many attempts it made,
token/cost usage, and any fallback reason are recorded in:

- the agent steps (`kind="assistant"`, `decision:assistant.selected`,
  `decision:assistant.fallback`),
- the trace artifact (`assistant`, `rules`, `gate_attempts` keys),
- the harness report Markdown (`Setup assistant:` line),
- `AgentRun.model` (for example `claude-code` or `builtin:my-model`).

## 2. Request contract

Every adapter receives an `AssistantRequest` with:

| Field | Meaning |
|---|---|
| `prompt` | System instructions, benchmark rules, harness rules, inventory, key-file excerpts, baseline manifest, validation errors, gate failures, and probe observations. |
| `system` | A short role instruction; builtin adapters send it as the system message. |
| `context` | Structured copy of inventory/source for adapters that want it. |
| `workdir` | A scratch directory **outside the repository**. CLI adapters may only write here (or in their own HOME). |
| `attempt` | 0 for the initial proposal, then 1..2 for repairs. |
| `schema` | `SETUP_RESPONSE_SCHEMA` JSON shape. |

The assistant must return exactly one JSON object:

```json
{
  "manifest": { "...HarnessManifest draft..." },
  "confidence": 0.86,
  "unresolved": ["OpenCode config discovery must pass gates"],
  "rationale": "Read README and --help; pinned the checked-in version."
}
```

or, honestly:

```json
{"unsupported": true, "reason": "No documented headless CLI; GUI automation is out of scope."}
```

It may instead ask for one bounded exploration round:

```json
{"commands": ["python --version", "which aider", "sed -n '1,80p' README.md"]}
```

Commands go through the same deny-by-default `ProbeTools.shell` policy as the
deterministic agent. Only one command round (max 5 commands) is allowed; denied
commands abort the assistant path and fall back to the scanner.

### Manifest fields the assistant must fill

The exact list lives in `benchy/onboarding/rules.py` and is rendered into the
prompt per benchmark family. At minimum:

- `name`, exact `version` (never `latest`/`main`/`master`/`0.0.0`);
- trusted `source` (the agent overwrites this with the real repo/commit);
- `install.kind/command/workdir/timeout_s`;
- `entrypoint.command_template` containing `{instruction}`;
- `entrypoint.workdir` and `entrypoint.env` with `{base_url}`/`{api_key}`
  placeholders, never literal credentials;
- `model_contract` env names;
- `headless.stdin=closed|empty`, `headless.tty=false`;
- `artifacts.collect` paths inside `/workspace`;
- `capabilities.timeout_s`, `max_steps`, `network`;
- `resources.cpus/memory_mb/disk_mb`;
- `health.version_command`.

The assistant cannot set `manifest_id`, `content_hash`, `status`, `frozen_at`, or
`source`. The agent merges the assistant's draft over the deterministic baseline
for missing optional fields, strips identity/status fields, re-applies the
trusted source, and canonicalises through `evalops.contracts.harness.HarnessManifest`.

## 3. Response contract and policy validation

Before gates, the agent rejects a proposal when any of these hold:

- version is mutable/unresolved;
- `entrypoint.command_template` lacks `{instruction}`;
- install/entrypoint/health commands touch the Docker socket, `/proc`, `/sys`,
  `/dev`, `/etc/shadow`, SSH/AWS/private-key material, cloud metadata, or use
  privilege escalation (`sudo`, `nsenter`, `chroot`, `--privileged`, `mount`);
- commands use pipe-to-shell installs or command substitution;
- an env value contains a literal credential (`sk-...`, `ghp_...`, `AKIA...`,
  private-key block);
- an artifact path escapes `/workspace` or contains `..`;
- `headless.stdin`/`tty` is not headless;
- timeout/step/resource declarations exceed sane upper bounds;
- `metadata.probe.base_image` is not a plain container image reference;
- the manifest violates the `HarnessManifest` contract.

Validation errors are fed back like gate failures, up to two repair iterations.
If the assistant still cannot produce a valid manifest, the deterministic
baseline is used and the fallback reason is recorded.

## 4. CLI adapter contract

The command is configurable. It is executed without a shell (the template is
tokenised with `shlex.split`) with `cwd` set to a scratch directory. Supported
placeholders, substituted inside individual argv tokens:

| Placeholder | Value |
|---|---|
| `{prompt}` | Full prompt as one argv item; if absent, the prompt is piped on stdin. |
| `{prompt_file}` | Path to `prompt.txt` in the scratch directory. |
| `{schema_file}` | Path to `schema.json` in the scratch directory. |
| `{workdir}` | The scratch directory path. |

Default commands (override them for your installed CLI version):

| Assistant | Default |
|---|---|
| Claude Code | `claude -p --output-format json` (prompt on stdin) |
| Codex | `codex exec --sandbox read-only --skip-git-repo-check -` (prompt on stdin) |
| OpenCode | `opencode run --agent benchy-setup --standalone --auto {prompt}` |

OpenCode's default uses a private server (`--standalone`), never the operator's
background service, and injects a no-tool `benchy-setup` agent through
`OPENCODE_CONFIG_CONTENT`. Without that agent, the model can start an unbounded
read/web-search loop instead of answering the bounded prompt; the no-tool agent
makes the call deterministic enough for a setup proposal. Version 2.3.0 is the
live-tested pin; see `RECOMMENDED_CLI_VERSIONS`.

Examples:

```bash
BENCHY_SETUP_ASSISTANT=claude-code \
BENCHY_SETUP_ASSISTANT_COMMAND='claude -p --output-format json' \
benchy harness scan --repo https://github.com/Aider-AI/aider --commit <40-hex> --assistant claude-code

BENCHY_SETUP_ASSISTANT=codex \
BENCHY_SETUP_ASSISTANT_COMMAND='codex exec --sandbox read-only --skip-git-repo-check -' \
benchy harness scan --repo ... --assistant codex

# Live-tested OpenCode shape: pre-authenticated dedicated home, explicit pin.
BENCHY_SETUP_ASSISTANT_HOME=/tmp/benchy-opencode-home \
BENCHY_SETUP_ASSISTANT_VERSION=2.3.0 \
benchy harness scan --repo /path/to/repo --assistant opencode \
  --assistant-model provider/model --assistant-timeout 300
```

CLI adapters:

- fail honestly if the binary is not on `PATH` (`status="unavailable"`, error names
  the binary; the deterministic scanner is used);
- enforce an optional version pin (`--assistant-version` / 
  `BENCHY_SETUP_ASSISTANT_VERSION`). A missing or mismatched version fails
  closed before the prompt is sent; `any`/unset disables the check;
- run with a minimal environment (`PATH`, scratch `HOME`, `TMPDIR`, `LANG`,
  `LC_ALL`, `TERM=dumb`, `NO_COLOR=1`, `CI=1`) and point `XDG_CONFIG_HOME`,
  `XDG_DATA_HOME`, `XDG_STATE_HOME`, and `XDG_CACHE_HOME` inside that home;
- never inherit `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `AWS_*`, tokens, or other
  secret-bearing environment variables;
- reject `extra_env` overrides for `HOME`, `PATH`, `TMPDIR`, `XDG_*`,
  `LD_PRELOAD`, `PYTHONPATH`, `NODE_OPTIONS`, and similar isolation/code
  injection variables;
- bound wall-clock (`timeout_s`, process group killed on timeout), output
  (`max_output_chars`), prompt tokens and completion tokens;
- expose `cancel()` for an in-flight call; cancellation kills the process group
  and returns `budget_exhausted`;
- write prompt/schema/stdout/stderr only under the scratch directory;
- record exit code, duration, stdout/stderr excerpts and a display command with
  the prompt redacted in the trace; host secret values that a CLI echoes from
  its own auth store are scrubbed as well as pattern-matched credentials.

## 5. Builtin adapter contract

`builtin` uses an OpenAI-compatible `POST {base_url}/chat/completions` with:

```json
{
  "model": "...",
  "temperature": 0,
  "max_tokens": 8000,
  "response_format": {"type": "json_object"},
  "messages": [{"role": "system", ...}, {"role": "user", ...}]
}
```

- Base URL/model resolution order: explicit `assistant_options` → environment
  (`BENCHY_SETUP_BASE_URL`/`BENCHY_SETUP_MODEL`) → first non-fixture
  OpenAI-compatible endpoint in the project catalog.
- Auth uses an `api_key_ref` (`env://NAME` or `secret://NAME`) resolved at call
  time; the value is never persisted or written to the trace.
- If an endpoint rejects `response_format`, one retry is made without it.
- Token usage and optional endpoint pricing are copied into the agent step and
  `AgentRun` token/cost fields.
- A local OpenAI-compatible endpoint works without network egress.

## 6. Budgets

| Budget | Default | Enforced by |
|---|---|---|
| per-attempt wall clock | 120 s | `AssistantLimits.timeout_s` (CLI process group / HTTP timeout) |
| total assistant wall clock | max(180 s, timeout + 60 s) | `AssistantLimits.max_wall_clock_s` |
| prompt tokens | 40,000 | estimated before the call |
| completion tokens | 8,000 | request `max_tokens` + response check |
| output chars | 120,000 | stdout/response size before parsing |
| agent tokens | 150,000 | `AgentBudgets.max_tokens` across assistant calls |
| agent cost | 2.0 USD | `AgentBudgets.max_cost_usd` |
| agent wall clock | 600 s | `AgentBudgets.max_wall_clock_s` |
| agent steps | 40 | `AgentBudgets.max_steps` |

An assistant-level budget failure falls back to the deterministic scanner with
the reason recorded. An agent-level budget failure stops the run with
`BUDGET_EXHAUSTED` and a budget step in the trace.

## 7. Repair loop

1. Explore: inventory listing, key-file reads, optional version probe.
2. Render the prompt from inventory + benchmark rules + harness rules + baseline.
3. Call the assistant. Validate the response and manifest policy.
4. Run the nine gates via the service's gate runner (never inside the assistant).
5. If required gates fail, feed the failing gate ids, details, and evidence back
   to the assistant, along with the prior manifest. Repeat at most **2** times
   (initial proposal + 2 repairs = at most 3 gate runs).
6. Stop when gates pass, repairs are exhausted, the assistant asks for
   unsupported, or validation cannot be repaired.
7. Return the final manifest, all steps, gate evidence, and gate attempt summary.

A manifest that fails gates is returned as a **rejected** harness record. It is
never frozen automatically. Freezing remains an explicit human/operator action
and still requires a passing gate report (`OnboardingService.freeze`).

## 8. Safety boundaries

The assistant is untrusted input:

- **No repository writes.** The CLI cwd is a scratch directory outside the probe
  repo. The agent hashes the probe repo before/after each assistant call; a
  change is a hard failure. The service deletes the entire probe root afterwards.
- **No secrets.** Secret-looking env names are stripped from CLI children, the
  agent rejects literal credentials in manifest env values, and the probe copy
  excludes `.env`, keys, AWS config, and SSH material. Builtin auth is a
  `secret://`/`env://` reference resolved at use time and never logged.
- **No Docker socket / host escape.** Manifest commands are checked for socket,
  `/proc`, `/sys`, `/dev`, privilege escalation, and host mount patterns. Gates
  execute in the normal sandbox; this layer cannot grant extra privileges.
- **No task/verifier edits.** Manifest artifacts are workspace-confined, and the
  existing `no_task_mutation` gate re-hashes the source tree.
- **No arbitrary network from the assistant.** CLI assistants run with a minimal
  environment and no inherited endpoints; their own network access is an
  operator-configured CLI property, outside the manifest. The builtin adapter
  talks only to the configured endpoint. Proposed install commands execute only
  inside the gate sandbox under the normal network policy.
- **No self-approval.** The assistant cannot run gates, write a gate report, set
  manifest status/content hashes, or freeze. Those code paths are not tools.

## 9. Fallback semantics

The deterministic scanner (`benchy/onboarding/scanner.py`) still runs first to
produce a baseline and always runs when the assistant is:

- not selected (`deterministic`),
- not installed / not available,
- unreachable / non-zero exit,
- invalid JSON / wrong shape,
- over a prompt/output/time budget,
- schema or policy invalid after repairs,
- asking for more than one command round or a denied command.

In those cases the run succeeds with the baseline manifest (or its honest
`unsupported` result), and the report says why the assistant was not used.
The baseline is gated **once** on that path; when those gates refuse, the run is
not left uncoded: the E2c table classifies the refusal and the single reason code
rides the gate report and the handoff verdict, with the fallback reason in its
evidence. Because no repairer exists on this path, the fallback itself spends no
repair attempt and writes no `overlay-repair-log.json` (that file only comes
from the agent's in-loop persist paths), so the verdict's `next_step` names the
fallback and that single gated baseline instead of the exhaustion arm's attempt
trail. `attempts_used` still reports the gate runs the loop had already made
before the assistant fell back: it is `0` on a first-proposal fallback and can
be non-zero when the loop gated an overlay first, and the verdict's "no repair
was attempted" clause is added only when that count is `0`. Gate failures of a
valid assistant proposal are **not** hidden by a deterministic fallback: the
assistant's rejected manifest and gate evidence are returned so a human can
repair it.

## 10. Production follow-ups

This ticket implements the abstraction, contract, loop, safety checks, CLI
auth/home isolation, version pinning, bounded timeouts, cancellation, the
availability UX, and tests. Remaining deployment work:

1. **Auth/session handling.** `claude`, `codex`, and `opencode` normally store
   auth in a home directory. Operators set `BENCHY_SETUP_ASSISTANT_HOME` to a
   dedicated, pre-authenticated config home. The adapter redirects `HOME`,
   `TMPDIR`, and all `XDG_*` roots inside that home, or into a per-run scratch
   home when no dedicated home is configured. Do not put credentials in
   `BENCHY_SETUP_ASSISTANT_*` env values; the adapter refuses secret-looking env
   names and literal credential values.
2. **CLI version pinning.** Default commands are version-sensitive
   (`--output-format`, `--sandbox`, `run --agent`). Use
   `--assistant-version` / `BENCHY_SETUP_ASSISTANT_VERSION` in deployment. The
   live-tested OpenCode pin is `2.3.0`; a mismatch fails closed with the
   deterministic fallback instead of silently using a different CLI.
3. **Stronger OS-level isolation.** The scratch cwd + tree hash + minimal env
   are defence in depth, not a kernel sandbox. For hostile repositories, run the
   assistant CLI in the same container/network isolation used by gates, with a
   read-only repo mount.
4. **Endpoint egress allowlist.** The builtin adapter supports configured
   endpoints; an organization-wide egress policy should restrict it to approved
   model gateways.
5. **UI controls.** The setup API exposes `assistant_availability` on options
   and sessions, and the guided setup UI renders an explicit “assistant
   unavailable — deterministic fallback” state. It never claims a CLI ran when
   it did not.
6. **Cost controls for CLI assistants.** CLI adapters do not report token usage,
   so only wall-clock/output budgets are enforced there. Builtin reports exact
   usage and optional pricing.

## 11. Tests

`tests/benchy/test_benchy_setup_assistant.py` covers, without external network:

- benchmark/harness rule prompts;
- Claude-style JSON envelopes, fenced JSON, and raw JSON parsing;
- CLI contract (scratch cwd, no inherited secret env, stdin prompt, configurable
  command) using a temporary executable;
- missing CLI fails honestly;
- CLI version pin match/mismatch, version-probe isolation, and fail-closed
  behaviour;
- per-run HOME/TMPDIR/XDG isolation, no-tool OpenCode agent config, and refusal
  of reserved/code-injection `extra_env`;
- timeout kills the process group (including a spawned child) and cancellation
  stops an in-flight call;
- host credential values echoed by a CLI are scrubbed from the error/trace;
- prompt/output budget exhaustion;
- builtin OpenAI-compatible request/response against a loopback test server;
- assistant-driven manifest proposal and rule context;
- safe command exploration, denied command fallback, dangerous manifest policy;
- gate-failure repair with failing details, and the two-repair bound;
- assistant budget fallback and repo-mutation rejection;
- deterministic behaviour when no assistant is configured;
- assistant-versus-baseline comparison fields;
- `start_scan` injection, trace/report visibility, and env-selected fallback.

`tests/benchy/test_benchy_setup.py` and
`tests/benchy/test_benchy_web_guided.py` cover the server/session
`assistant_availability` state and the “assistant unavailable — deterministic
fallback” UI copy.

## 12. Live verification (OSS-007)

Dated **2026-11-15**, on the development host (Linux/WSL, Docker 29.7.2,
Python 3.12). These are observed results, not claims about other hosts.

### Installed CLIs

| CLI | Installed? | Version | Headless shape |
|---|---|---|---|
| OpenCode | yes | `2.3.0` (`opencode run --agent ... --standalone --auto`) | JSON object on stdout |
| Claude Code | no (`claude` not on PATH) | — | not tested live |
| Codex | no (`codex` not on PATH) | — | not tested live |

Claude Code and Codex adapters are covered by deterministic fake-CLI tests. The
live flow was **not** claimed for either CLI because neither binary is installed
on this host. Their `resolve_setup_assistant()` result is honestly
`available=false` with an “is not installed or not on PATH” reason.

### Repositories and final results

| Repository | Commit | Assistant | Pin | Assistant used | Gate runs | Repairs | Outcome |
|---|---|---|---|---|---|---|---|
| `https://github.com/SWE-agent/mini-swe-agent` | `04d809ceab9df28f9adaed044884180159172930` | OpenCode 2.3.0 | `2.3.0` matched | yes | 1 | 0 | gated, all 9 gates pass |
| `https://github.com/Aider-AI/aider` | `5dc9490bb35f9729ef2c95d00a19ccd30c26339c` | OpenCode 2.3.0 | `2.3.0` matched | yes | 1 | 0 | gated, all 9 gates pass |

Final configured success rate: **2 / 2** (100%). Including two earlier attempts
with the pre-hardening default OpenCode command, which timed out at 120 s and
240 s because the default agent started exploring tools: **2 / 4**. Those
timeouts are the reason the default now uses the no-tool `benchy-setup` agent.
No gate-repair iteration was needed in either final run.

Proposal vs deterministic baseline:

- mini-swe-agent: differs in `entrypoint.command_template` only; assistant
  confidence 0.74 vs baseline 0.82.
- aider: differs in `entrypoint.command_template` and
  `model_contract.model_env`; assistant confidence 0.78 vs baseline 0.86.
- Neither proposal was rejected by policy or gates; both were gated on the first
  gate attempt.

### Commands used

```bash
# Dedicated pre-authenticated CLI home (auth copied from the operator store;
# no credential values are passed to the child or printed).
STATE=/tmp/opencode/oss-007
mkdir -p "$STATE/opencode-home/.local/share/opencode" \
         "$STATE/opencode-home/.config/opencode"
cp -a ~/.local/share/opencode/opencode.db \
      "$STATE/opencode-home/.local/share/opencode/opencode.db"
cp -a ~/.config/opencode/cli.json \
      "$STATE/opencode-home/.config/opencode/cli.json"

cd /mnt/c/Users/hkhan/evalops-wt/oss-007
timeout 1200 /mnt/c/Users/hkhan/evalops/.venv/bin/python scripts/live_assistant_setup.py \
  --home /tmp/opencode/oss-007/benchy-home-mini3 \
  --repo /tmp/opencode/oss-007/repos/mini-swe-agent \
  --assistant opencode \
  --assistant-model opencode-go/deepseek-v4.1-flash \
  --assistant-version 2.3.0 \
  --assistant-home /tmp/opencode/oss-007/opencode-home \
  --assistant-timeout 300

timeout 1200 /mnt/c/Users/hkhan/evalops/.venv/bin/python scripts/live_assistant_setup.py \
  --home /tmp/opencode/oss-007/benchy-home-aider \
  --repo /tmp/opencode/oss-007/repos/aider \
  --assistant opencode \
  --assistant-model opencode-go/deepseek-v4.1-flash \
  --assistant-version 2.3.0 \
  --assistant-home /tmp/opencode/oss-007/opencode-home \
  --assistant-timeout 300
```

Both repositories were cloned once outside Benchy (`git clone --depth 1`) and
passed to the live script as local paths, so the 1200 s shell bound covers the
assistant, gates, and drafting rather than an untracked network clone.

### Isolation and failure checks

- The live OpenCode child used
  `HOME=/tmp/opencode/oss-007/opencode-home`, with `XDG_*` inside that home and
  `--standalone`; it did not use the host’s background OpenCode service.
- Host provider keys were absent from the child environment (asserted by the
  fake-CLI isolation test and by the adapter’s minimal env).
- Pinning `9.9.9` against installed `2.3.0` returned `available=false`,
  `version_status=mismatch`, and the deterministic fallback reason; no prompt
  was sent.
- A 1 s timeout killed the CLI process group and its spawned child; a cancelled
  in-flight call returned `budget_exhausted` with “cancelled”. Both are
  deterministic tests, not claims about an external provider’s latency.
- Claude Code and Codex were not installed; no live success is claimed for them.

### Honest gaps

- The live model was OpenCode Go `deepseek-v4.1-flash`; another model may be
  faster, slower, or propose a different manifest.
- Assistant proposals are not yet run through a second model or a human
  reviewer in this record; both were gated, not frozen.
- The live runs used local shallow clones, not HTTPS clone-through-Benchy. The
  source commit and tree hash were still resolved and gated normally.
- The Aider checkout is large (about 141 MB); “small” here means a bounded
  clone, not a tiny repository.
- No gate failure occurred in the final live runs, so assistant-driven gate
  repair was exercised only by deterministic tests.
- Only OpenCode was available to test live; Claude Code and Codex remain
  unverified against real binaries.
