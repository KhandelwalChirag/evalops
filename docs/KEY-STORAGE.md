# Key storage runbook (API keys and OS secret stores)

**Scope:** where a model-provider key lives, how Benchy references it, and how
to move from an environment variable to an OS keyring or a `0600` file without
changing runs or evidence.

The invariant: **a contract, event, report, or evidence bundle contains a
reference, never a value.** The gateway/executor resolves the value at the
moment of use. `python scripts/security_audit.py` and the bundle verifier scan
for configured values; the API never renders a key back.

---

## 1. Choose a reference kind

| Reference | Storage | Best for | Honest limitation |
|---|---|---|---|
| `env://NAME` | process/systemd environment | CI, containers, one-off shells | Visible to the same user and child processes; may land in shell history if exported manually |
| `secret://NAME` | local alias for `env://` | compatibility with the original evalops contract | same as `env://` |
| `secret-file://secrets/setup/<id>.key` | file under `BENCHY_HOME`, mode `0600`, dir `0700` | the setup wizard and a single-user host | readable by the same OS user; back it up like a credential |
| `keyring://service/username` | OS secret store via the optional `keyring` package | desktop/workstation use | needs a session/login keyring; headless servers usually do not have one |

Raw keys are rejected by the API (`400 SECRET_ERROR`) and never persisted. A
value pasted as `api_key_ref` is not silently accepted.

---

## 2. Environment variable (default)

```bash
export OPENROUTER_API_KEY='...'          # do not paste the real key in docs
```

In the console or API:

```json
{"provider":"openrouter","base_url":"https://openrouter.ai/api/v1",
 "api_key_ref":"env://OPENROUTER_API_KEY","model_id":"..."}
```

For a service, put it in a `0600` environment file (see the TLS runbook) rather
than a shell profile. A project or home `.env` next to `BENCHY_HOME` is read at
startup; keep that file `0600` and git-ignored (`.env` is already ignored).

Verify without revealing the value:

```bash
curl -sS -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8787/api/v1/models | jq '.items[] | {endpoint_id,key_present,model_id}'
```

`key_present` is a boolean; the value is not in the response.

---

## 3. Secret file under `BENCHY_HOME`

The setup wizard writes keys itself. To provision one manually:

```bash
install -d -m 0700 "$BENCHY_HOME/secrets/setup"
umask 077
printf '%s' "$OPENROUTER_API_KEY" > "$BENCHY_HOME/secrets/setup/openrouter.key"
chmod 0600 "$BENCHY_HOME/secrets/setup/openrouter.key"
```

Use the reference `secret-file://secrets/setup/openrouter.key`.

Rules enforced by `benchy/secrets.py`:

- the path resolves inside `BENCHY_HOME`; `..` and symlinks that escape are
  rejected;
- the target must be a regular file;
- on POSIX, a group/world-readable file is tightened to `0600`; if that fails,
  the read is refused rather than trusted;
- writes are atomic (`O_EXCL` temp file, fsync, rename) in a `0700` directory.

Check it:

```bash
stat -c '%a %n' "$BENCHY_HOME/secrets/setup/openrouter.key"   # 600
curl -sS -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8787/api/v1/settings | jq '.key_store'
```

---

## 4. OS keyring (`keyring://`)

This is an **optional** feature. Benchy does not add `keyring` as a runtime
dependency; install it only if you want it:

```bash
# same environment as the benchy service
python -m pip install keyring
```

Backends:

| OS | Backend | Unlock |
|---|---|---|
| Linux desktop | Secret Service (GNOME Keyring / KWallet) | login session |
| macOS | Keychain | login keychain |
| Windows | Credential Manager | user login |

Store a value (the `keyring` CLI prompts; the value is not echoed):

```bash
keyring set benchy openrouter
```

or from Python:

```bash
python - <<'PY'
import keyring, getpass
keyring.set_password("benchy", "openrouter", getpass.getpass("key: "))
PY
```

Use the reference `keyring://benchy/openrouter`. The service name defaults to
`benchy`; override with `BENCHY_KEYRING_SERVICE` if you namespace per
environment.

