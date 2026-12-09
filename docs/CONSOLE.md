# The web console, screen by screen

`benchy up` serves the API, the worker, and the web console at
`http://127.0.0.1:8787/`. The console is a dependency-free single-page app in
[`benchy/web`](../benchy/web) that uses only `/api/v1`; it has no build step and
no runtime dependency.

| | |
|---|---|
| ![Home](benchy/images/home.png) | ![Guided setup](benchy/images/guided-setup-review.png) |
| **Home** — the promise, live trust strip, recent runs, demo. | **Guided setup** — repository, benchmark, model, assistant, review, proven task rows, and concurrency provenance. |
| ![Run console](benchy/images/guided-run.png) | ![Evidence](benchy/images/guided-evidence.png) |
| **Run console** — status, score, exclusions, retries, spend, Guardian/issues, system health, live tabs. | **Evidence** — bundle verification, digest, content-addressed artifacts, and hashes. |

![Guided setup: review, async onboarding phases, completed run, verified evidence](benchy/images/guided-setup-flow.gif)

The walkthrough that produces those screens is
[`QUICKSTART.md`](QUICKSTART.md) §4.

## What the console includes

- onboarding wizard with gate checklist and report;
- live run console: KPI strip, trial grid, event timeline, SSE live terminal;
- trial drawer: overview, terminal, transcript, verifier repeats, files, events,
  recovery/attempts/checkpoints;
- evidence viewer with hashes, downloads, and bundle verification;
- markdown/JSON/HTML report;
- paired run comparison with unpaired tasks called out;
- benchmark, model, harness, agent, and settings pages;
- keyboard escape/overlay behavior, responsive layout, reduced-motion support.

Screenshots are captured from real runs; the demo bundle they reference is
committed under [`example-run`](example-run/cargo-flight-dispatch-canary).
