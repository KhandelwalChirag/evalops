# X thread: benchy is public

Draft only. The human posts this from the personal account. Do not edit the
numbers; each one is traceable in the sources section at the bottom.

Send as a 5-post thread, post 1 first. Post 1 stands alone: it names the product,
says what it is, scopes it to the machine it runs on, and carries the link.

Frame rule for this thread: the product is **benchy, a complete hands-off
benchmarking suite**. `evalops` is the measurement kernel inside it, and its name
appears once, only to explain why the repository is called that. Nothing here
promises a hosted control plane or an account.

---

## Post 1 of 5

```
benchy is public: a complete hands-off benchmarking suite for coding agents.

Runs locally: repo URL in, it onboards the repo, gates its harness, runs the benchmarks, writes a portable bundle. No human step in between.

MIT: https://github.com/KhandelwalChirag/evalops
```

`wc -c`: 268 chars (limit 280). Count is for the post text with its newlines;
copying from the fence adds one trailing newline, which still leaves headroom.

---

## Post 2 of 5

```
The smallest proof ships with it. benchy demo takes a fixture repo through onboarding gates, 2 tasks with 2 verifier repeats each, a planted OOM the runtime recovers, a report, a bundle.

It exits 0 only if the bundle verifies offline. No key, no network.
```

`wc -c`: 255 chars (limit 280)

---

## Post 3 of 5

```
A result is only useful if a skeptic can re-check it.

Each run exports a content-addressed bundle: one manifest digest, a hash per artifact. benchy verify recomputes both from the files alone.

The committed example verifies right now: 14 artifacts, ok.
```

`wc -c`: 254 chars (limit 280)

---

## Post 4 of 5

```
Where the numbers stand: 7 of 10 target tasks have PASSed with a real model over 8 runs — but every one came from a hand-written run command against a pre-registered harness, so it measures our team, not the suite's zero-touch path.
```

`wc -c`: 232 chars (limit 280)

---

## Post 5 of 5

```
What is not proven:

- 0 external repos onboarded, 0 case studies
- cost: the endpoint exposes no price, so it is UNKNOWN, never $0.00
- the 7-of-10 target still needs 3 authored tasks

If you run coding agents, tell me where onboarding breaks on your repo.
```

`wc -c`: 257 chars (limit 280)

---

## Notes before posting

- Post 1 is the only place the repo link appears. Do not move the link into a
  reply; the announcement post has to stand alone.
- Post 4 is the only quantitative claim, and the caveat is inside the same
  sentence on purpose. That number came from hand-written `benchy run start`
  commands against a pre-registered harness (`ops/reports/vision/2026-W49.md`
  §S1), so it measures the team, not the suite's zero-touch path. Do not split
  the sentence, do not add "70% success", and do not call it a benchmark result.
- Do not add a hosted control plane, pairing, sync, or accounts. None of that is
  in the tree (`benchy/nodes.py` is local scheduling and SSH placement only).
- Do not add a cost figure or "free". There is no price on the endpoint.
- `evalops` is named once, in the Show HN body, to explain the repository name.
  It never gets a post of its own here. If someone asks why the repo is called
  `evalops`, answer: "The repo is named evalops because the measurement kernel
  inside the suite lives at that path. Benchy is the product."
- The "1,017 tests" line from the first draft is dropped on purpose: it is a
  passing count from a run that also had 3 failures and 2 skips, and it proves
  nothing about the hands-off path.

## Sources

Every claim above, with the line it came from.

