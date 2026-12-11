# LinkedIn post: benchy is public

Draft only. The human posts this from the personal account. Plain text: LinkedIn
does not render markdown, so the text below has no backticks or code formatting.

Length: **177 words** (target 120-180). Hashtags: **2**.

Frame rule: the product is **benchy, a complete hands-off benchmarking suite**.
`evalops` is named once, as the measurement kernel inside the suite, because the
repository is named that. No hosted control plane, no accounts, no sync.

---

## Post text

Today benchy is public: a complete hands-off benchmarking suite for coding agents. https://github.com/KhandelwalChirag/evalops

It runs locally: one web console, SQLite, no account, no telemetry. A repo URL goes in, verified evidence comes out with no human step: benchy onboards the repo, gates its harness, runs the benchmarks, writes a portable bundle that benchy verify re-checks offline.

Smallest honest proof: benchy demo takes a fixture repo through onboarding gates, two tasks with two verifier repeats, a planted OOM the runtime recovers, a report and a bundle, exiting 0 only if that bundle verifies.

Numbers, caveat attached: 7 of 10 target tasks have passed with a real model across 8 runs, but every pass came from a hand-written run command against a pre-registered harness, so it measures how well we drive the tool, not the zero-touch path on an unseen repo.

The repo is named evalops because that is the measurement kernel inside the suite; benchy is the product. External proof: 0 repos, 0 case studies. MIT. If you run coding agents, tell me where onboarding breaks.

#codingagents #evals

---

## Notes before posting

- The link on line 1 is the only link. Do not add a second one; LinkedIn suppresses
  reach on posts with outbound links, and the link already carries the repo.
- Keep the number inside its caveat. "7 of 10 target tasks ... but every pass came
  from a hand-written run command against a pre-registered harness" is one
  sentence: it is a task count, not a benchmark count, not a success rate, and
  not a measurement of the suite's zero-touch path
  (`ops/reports/vision/2026-W49.md` §S1). If the sentence has to be cut, cut the
  number entirely rather than the caveat.
- Do not add a cost number. There is no price on the endpoint; unknown is the
  record.
- Do not add a hosted dashboard, account, or sync. The local web console is what
  ships.
- The repo is named `evalops`. Do not lead with that name, and do not make it the
  subject of a sentence other than the naming one.

## Sources

| # | Claim as written | Source |
|---|---|---|
| 1 | "Today benchy is public: <URL>" | Card: "The repository is PUBLIC as of 2026-12-08 13:58 IST: https://github.com/KhandelwalChirag/evalops". Re-checked 2026-12-08: GitHub API `"private": false`, `"visibility": "public"`. |
| 2 | "a complete hands-off benchmarking suite for coding agents" | `ops/VISION.md` one-liner (PR #143); `ops/marketing/BRAND.md` positioning (PR #143); `README.md:3-5` (PR #143). |
| 3 | "It runs locally: one web console, SQLite, no account, no telemetry" | `README.md:7-8` (PR #143): "Local-first by default: one API, one worker, and a web console on your machine, SQLite and filesystem storage, no account, no hosted service, no telemetry"; `ops/VISION.md` "Today it is local-first". Hosted control plane is explicitly out of scope this cycle (`ops/VISION.md`, "What 'complete' means this cycle"). |
| 4 | "A repo URL goes in, verified evidence comes out with no human step: benchy onboards the repo, gates its harness, runs the benchmarks, writes a portable bundle that benchy verify re-checks offline" | `ops/VISION.md` one-liner; `README.md:3-5`; entrypoint `benchy handoff evaluate` (`benchy/cli.py:1574-1580`); offline verification `README.md` verify section and `AGENTS.md:15`. |
| 5 | "benchy demo takes a fixture repo through onboarding gates, two tasks with two verifier repeats, a planted OOM the runtime recovers, a report and a bundle, exiting 0 only if that bundle verifies" | `README.md:58-60` (PR #143); `benchy/demo.py:51-100`; `benchy/cli.py:290-297` (`verify_bundle(...).ok` else `EXIT_FAILED_MEASUREMENT`). Re-ran 2026-12-08: `tests/benchy/test_benchy_e2e.py::test_full_acceptance_demo_from_repo_to_verified_bundle` (process runtime) passed in 5.3s. |
| 6 | "7 of 10 target tasks have passed with a real model across 8 runs, but every pass came from a hand-written run command against a pre-registered harness" | `ops/NORTH_STAR.md:8`; `ops/reports/daily/2026-12-08.md:121-127`; caveat: `ops/reports/vision/2026-W49.md` §S1. |
| 7 | "it measures how well we drive the tool, not the zero-touch path on an unseen repo" | `ops/reports/vision/2026-W49.md` §S1, verbatim: "The metric currently measures the team's ability to write commands, not the product's ability to onboard an unseen repo." |
| 8 | "The repo is named evalops because that is the measurement kernel inside the suite" | `ops/VISION.md` "One product, two parts"; `docs/benchy/18-glossary.md:8`; `README.md:8-11` (PR #143): "The measurement kernel inside the suite ... is the `evalops` package that ships with it; it is one component, not a separate product to adopt." |
| 9 | "External proof: 0 repos, 0 case studies" | `ops/NORTH_STAR.md:12`; GitHub API 0 stars, 0 forks on 2026-12-08. |
| 10 | "MIT" | `LICENSE:1`; GitHub API `"license": "MIT"`. |
