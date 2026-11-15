# 09 — Security and isolation

**Status:** normative design
**Owner:** engineering/security
**Depends on:** [07-execution-and-scheduling.md](07-execution-and-scheduling.md), [04-agent-runtime.md](04-agent-runtime.md)

Benchy executes untrusted code from arbitrary repositories. Security is not a
later hardening pass; it is part of the execution contract.

---

## 1. Trust boundaries

| Boundary | Trusted? | Notes |
|---|---|---|
| Benchy control plane | yes | Owns credentials and state |
| Benchy web | yes | Authenticated users only |
| Harness repo | **no** | Arbitrary code from GitHub |
| Benchmark task/verifier | **semi** | License/provenance reviewed; verifier can be hostile |
| Model provider | **semi** | External API; responses are untrusted content |
| Sandbox | **no** | Compromised by design possible |
| Host filesystem | yes | Never mounted into agent |
| Secrets | critical | Never in sandbox/events/bundles |

---

## 2. Threat model

| Threat | Example | Impact | Controls |
|---|---|---|---|
| Malicious harness | Repo exfiltrates keys, escapes container | Critical | Sandbox, no secrets, egress policy, cap drop, no host mounts |
| Prompt injection | Repo README tells agent to exfiltrate | High | Agent tool limits, no secrets, deny-by-default, sandbox |
| Verifier manipulation | Agent edits tests | Critical | Fresh verifier, gold restore after patch, tamper forensics |
| Supply chain | Malicious dependency in image | High | Pinned images, lockfiles, SBOM, signature later |
| Credential theft | Agent reads env, `/proc`, metadata | Critical | Placeholder keys, gateway proxy, metadata block |
| Cross-tenant leakage | Tenant A reads B artifacts | Critical | Project isolation, per-tenant keys, encrypted storage |
| Cost exhaustion | Infinite loop / huge prompt | High | Token/usd/wall-clock caps, kill switch |
| Denial of service | Fork bomb, disk fill | High | pids/mem/disk limits, timeouts |
| Data exfiltration | Network to attacker | High | Egress allowlist, DNS control, no host network |
| Control-plane abuse | Agent calls internal API | Critical | No control-plane credentials in sandbox, network isolation |
| Artifact tampering | Modify evidence | High | Content hashes, manifest chain, immutable store |

---

## 3. Sandbox controls

### Agent sandbox

Required:

- fresh per trial
- non-root user when the image supports it
- `no-new-privileges`
- drop capabilities; add only what the image needs
- pids limit
- CPU/memory/disk limits
- no Docker socket
- no host PID/network/IPC
- no writable host mounts
- read-only root where possible; writable workspace/tmp
- seccomp/AppArmor profile where supported
- network: none by default
- metadata service blocked (`169.254.169.254`, `fd00:ec2::254`)
- internal subnets blocked unless declared

### Verifier sandbox

- fresh, separate from the agent
- only declared artifacts cross the boundary
- gold lives outside the agent workspace
- restore gold after applying the patch
- no agent access
- same resource/network controls

### Onboarding probe sandbox

- read-only repo where possible
- no production credentials
- no benchmark gold
- network allowlist (GitHub, package registries, docs)
- write only `/proposal` and `/tmp`
- short timeout and small resource limits

---

## 4. Secrets

- Secrets are references (`secret://…`) in contracts.
- The gateway owns upstream model keys.
- The sandbox receives a placeholder key.
- The gateway drops inbound `Authorization` when it owns the credential.
- Per-run scoped credentials are the next step.
- Secrets never appear in:
  - events
  - logs
  - reports
  - evidence bundles
  - agent prompts
- Secret access is audited.

### Key storage

- Local: `.env` or OS keyring; file mode 600; never committed.
- Cloud: KMS/Secrets Manager; short-lived tokens.
- Tenant isolation: per-tenant key namespace.

Implemented in `benchy/secrets.py` (`env://`, `secret://`, `secret-file://`,
optional `keyring://`) and reviewed in
[`../KEY-STORAGE.md`](../KEY-STORAGE.md); raw keys in a reference are rejected
at the API, and OSS-011 tests pin permissions, escape refusal, and honest
keyring absence.

---

## 5. Network and egress

