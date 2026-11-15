# Security policy

Benchy is local-first evaluation infrastructure for coding agents. It runs
untrusted repositories, benchmarks, and harnesses; the security posture is part
of the measurement contract, not an afterthought.

This policy covers the `evalops`/`benchy` repository and the packages it
publishes (`evalops`, `benchy`).

## Supported versions

| Version | Supported |
|---|---|
| `2.1.x` (current OSS line) | ✅ security fixes |
| `2.0.x` | ✅ critical fixes |
| `< 2.0` | ❌ |

Security fixes are released as patch versions. The project does not backport to
unreleased branches.

## Report a vulnerability

**Do not open a public issue for a suspected vulnerability.**

Use GitHub's private vulnerability reporting on this repository:

1. Open the **Security** tab.
2. Choose **Report a vulnerability** (GitHub Security Advisory).
3. Include: affected version/commit, a minimal reproduction, the impact, and
   whether the issue is already public.

If private reporting is unavailable, contact the maintainer listed in the
repository profile and ask for a private channel. Never send real API keys,
customer data, or third-party evidence bundles; use redacted fixtures.

### What to expect

| Stage | Target |
|---|---|
| Acknowledgement | 3 business days |
| Triage and severity assessment | 7 business days |
| Fix or documented mitigation | 30 days for high/critical, 90 days for others |
| Public advisory | after a fix ships, coordinated with the reporter |

We will credit reporters in the advisory unless asked not to. There is no paid
bug bounty.

## Disclosure

We follow coordinated disclosure with a default 90-day window. If a report is
being actively exploited, or a fix is taking longer, we will say so and agree on
a new date with the reporter. We publish advisories for confirmed issues in this
repository's Security tab and in `CHANGELOG.md`.

## In scope

- the control plane (`benchy/api.py`, auth, rate limiting, CSRF, settings);
- secret references and local key storage (`benchy/secrets.py`, setup files);
- sandbox provisioning, verifier isolation, egress policy
  (`benchy/network_policy.py`, `evalops/exec/local_docker.py`);
- the gateway's credential handling and transcript/cost accounting;
- evidence bundles, signing, and offline verification;
- the dependency and release pipeline;
- the web console (XSS, CSRF, clickjacking, unsafe rendering).

## Out of scope

- a deliberately local-open deployment exposed to an untrusted network without
  `BENCHY_AUTH_TOKEN` or a reverse proxy — that is documented as unsupported;
- the `process` runtime claimed as an isolation boundary — it is not, and every
  report says so;
- host `iptables`/NAT enforcement for agent egress — modeled, disclosed, and
  tracked as a seam;
- denial of service from a benchmark or model you chose to run locally;
- vulnerabilities in third-party benchmark repositories, model providers, or
  the Docker daemon;
- social engineering and physical access.

## Security baseline (what is enforced)

| Control | Default | Where | Regression test |
|---|---|---|---|
| API binds loopback | `127.0.0.1:8787` | `benchy/config.py`, `benchy/launch.py` | `test_benchy_launch.py` |
| Shared-token auth (opt-in) | off locally; on when `BENCHY_AUTH_TOKEN` is set | `benchy/auth.py`, `benchy/api.py` | `test_benchy_auth.py` |
| Per-client rate limit | 600/min, burst 120 | `benchy/http_security.py` | `test_benchy_auth.py` |
| CSRF: origin + signed double-submit | on for unsafe methods | `benchy/http_security.py` | `test_benchy_auth.py` |
| Browser hardening headers | nosniff, DENY framing, CSP, no-referrer | `benchy/http_security.py` | `test_benchy_auth.py` |
| Secret references only | raw keys rejected | `benchy/secrets.py`, `benchy/api.py` | `test_benchy_security.py` |
| Local key file permissions | `0600` file / `0700` dir | `benchy/secrets.py`, `benchy/setup.py` | `test_benchy_security.py`, `test_benchy_setup.py` |
| OS keyring option | optional `keyring://`, no plaintext fallback | `benchy/secrets.py` | `test_benchy_security.py` |
| Log redaction | keys + `sk-`/`AKIA`/`ghp_` values masked | `benchy/observability.py` | `test_benchy_security.py` |
| Verifier network | `--network none` | `benchy/network_policy.py` | `test_benchy_egress.py`, `test_benchy_security.py` |
| No telemetry | OTel/export off unless enabled | `benchy/observability.py` | `test_benchy_security.py` |
| Pinned dependencies | exact versions + sha256 in `uv.lock` | `uv.lock`, `benchy/supply_chain.py` | `test_benchy_dependencies.py` |

### Auth and rate limiting

`BENCHY_AUTH_TOKEN` turns on shared-token enforcement for every API request
except `/api/v1/health`, `/openapi.json`, `/docs`, and `/redoc`. Send
`Authorization: Bearer <token>` or `X-Benchy-Token: <token>`. Missing or wrong
tokens return a problem+json `403 POLICY_BLOCKED`; the token is never echoed.
This is a single-operator token, not multi-user RBAC. Put it behind TLS; see
[`docs/TLS-REVERSE-PROXY.md`](docs/TLS-REVERSE-PROXY.md).

