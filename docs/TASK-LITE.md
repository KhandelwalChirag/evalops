# task-lite: three read → derive artifact tasks

`benchy/fixtures/task-lite/` is a data-only benchmark suite (`task-lite@1.0.0`)
of three small artifact tasks. Each one puts input files in the image and scores
a file the agent has to *derive* from them:

| Task | Inputs in `/workspace` | Artifact | Gold |
|---|---|---|---|
| `sum-two-files` | `a.txt` = `17`, `b.txt` = `25` | `sum.txt` | `42` |
| `count-lines` | `log.txt` = `alpha`/`beta`/`gamma` | `lines.txt` | `3` |
| `merge-json-keys` | `left.json` = `{"a": 1}`, `right.json` = `{"b": 2}` | `merged.json` | `{"a": 1, "b": 2}` |

All three use `python:3.12-slim`, `workdir: /workspace`, no network, 1 CPU /
512 MB, `verification.mode: "artifact"` with `python verify.py`, and one gold
artifact. Nothing in `benchy/benchmarks.py` changes: the suite is registered
from its directory with `register_local_suite`.

## Why these and not the greeting fixture

The harness-matrix greeting task asks for a constant, so it can be passed
without reading anything. These three cannot:

- `sum-two-files` rejects `17` (only `a.txt` read), `25` (only `b.txt`) and
  `43` (a constant that never read either file).
- `count-lines` rejects `4` (the trailing newline counted as a line) and an
  echoed copy of `log.txt`.
- `merge-json-keys` rejects `{"a": 1}` and `{"b": 2}` (one half copied) and
  `{"a": 1, "b": 2, "c": 3}`.

The verifiers accept the gold content plus **one** trailing newline and nothing
else: two trailing newlines, CRLF, leading/trailing spaces, an empty file and a
missing file all fail with `FAIL: …` and a non-zero exit. `merge-json-keys`
parses with `json.loads` and compares the object, so key order and whitespace
are free but the key set and values are not.

## Register and health-gate

Register from the stable checkout, never from a worktree: the benchmark and
benchmark-version ids are derived from the suite **path** and version, so a
worktree path pins the row to a directory that later disappears.

```bash
cd /mnt/c/Users/hkhan/evalops-ns-run
git fetch -q origin && git merge --ff-only origin/master
cd /mnt/c/Users/hkhan/evalops
.venv/bin/benchy benchmarks register --name task-lite \
  --source /mnt/c/Users/hkhan/evalops-ns-run/benchy/fixtures/task-lite \
  --version 1.0.0 --license internal --json

.venv/bin/benchy benchmarks health \
  --benchmark-id <bmk_… from register> --version 1.0.0 --repeats 3 --json
```

A task is `healthy` only when its environment digests match twice, its gold
artifact passes the verifier on all three repeats, and the untouched (empty)
workspace fails. A failed task is dropped or fixed as a new card — the verifier
is never weakened to make health green.

`register_local_suite` keys the `bmkv_` row on path + version, so editing a task
without bumping `suite.json` `version` rewrites the previous row in place.

## Provenance

These are bench-authored fixture tasks, not tasks from an external benchmark; PASS lines must say so.

`tests/benchy/test_task_lite_fixtures.py` is the contract: suite membership,
artifact mode, gold/verifier agreement, one-newline tolerance, and rejection of
the missing artifact and of each underived constant above.