Default: **no egress**.

When the harness or benchmark needs network:

- allowlist destinations (model gateway, package registries, task-specific
  services);
- block cloud metadata endpoints;
- block private/internal ranges;
- force DNS through a controlled resolver;
- log connections;
- rate-limit.

The model gateway is reached through an internal route, not the public internet
where possible.

### What is actually enforced today

The controls above are enforced in layers, and the layers are not equivalent:

| Sandbox | Enforcement | Status |
|---|---|---|
| Verifier containers | `--network none` — no interface, no route, no gateway | **Kernel-enforced** |
| Docker agent containers | Dedicated `benchy-egress` bridge, controlled `--dns`, cloud-metadata hosts pinned to loopback, private CIDRs denied, no host mounts/socket, `--cap-drop ALL`, `no-new-privileges` | Isolation and metadata pinning are real; **destination filtering for routed traffic is modeled**, not installed as host iptables/NAT |
| Local process runtime | Shares the host network; `ulimit` only | **No egress or isolation boundary** |
| Onboarding/probe sandboxes | Policy-checked with the same allowlist model | Modeled destination filtering; no production secrets |

The policy checker evaluates every destination, audits denials as
`policy.denied`, and validates declared hosts. It cannot stop an agent that
already has a route from reaching an arbitrary routable address on the Docker
bridge: host-level `iptables`/NAT enforcement is the tracked `HostNatAdapter`
seam (Phase 2 follow-up), not a current guarantee. Run reports carry this
disclosure in their `security` block; any UI label must quote the same policy
surface rather than claiming kernel enforcement.

---

## 6. Resource limits

- CPU, memory, disk, pids, open files.
- Wall-clock timeout per phase (install, agent, verifier).
- Output size caps for logs/transcripts.
- Artifact size caps.
- Concurrency caps per project.
- Budget and token caps.

When a limit is hit:

- kill the process/container;
- classify the failure;
- checkpoint if safe;
- disclose.

---

## 7. Supply chain

- Pin base images by digest.
- Build from lockfiles.
- Record image digests in the recipe.
- Generate an SBOM per exported evidence bundle when signing is configured
  (CycloneDX-lite over bundle artifacts); per-image SBOMs are later.
- Sign evidence bundles with the dev-only HMAC placeholder when
  `BENCHY_SIGNING_HMAC_KEY` is set; Ed25519/Sigstore are seams. Verify
  signatures for public images (later).
- Cache images by content key.
- Never pull `latest` for a scored run.

---

## 8. Multi-tenancy (future)

Not in v1, but design for it:

- every row has `project_id`;
- artifact prefixes are per project;
- keys are per project;
- queues/leases are project-scoped;
- audit events are per project;
- deletion is a project-scoped operation;
- no cross-project reads, including admin UI unless explicitly authorized.

---

## 9. Audit

Every sensitive action is an event:

- secret access
- manifest freeze
- run start/pause/cancel
- action execution
- sandbox creation/destruction
- policy denial
- egress denial
- auth changes

Audit records include actor, timestamp, target, reason, and result. They are
exportable.

---

## 10. Security acceptance checklist

- [ ] No production secret in any sandbox.
- [ ] No Docker socket or host mount in any scored sandbox.
- [ ] Metadata endpoints blocked.
- [ ] Egress denied by default **by the policy checker**; verifier is
      kernel-isolated (`--network none`), Docker agent destination filtering is
      modeled until the `HostNatAdapter` seam installs host rules.
- [ ] Containers run with pids/memory/CPU limits.
- [ ] Verifier is a separate fresh sandbox.
- [ ] Gold data never crosses into the agent sandbox.
- [ ] Agent tools have no measurement-mutation verbs.
- [ ] Evidence bundle contains no secrets.
- [ ] Orphan containers are removed.
- [ ] Every policy denial is audited.
- [ ] A compromised harness cannot reach the control plane.
- [ ] A compromised sandbox cannot read another trial's workspace.

---

## 11. Out of scope for v1

- Formal sandbox escape proof.
- Confidential computing.
- Bring-your-own-KMS.
- SOC 2 / ISO 27001.
- Multi-tenant isolation at enterprise grade.

These are Phase 4+ items and must be stated honestly.