| # | Claim as written | Source |
|---|---|---|
| 1 | "benchy is public" | Card: "The repository is PUBLIC as of 2026-12-08 13:58 IST". Re-checked 2026-12-08: GitHub API `KhandelwalChirag/evalops` returns `"private": false`, `"visibility": "public"`. |
| 2 | "a complete hands-off benchmarking suite for coding agents" | `ops/VISION.md` one-liner (PR #143): "Benchy is a **complete hands-off benchmarking suite** for coding agents"; `ops/marketing/BRAND.md` positioning (PR #143); `README.md:3-5` (PR #143): "**A complete hands-off benchmarking suite for coding agents.**" |
| 3 | "Runs locally: ... " | `README.md:7-8` (PR #143): "Local-first by default: one API, one worker, and a web console on your machine, SQLite and filesystem storage, no account, no hosted service, no telemetry"; `ops/VISION.md` "Today it is local-first". |
| 4 | "repo URL in, it onboards the repo, gates its harness, runs the benchmarks, writes a portable bundle" | `ops/VISION.md` one-liner ("point it at a repository, pick benchmarks and models, and get verified evidence you can check offline"); `README.md:3-5`; entrypoint `benchy handoff evaluate` (`benchy/cli.py:1574-1580`: "clone, gate, freeze, plan, run, repair, and verify a repo"); the same path runs end to end in `benchy demo` (`benchy/demo.py:37-100`). |
| 5 | "No human step in between" | `ops/VISION.md` one-liner ("with no human step in between"), scoped by that file's own boundary: this cycle's "complete" is the local suite, `<bash install.sh>` → one command → verified bundle. |
| 6 | "MIT" | `LICENSE:1` ("MIT License"); GitHub API `"license": "MIT"`. |
| 7 | "benchy demo takes a fixture repo through onboarding gates, 2 tasks with 2 verifier repeats each, a planted OOM the runtime recovers, a report, a bundle" | `README.md:58-60` (PR #143): "A fixture repository goes through onboarding gates, two tasks with two verifier repeats each, a planted OOM that Guardian recovers, a report, and a portable evidence bundle"; parameters in `benchy/demo.py:51-100` (`task_count=2`, `verification={"repeats": 2}`, injected `oom`). |
| 8 | "It exits 0 only if the bundle verifies offline. No key, no network." | `benchy/cli.py:290-297`: `verify_bundle(...).ok` else `return EXIT_FAILED_MEASUREMENT`; `README.md:60-61`: "the command exits `0` only if the bundle verifies. No key and no network are needed." Re-ran here 2026-12-08: `tests/benchy/test_benchy_e2e.py::test_full_acceptance_demo_from_repo_to_verified_bundle` (process runtime) passed in 5.3s; `tests/benchy/test_benchy_cli.py::test_cli_demo_and_offline_verify` passed in 5.8s. |
| 9 | "content-addressed bundle: one manifest digest, a hash per artifact ... benchy verify recomputes both from the files alone" | `AGENTS.md:15` ("Evidence is content-addressed and verifiable offline"); `README.md` verify section; `docs/benchy/18-glossary.md:8` (`evalops` = the measurement kernel: task, recipe, trial, verifier, gateway, evidence). |
| 10 | "The committed example verifies right now: 14 artifacts, ok" | Re-ran 2026-12-08 in this checkout: `benchy verify docs/example-run/cargo-flight-dispatch-canary --json` → `{"artifacts_checked": 14, "errors": [], "ok": true, "manifest_digest": "1d173d81…65fe", "signature": {"ok": false, "status": "unsigned"}}`. |
| 11 | "7 of 10 target tasks have PASSed with a real model over 8 runs — but every one came from a hand-written run command against a pre-registered harness" | Number: `ops/NORTH_STAR.md:8` ("7 (2026-12-05, `run_ac8f715f738b8e0b`)"); `ops/reports/daily/2026-12-08.md:121-127` (8 real-model PASS trials, 7 distinct tasks). Caveat: `ops/reports/vision/2026-W49.md` §S1 — every PASS came from a card body containing a hand-written `benchy run start ... --tasks <one task>` against a pre-registered harness; "the metric currently measures the team's ability to write commands, not the product's ability to onboard an unseen repo." |
| 12 | "cost: the endpoint exposes no price, so it is UNKNOWN, never $0.00" | `ops/NORTH_STAR.md:43-44` ("Cost is `UNKNOWN` — the endpoint exposes no price, and it was not rendered as $0.00"); `README.md:25-29` (cost is `KNOWN`, `KNOWN_FREE`, or `UNKNOWN`). |
| 13 | "0 external repos onboarded, 0 case studies" | `ops/NORTH_STAR.md:12` ("External proof | ... | 0 (2026-12-02)"); GitHub API 0 stars, 0 forks on 2026-12-08. |
| 14 | "the 7-of-10 target still needs 3 authored tasks" | `ops/NORTH_STAR.md:90-91` ("The 10 target is unreachable from this inventory: 3 more tasks must be authored"). |
