# Show HN: submission

Draft only. The human submits. Put the repo URL in the URL field and the body
below in the text field.

Title: **75 chars** (limit 80). Body: **1,180 chars** (limit 1,200).

HN does not render markdown and strips angle brackets, so the text below has
neither backticks nor `<...>`.

Frame rule: the title and first sentence are the **suite**, not the kernel. The
repository is named `evalops`; that name is explained once, late, and never
carries the pitch. Nothing here promises a hosted control plane or accounts.

---

## Title

Show HN: Benchy - a complete hands-off benchmarking suite for coding agents

---

## Body

benchy is a complete hands-off benchmarking suite for coding agents, and it runs locally: one web console, SQLite, no account, no telemetry. A repo URL goes in, verified evidence comes out, no human steps in between.

The smallest proof ships with it. benchy demo runs a fixture repo through onboarding gates, two tasks with two verifier repeats each, a planted OOM the runtime recovers, a report and a portable bundle. It exits 0 only if that bundle verifies offline: no API key, no network. A committed example verifies now: 14 artifacts, ok, unsigned.

Numbers: 7 of 10 target tasks have passed with a real model across 8 runs, and every one came from a hand-written run command against a pre-registered harness, so that measures how well we drive the tool, not the suite's zero-touch path on an unseen repo. Cost is UNKNOWN: the endpoint exposes no price, so it is never shown as $0.00. External onboarding: 0.

The repository is named evalops because the measurement kernel inside the suite lives at that path. Benchy is the product.

https://github.com/KhandelwalChirag/evalops

Harshest question about the evidence model welcome, and where onboarding would break on yours.

---

## Notes before posting

- Title must keep the `Show HN:` prefix or HN reclassifies it as a normal post.
- Post the URL in the URL field, not as the first line of the text. Duplicating
  the link in the text is fine but uses 47 of the 1,200 characters.
- The number is stated with its caveat in the same sentence ("...and every one
  came from a hand-written run command against a pre-registered harness, so that
  measures how well we drive the tool, not the suite's zero-touch path"). If you
  shorten the body, delete the whole sentence rather than the caveat.
- The unsigned example bundle is stated on purpose. v1 bundles may be unsigned
  (`benchy verify` returns `signature.status: "unsigned"`), and saying so first
  is cheaper than being caught.
- Likely first questions, with answers that exist in the repo:
  - "Does it need a paid API?" No. The demo runs on a fixture with no key
    (`README.md:60-61`, PR #143).
  - "Is there a hosted version / account?" No. Local-first: one web console,
    SQLite and files, no account, no hosted service, no telemetry
    (`README.md:7-8`, PR #143). A hosted control plane is later work, not shipped.
  - "Windows?" No native Windows; use WSL2 (`README.md`, install section).
  - "How is this not another benchmark runner?" The honest answer is the bundle
    and the denominator, not a leaderboard position. Cost status and exclusions
    are part of the record.
- Do not defend the 7-of-10 number as more than it is: 8 real-model PASS trials,
  7 distinct tasks, one model family, hand-written commands. See §S1 of
  `ops/reports/vision/2026-W49.md`.

## Sources

| # | Claim as written | Source |
|---|---|---|
| 1 | "a complete hands-off benchmarking suite for coding agents" | `ops/VISION.md` one-liner (PR #143); `ops/marketing/BRAND.md` positioning (PR #143); `README.md:3-5` (PR #143). |
| 2 | "it runs locally: one web console, SQLite, no account, no telemetry" | `README.md:7-8` (PR #143): "Local-first by default: one API, one worker, and a web console on your machine, SQLite and filesystem storage, no account, no hosted service, no telemetry"; `ops/VISION.md` "Today it is local-first". |
| 3 | "A repo URL goes in, verified evidence comes out, no human steps in between" | `ops/VISION.md` one-liner, scoped by that file's boundary: this cycle's "complete" is the local suite — `bash install.sh`, one command, a bundle `benchy verify` accepts offline. |
| 4 | "benchy demo runs a fixture repo through onboarding gates, two tasks with two verifier repeats each, a planted OOM the runtime recovers, a report and a portable bundle" | `README.md:58-60` (PR #143); `benchy/demo.py:51-100`. |
| 5 | "It exits 0 only if that bundle verifies offline: no API key, no network." | `benchy/cli.py:290-297`; `README.md:60-61` (PR #143). Re-ran 2026-12-08: `tests/benchy/test_benchy_e2e.py::test_full_acceptance_demo_from_repo_to_verified_bundle` (process runtime) passed in 5.3s; `tests/benchy/test_benchy_cli.py::test_cli_demo_and_offline_verify` passed in 5.8s. |
| 6 | "A committed example verifies now: 14 artifacts, ok, unsigned" | Re-ran 2026-12-08 against `docs/example-run/cargo-flight-dispatch-canary`: `{"artifacts_checked": 14, "errors": [], "ok": true, "manifest_digest": "1d173d81…65fe", "signature": {"ok": false, "status": "unsigned"}}`. |
| 7 | "7 of 10 target tasks have passed with a real model across 8 runs, and every one came from a hand-written run command against a pre-registered harness" | `ops/NORTH_STAR.md:8`; `ops/reports/daily/2026-12-08.md:121-127`; caveat: `ops/reports/vision/2026-W49.md` §S1. |
| 8 | "that measures how well we drive the tool, not the suite's zero-touch path on an unseen repo" | `ops/reports/vision/2026-W49.md` §S1, verbatim: "The metric currently measures the team's ability to write commands, not the product's ability to onboard an unseen repo." |
| 9 | "Cost is UNKNOWN: the endpoint exposes no price, so it is never shown as $0.00" | `ops/NORTH_STAR.md:43-44`; `README.md:25-29` (cost is `KNOWN`, `KNOWN_FREE`, or `UNKNOWN`). |
| 10 | "External onboarding: 0" | `ops/NORTH_STAR.md:12`; GitHub API 0 stars, 0 forks on 2026-12-08. |
| 11 | "The repository is named evalops because the measurement kernel inside the suite lives at that path. Benchy is the product." | `ops/VISION.md` "One product, two parts"; `docs/benchy/18-glossary.md:8`; `README.md:8-11` (PR #143). |