Behaviour:

- package absent → `SecretError` telling you to install `keyring` or use
  `env://` / `secret-file://`. There is **no** silent fallback to an environment
  variable or a plaintext file.
- entry missing → empty value, surfaced as `key_present: false`.
- backend locked/unavailable → `SecretError` with the backend error; the API
  does not guess.

`GET /api/v1/settings` reports the backend class name and
`plaintext_fallback: false`; it never reports a key.

**Headless servers** generally have no unlocked Secret Service. Use
`secret-file://` with `0600`, or a systemd `EnvironmentFile`, instead of
fighting a keyring. This is a real limitation, not a bug.

---

## 5. Rotation

1. Update the source (environment file, secret file, or keyring entry).
2. Update the endpoint reference only if the *reference* changed
   (`POST /api/v1/endpoints/{id}:rotate-key` with `api_key_ref`).
3. No run restart is needed for the next gateway call. In-flight runs keep the
   value they already resolved; rotate between runs for a clean audit trail.
4. Old values do not appear in events, reports, or bundles, so there is nothing
   to scrub from evidence. The gateway transcript records the placeholder, not
   the key.

The UI/API can also rotate with a pasted value without touching the provider's
environment first:

```bash
# The value is read from stdin, not from argv/shell history.
printf '%s\n' "$NEW_KEY" | benchy models rotate-key \
  --endpoint-id mep_... --api-key-stdin --json
```

That writes `$BENCHY_HOME/secrets/endpoints/<endpoint_id>.key` atomically with
mode `0600` (directory `0700`) and stores
`secret-file://secrets/endpoints/<endpoint_id>.key`. Repeating the same value
is a no-op (`changed: false`). `DELETE /api/v1/endpoints/{id}/key` clears the
reference and removes that managed file; an external `env://`,
`secret://`, or `keyring://` source is left in place and the response says so.
Every mutation appends a value-free line to
`$BENCHY_HOME/audit/keys.jsonl`.

Before saving a key, `POST /api/v1/setup/provider:test-connection` (alias
`/models:test-connection`) validates the provider/model/base URL shape and
probes the catalog plus one minimal chat completion. It returns a classified
result (`unauthorized`, `forbidden`, `not_found`, `timeout`, `unreachable`,
`model_not_listed`, ...) and never renders the key back.

If you suspect a leak: rotate at the provider first, then in Benchy, then check
the reverse-proxy log and `BENCHY_HOME/audit/auth.jsonl`.

---

## 6. What is verified by tests

- `tests/benchy/test_benchy_security.py`
  - `secret-file` is `0600`/`0700`, loose modes are tightened, escape and
    symlink paths are rejected;
  - raw keys and unknown schemes are rejected;
  - `keyring://` fails honestly when the package is absent;
  - resolved values never appear in API responses or JSON logs;
- `tests/benchy/test_benchy_provider_check.py` — connection test classes
  (401/403/404/timeout/unreachable/model_not_listed), rotate/delete idempotency,
  the `0600` managed endpoint file, audit records, and a regression that scans
  responses, SQLite, logs, and audit for the pasted value;
- `tests/benchy/test_benchy_setup.py` — the wizard stores only a reference and
  a `0600` file;
- `tests/benchy/test_benchy_evidence.py` — bundle verification scans for
  configured values.

Run them from the repository root:

```bash
python -m pytest tests/benchy/test_benchy_security.py \
  tests/benchy/test_benchy_provider_check.py \
  tests/benchy/test_benchy_setup.py tests/benchy/test_benchy_evidence.py -q
```

---

## 7. Backup and migration

- Back up `BENCHY_HOME/secrets/` with the same care as the database. Restore
  with `0700` directories and `0600` files.
- A keyring entry is per OS user and per machine; export/re-enter it deliberately
  when moving hosts. Benchy cannot read another user's keyring.
- When migrating from `env://` to `secret-file://` or `keyring://`, update the
  endpoint reference and run a `benchy models probe` (or a one-task run) before
  a large run. `key_present: true` only means the reference resolves now.