Rate limiting is a per-client token bucket. It keys on the direct peer address
unless `BENCHY_TRUST_PROXY_HEADERS=1`, in which case the first
`X-Forwarded-For` hop is used. Only enable that behind a proxy that overwrites
the header; otherwise a client can spoof a fresh bucket. Exceeding the limit
returns `429 RATE_LIMITED` with `Retry-After`.

### CSRF

Unsafe methods (`POST`, `PUT`, `PATCH`, `DELETE`) with a cross-site `Origin`
are rejected unless the origin is in `BENCHY_ALLOWED_ORIGINS`. A request that
carries the `benchy_session` cookie must also present a matching signed
`X-Benchy-CSRF` header from the `benchy_csrf` cookie. Header-token API clients
are unaffected. Session cookies are not issued by the current API; the guard is
in place so a future cookie login cannot accidentally ship without CSRF
protection.

### Secrets

Endpoints store a reference, never a value: `env://NAME`, `secret://NAME`,
`secret-file://secrets/setup/<id>.key`, or `keyring://service/username`.
`secret-file` writes are atomic, `0600`, under a `0700` directory in
`BENCHY_HOME`; reads re-check and tighten the mode. `keyring://` requires the
optional `keyring` package and an OS secret store, and fails honestly when it is
unavailable. See [`docs/KEY-STORAGE.md`](docs/KEY-STORAGE.md).

### Egress disclosure (reviewed)

Every run report's `security` block and the trial/group events state what is
enforced versus modeled. The settings surface reports the runtime and storage
posture; the report is the authoritative per-run disclosure.

- **Verifier containers** use `--network none`: no interface, no route, no
  gateway. This is kernel-enforced in Docker mode and is covered by
  `test_benchy_egress.py` and `test_benchy_security.py` (even a task or harness
  that declares `network_hosts` cannot give a verifier a route).
- **Docker agent containers** run on the dedicated `benchy-egress` bridge with
  controlled DNS, metadata hosts pinned to loopback, private CIDRs denied, no
  host mounts or Docker socket, and dropped capabilities. Allowed destinations
  are deny-by-default: only the per-trial gateway plus explicitly declared
  task/harness hosts. Destination filtering for routed traffic is **modeled**
  by `benchy/network_policy.py` and audited as `policy.denied`; host
  `iptables`/NAT enforcement is not installed (`HostNatAdapter` is the seam).
  An agent with a route can still reach an arbitrary routable destination.
- **Local process runtime** shares the host network. It is disclosed as not an
  egress or isolation boundary in the report and settings, and should not be
  used for untrusted code.
- **Egress rate limit:** the policy token bucket defaults to 120/min per
  trial/policy (`BENCHY_EGRESS_RATE_PER_MIN`). Denials are audit events; they
  never contain credential values.

This is the honest limit of the current line. Do not read "agent egress
enforced" into a report that says `modeled`.

### Telemetry

There is **no telemetry, analytics, or phone-home behaviour** by default.
OpenTelemetry spans/metrics are disabled unless `BENCHY_OTEL_ENABLED=1`; with no
collector they stay in memory. No analytics script is loaded by the web console.
The settings endpoint reports `telemetry.enabled: false` and
`exporter: "none"` on a default install.

### Dependency audit

```bash
# offline lockfile invariants (CI gate)
python scripts/security_audit.py

# plus advisory lookup (needs pip-audit and network)
python -m pip install pip-audit
python scripts/security_audit.py --live
```

`uv.lock` pins every registry package to an exact version with SHA-256 hashes.
`uv lock --check --offline` must pass. CI runs the offline lockfile audit and
the security baseline tests on every push/PR; the advisory audit runs in the
same job and reports `skipped` (never a pass) if `pip-audit` or the advisory
database is unavailable.

## Hardening checklist for operators

- Keep the default loopback bind; do not publish port 8787 directly.
- Put TLS and a reverse proxy in front; set `BENCHY_AUTH_TOKEN`.
- Set `BENCHY_PUBLIC_URL` so links and reports use the public origin.
- Enable `BENCHY_TRUST_PROXY_HEADERS=1` only behind a header-overwriting proxy.
- Use Docker mode for untrusted harnesses; `process` is not a boundary.
- Use `keyring://` or a `0600` secret file, not a key pasted into a shell
  history.
- Run `python scripts/security_audit.py --live` before a release.
- Keep `BENCHY_HOME` on a filesystem only your user can read.

## Known limitations (honest)

- The control plane is single-operator. There is no RBAC, OIDC login, or
  per-tenant key isolation in this line; project isolation helpers exist but the
  local principal is an administrator.
- Agent egress destination filtering is modeled and audited; host
  `iptables`/NAT enforcement is a documented seam. Verifier sandboxes are
  kernel-isolated with `--network none`.
- The `process` runtime shares the host network and filesystem limits are
  ulimits; it is not a security boundary.
- HMAC bundle signing is development integrity; Ed25519/Sigstore need optional
  tooling. Unsigned bundles still verify and are labeled unsigned.
- Rate-limit state is per process. Multiple API workers each keep their own
  bucket; the proxy should enforce a global limit if that matters.
