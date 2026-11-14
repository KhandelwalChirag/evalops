# Assistant-driven environment setup

**Status:** implemented (T4)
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
| CLI overrides | `--assistant-command`, `--assistant-model`, `--assistant-base-url` |
| environment | `BENCHY_SETUP_ASSISTANT=deterministic|builtin|claude-code|codex|opencode` |
| environment | `BENCHY_SETUP_ASSISTANT_COMMAND`, `BENCHY_SETUP_ASSISTANT_MODEL`, `BENCHY_SETUP_ASSISTANT_HOME` |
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
| OpenCode | `opencode run {prompt}` |

Examples:

```bash
BENCHY_SETUP_ASSISTANT=claude-code \
BENCHY_SETUP_ASSISTANT_COMMAND='claude -p --output-format json' \
benchy harness scan --repo https://github.com/Aider-AI/aider --commit <40-hex> --assistant claude-code

BENCHY_SETUP_ASSISTANT=codex \
BENCHY_SETUP_ASSISTANT_COMMAND='codex exec --sandbox read-only --skip-git-repo-check -' \
benchy harness scan --repo ... --assistant codex
```

CLI adapters:

- fail honestly if the binary is not on `PATH` (`status="unavailable"`, error names
  the binary; the deterministic scanner is used);
- run with a minimal environment (`PATH`, scratch `HOME`, `TMPDIR`, `LANG`,
  `LC_ALL`, `TERM=dumb`, `NO_COLOR=1`, `CI=1`);
- never inherit `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `AWS_*`, tokens, or other
  secret-bearing environment variables;
- bound wall-clock (`timeout_s`, process group killed on timeout), output
  (`max_output_chars`), prompt tokens and completion tokens;
- write prompt/schema/stdout/stderr only under the scratch directory;
- record exit code, duration, stdout/stderr excerpts and a display command with
  the prompt redacted in the trace.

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
| total assistant wall clock | 180 s | `AssistantLimits.max_wall_clock_s` |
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
Gate failures of a valid assistant proposal are **not** hidden by a deterministic
fallback: the assistant's rejected manifest and gate evidence are returned so a
human can repair it.

## 10. Production follow-ups

This ticket implements the abstraction, contract, loop, safety checks, and
tests; production deployment still needs:

1. **Real CLI auth/session handling.** `claude`, `codex`, and `opencode` normally
   store auth in a home directory. Operators can set
   `BENCHY_SETUP_ASSISTANT_HOME` to a dedicated, pre-authenticated config home.
   Do not put credentials in `BENCHY_SETUP_ASSISTANT_*` env values; the adapter
   refuses secret-looking env names and literal credential values.
2. **CLI version pinning.** Default commands are version-sensitive
   (`--output-format`, `--sandbox`, `run`). Pin the CLI image/version and keep the
   command override under configuration management.
3. **Stronger OS-level isolation.** The scratch cwd + tree hash + minimal env are
   defence in depth, not a kernel sandbox. For hostile repositories, run the
   assistant CLI in the same container/network isolation used by gates, with a
   read-only repo mount.
4. **Endpoint egress allowlist.** The builtin adapter supports configured
   endpoints; an organization-wide egress policy should restrict it to approved
   model gateways.
5. **UI controls.** T2 owns the API setup routes; expose the assistant selection
   and fallback/repair trace in the setup UI when those routes land.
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
- prompt/output budget exhaustion;
- builtin OpenAI-compatible request/response against a loopback test server;
- assistant-driven manifest proposal and rule context;
- safe command exploration, denied command fallback, dangerous manifest policy;
- gate-failure repair with failing details, and the two-repair bound;
- assistant budget fallback and repo-mutation rejection;
- deterministic behaviour when no assistant is configured;
- `start_scan` injection, trace/report visibility, and env-selected fallback.
