# Runtime, isolation, credentials, and storage

How a Benchy process runs, where it keeps state, and which boundaries are real.

## Runtime modes

| Mode | `BENCHY_RUNTIME` | Behavior |
|---|---|---|
| Auto (default) | `auto` | Docker if reachable, otherwise local process for execution. Harness onboarding gates fail closed unless Docker is available or `BENCHY_RUNTIME=process` is explicitly set. Labeled in the report. |
| Docker | `docker` | Isolation profile: no host mounts/socket, `--cap-drop ALL`, `no-new-privileges`, pids/memory/CPU limits, metadata hosts pinned. Verifier containers are `--network none`; the agent container needs a route to the per-trial gateway. Agent destination filtering is **modeled** (policy-checked/audited), not host iptables/NAT. |
| Process | `process` | Local subprocess with sanitized env and `ulimit`; **not a security boundary**. |
| Simulated | `simulated` | Deterministic fault-injection path for tests; still uses the real verifier commands and gateway. |

The run report always labels which runtime was used. The Docker profile keeps
`no-new-privileges`, pids/memory/CPU limits, no host mounts/socket and metadata
pinning, with only the narrow capabilities needed for staged files and package
installers (`DAC_OVERRIDE`, `CHOWN`, `FOWNER`, `SETUID`, `SETGID`).

## Egress enforcement (what is real, what is modeled)

This distinction is deliberate and disclosed in every run report's `security`
block:

- **Verifier containers:** `--network none`. No interface, no route, no
  gateway — kernel-isolated.
- **Docker agent containers:** dedicated `benchy-egress` bridge, controlled
  DNS, cloud-metadata hosts pinned to loopback, private CIDRs denied, no host
  mounts/socket, dropped capabilities. **Destination filtering for routed
  traffic is modeled by the policy checker and audited as `policy.denied`; host
  iptables/NAT enforcement is not installed** (the `HostNatAdapter` seam is the
  Phase 2 follow-up). An agent with a route can still reach an arbitrary
  routable destination.
- **Local process runtime:** shares the host network; it is not an egress or
  isolation boundary.

## Credentials

Endpoints store a **reference**, never a key:
`env://OPENROUTER_API_KEY`, `secret://…`, `secret-file://…`, or
`keyring://service/username`. A local `.env` next to the working directory or in
`BENCHY_HOME` may name the variable. The gateway owns the real value; the
harness receives `benchy-gateway`. Keys never enter a sandbox, event, report, or
evidence bundle, and the bundle verifier scans for configured values. Local
files are `0600` under a `0700` directory; the optional OS keyring fails
honestly when it is unavailable. See [`KEY-STORAGE.md`](KEY-STORAGE.md).

## Storage and evidence signing (opt-in, local by default)

- Default: SQLite WAL + filesystem artifacts under `BENCHY_HOME`, unsigned
  bundles. Unsigned v1 bundles keep verifying.
- SQLite WAL + filesystem artifacts is the **only shipped backend**.
  `BENCHY_DATABASE_URL=postgres://…` and `BENCHY_ARTIFACT_S3=s3://bucket/prefix`
  select an adapter **seam**, and selecting it fails closed with a named error:
  without the `psycopg`/`boto3` driver a `RuntimeError` names the missing
  driver, and with the driver installed a `NotImplementedError` names the
  backend and says the adapter is not implemented in v1. Nothing pretends to
  connect and no half-working store is returned — a method call on the seam can
  never surface as an `AttributeError`. Explicit `BENCHY_DATABASE_BACKEND` /
  `BENCHY_ARTIFACT_BACKEND` overrides are honoured.
- Setting `BENCHY_SIGNING_HMAC_KEY` signs exported bundles (`signature.json`)
  and writes a CycloneDX-lite `sbom.json`; `BENCHY_SIGNING_SBOM=0` skips the
  SBOM, and `BENCHY_SIGNING_ENABLED=0` disables signing. `benchy verify`
  checks an existing signature sidecar when the same key is configured and
  reports `unverified` — never a fake pass — when it is not.

## Deploying

Local mode is the target for v1:

- SQLite WAL + filesystem artifacts under `BENCHY_HOME` (default `~/.benchy`);
- one API process and one worker (`benchy up` supervises both);
- API binds loopback by default. Local-open is the default (single user) and
  no token is required on loopback. For anything beyond loopback, set
  `BENCHY_AUTH_TOKEN` and terminate TLS at a reverse proxy; the API also has a
  per-client rate limit, CSRF guards for cookie sessions, and browser hardening
  headers. See [`SECURITY.md`](../SECURITY.md) and
  [`TLS-REVERSE-PROXY.md`](TLS-REVERSE-PROXY.md). Do not expose the
  unauthenticated default to an untrusted network. Postgres, S3, OIDC/GitHub
  OAuth, multi-tenancy, and remote providers are the documented v1.1/v2 work.

Remote compute providers (Modal/Nebius/SSH) and Postgres/S3 are behind the same
interfaces but are not part of this v1 delivery.
