# CLI reference

`benchy` is one binary with two kinds of commands:

- **local** commands work without a running API (`init`, `demo`, `verify`,
  `worker`, `doctor`, `dashboard`, and `clean`);
- **API-backed** commands talk to a running `benchy up` at
  `http://127.0.0.1:8787` by default (`--url` to override).

Every command that returns data also accepts `--json`. `--home` overrides
`BENCHY_HOME` and means the same thing everywhere: the state directory this
invocation is about. On the local commands it selects that directory; on the
API-backed commands it is a claim about which server must answer, so it is
never silently dropped. The serving process reports the home and database it
answers for in `GET /api/v1/health` (local-open mode only — with
`BENCHY_AUTH_TOKEN` set the identity stays on the authenticated `GET /settings`),
and a command whose named home is not the one being served exits `2` with a
`HOME_MISMATCH` message naming both homes instead of printing another
instance's runs. Point `--url` at that home's server, or drop `--home`/unset
`BENCHY_HOME` to accept the server on the URL as it is. A server that answers
`/health` without reporting its home (too old to know) cannot be checked; that is
a warning on stderr, not a silent pass — while a server that does not answer at
all is reported by the command's own error (`3`/`4`), with no claim about what it
would have reported. `benchy run list`, `benchy settings`, and `benchy health` all
name the server that answered (`url`); `run list`/`settings` add the home and
database, and `health` carries them in local-open mode. Where the identity could
not be read — no answer at all, or an answer that names no home — the home is
reported as `unknown`, never as an empty string. Exit codes are
stable: `0` success, `1` failed measurement or failed verification, `2`
usage/API error (including `HOME_MISMATCH`), `3` infrastructure
error, `4` reachable but not healthy (`benchy health` got an answer that was not
`status: "ok"`) or a refused handoff (`benchy handoff evaluate` printed a
`BLOCKED`/`UNSUPPORTED` verdict). `benchy ci` returns nonzero if any scored trial
failed, anything was excluded, evidence is missing, or the bundle does not verify.

Run `benchy <command> --help` for the exact flags of any command; a parent
command with no action prints its own usage and exits `2`.

## Start and inspect

```text
benchy up [--host H] [--port P] [--open] [--log-level L]   # API + worker + web
benchy dashboard [--open] [--json]    # print/open the live dashboard URL
benchy worker                         # run a durable worker process separately
benchy init                           # create local state and built-in fixtures
benchy doctor [--json]                # first-run prerequisite checks (exit 1 on a failed requirement)
benchy health [--json]                # API health: 0 ok, 2 home mismatch, 3 unreachable, 4 degraded
benchy settings [--json]              # runtime settings
```

## Accept, verify, and clean

```text
benchy demo [--timeout S] [--json]    # full acceptance demo; exits 0 only if the bundle verifies
benchy verify BUNDLE [--json] [--no-secret-scan]
benchy ci RUN_ID [--json]             # strict CI exit code for a completed run
benchy clean --dry-run [--json]       # inspect retention; never deletes
benchy clean --yes [--runs --artifacts --images --containers]
                                      # delete stale runs/artifacts/images/containers
benchy clean ... [--older-than 30d] [--keep-last N]
```

What `benchy clean` never deletes is in [`RETENTION.md`](RETENTION.md).

## Runs

```text
benchy run start --harness ID --benchmark ID --tasks a,b --model MODEL
                 [--trials N] [--repeats N] [--concurrency N]
                 [--max-usd X] [--max-prompt-tokens N] [--max-completion-tokens N]
                 [--max-seconds S] [--wait] [--verify]
benchy run preflight --benchmark ID --tasks a,b --model MODEL   # full vs subset cost
benchy run watch RUN
benchy run list / show / report / verify
benchy run pause / resume / cancel
benchy run retry RUN --trial TRIAL
```

## Onboarding and catalogs

```text
benchy harness scan --repo URL [--commit SHA] [--subdir DIR] [--family F] [--freeze]
benchy harness list / show / freeze
benchy benchmarks list / register / health
benchy models list / probe / test-connection / preflight / endpoint
benchy models rotate-key / delete-key
benchy agents list
```

## Repo handoff

```text
benchy handoff evaluate --repo URL_OR_PATH [--commit SHA] [--arm BENCHMARK_VERSION_ID:MODEL,...]
benchy handoff checkpoints RUN
benchy handoff repair RUN
```

`handoff evaluate` is the one-call path: clone → scanner → nine gates → freeze →
health → plan → run → verifier repeats → bounded repair → offline bundle verify.

## Providers and nodes

```text
benchy providers check / list
benchy nodes list / drain / preempt
benchy autoscale status / tick
```

These expose the execution-provider seams (Docker is the only live local
provider; remote providers need credentials and are not part of the v1
delivery). Status and limits: [`LIMITATIONS.md`](LIMITATIONS.md).
