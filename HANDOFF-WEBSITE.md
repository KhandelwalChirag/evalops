# Benchy website handoff — 2026-11-13

**Status:** post-QA; website Phase 1 built (uncommitted).
**Priority for the next session:** the public website and product-console entry experience.
**Do not start infra work** (Modal, Postgres/S3, OTel collector, multi-tenancy, billing) until the website/OSS milestone is done.

> **Implementation update — 2026-11-13.** Phase 1 shipped in `website/` as plain
> static HTML/CSS/JS (no build step, no external assets): landing, how-it-works,
> verified demo, benchmarks, docs (quickstart + evidence + CLI/API), changelog,
> and 404. The demo is a real `benchy demo` run rendered from its report JSON,
> with the 18-artifact bundle downloadable and offline-verifiable. Internal links
> and fragments were checked; layout has no horizontal overflow at 320/390/768/
> 1440 px; no page/console errors in headless Chromium. The site has a
> dependency-free motion layer (custom cursor, ticker, tilt, count-up, spotlights)
> that disables under `prefers-reduced-motion`. **Phase 2 console entry
> UX, deployment, and the GitHub CTA remain open** (repo is still private). See
> [`website/README.md`](website/README.md) for structure, preview, and demo-refresh
> instructions.

---

## 0. Where the product is

- Product: **Benchy v2.0.0** + real-harness QA fixes.
- Repo: `/mnt/c/Users/hkhan/evalops`.
- Master before this handoff: `c309dfd` (`Benchy QA: real-harness onboarding, v1 verification wiring, checkpoints, observability, and UX fixes`).
- Full suite: **486 passed, 1 skipped**.
- Docker demo: **COMPLETED 2/2**, bundle verified.
- Real Terminal-Bench health through Benchy: **healthy**, gold 3/3 PASS.
- Real v1 mini-swe-agent run (`final-real-mini-swe`): **scored FAIL 0/1**, 0 exclusions, 913.6s, bundle verified, cost `unknown` (30 unknown-price calls), `harness_commit: mini-swe-agent==2.4.6`.
- Real Benchy Aider run on `session-window-debug`: **scored FAIL 0/1**, 1 real model call, 0 exclusions, bundle verified.
- Oracle Terminal-Bench run: **PASS 12.7s**.
- All original QA issues (#1–#24) are closed. **#24** is fixed: CLI node preempt
  asks the owning worker to checkpoint through a durable request
  (`benchy nodes preempt --checkpoint-timeout`), and reports an explicit
  `unavailable` outcome when no live worker can capture one. See
  [`docs/RECOVERY.md`](docs/RECOVERY.md).

> The real runs prove the pipeline works, but every real agent run is currently a FAIL. The next product proof is a **real agent PASS** on a healthy, easier task with a stronger model.

---

## 1. Current web surfaces

There are **two disconnected web surfaces** today.

### 1.1 Product console (working, local)

- Code: `benchy/web/` (`index.html`, `assets/app.js`, `assets/styles.css`).
- Served by `benchy up` at `http://127.0.0.1:8787/`.
- Dependency-free vanilla ES modules, hash router, REST + SSE.
- API docs at `/docs`.

Top nav currently:

`Overview · Runs · Onboard · Handoff · Benchmarks · Models · Harnesses · Agents · Settings`

Primary actions:

- **New run** (top-right).
- **Run demo** on Overview/Runs when empty.
- **Connect a repository** on Onboard.
- **Handoff** for repo → gates → freeze → run → repair → verify.

### 1.2 Legacy public site (stale, do not extend)

- `site/` contains older **evalops-branded** static pages:
  - `site/index.html` (`evalops — Trustworthy benchmark ops...`)
  - `site/how-it-works.html`
  - `site/docs.html`
  - `site/dashboard.html`
  - `site/style.css`, fonts, `site.json`, `site/runs/`
- It is not linked from the Benchy app, not Benchy-branded, and not deployed as the current product site.
- Treat it as legacy reference only. The public website should be a fresh Benchy-branded build.

---

## 2. How a user navigates today

### Start paths

1. **Demo**
   - Overview or Runs → “Run the 2-task demo” → `POST /demo/run`.
   - Fast fixture run; not a real benchmark.

2. **Handoff (flagship)**
   - `#/handoff` → repo URL, commit/subdir, family hint, benchmark version, task subset, model arms, trials/repeats/timeout, auto-repair/auto-verify → `POST /handoff/evaluate` with `wait:false` → poll run → links to run/report/checkpoints.

3. **Manual onboarding**
   - `#/onboard` → repo URL/commit/family → scan → gates → freeze → “Create a run”.

4. **New run**
   - `#/new-run` → choose frozen harness, benchmark, tasks, model, trials/repeats/concurrency/budget → build plan → start → redirect to run page.

### Monitor paths

Run page (`#/runs/:id`):

- status/progress/scored/excluded/retries/spend/tokens
- tabs: **Overview, Trials, Timeline, Live terminal, Evidence, Checkpoints, Report**
- SSE live updates
- trial grid → drawer with **Overview, Terminal, Transcript, Verifier, Files, Events, Recovery, Checkpoints**
- actions: **Verify evidence**, **Repair**, **Pause/Resume/Cancel**, retry trial
- report downloads and offline bundle verification
- `#/compare` for paired runs

### Current UX gaps

- Four different starting points; no single guided path.
- Too many top-level nav items for a first-time user.
- No first-run checklist (Docker, endpoint, harness, benchmark, run).
- No public landing page or hosted docs.
- No “try a sample run without installing”.
- Public `site/` still says evalops.
- Product console is local-only by default; auth is opt-in via `BENCHY_AUTH_TOKEN`.
- Monitoring is strong but dense; no alerts/notifications when a run finishes.

---

## 3. Recommended website strategy

### Phase 1 — Public Benchy website (start here)

Build a fresh static site with:

- `/` landing page
- `/how-it-works`
- `/docs` (quickstart + guides)
- `/demo` (read-only seeded run)
- `/benchmarks`
- `/changelog` (or `/roadmap`)
- GitHub CTA + “Install locally”

Landing content:

1. Hero: **“Repo in. Defensible verdict out.”**
2. 30–60s demo/GIF.
3. One-command quickstart.
4. Four-step flow: clone → scan/gate → run → verify.
5. Trust blocks: isolated verifier, denominator integrity, cost truth, portable evidence.
6. Supported harnesses: Aider, OpenCode, mini-swe-agent.
7. Real sample report/bundle.
8. Open-source/local-first statement.
9. Clear distinction: local OSS now, hosted service later.

Docs MVP:

- Install + Docker requirements
- `benchy init` / `benchy up` / `benchy demo`
- Harness onboarding
- Run a benchmark
- Monitor a run
- Evidence + offline verify
- Checkpoints/repair
- Self-hosting/settings
- CLI reference
- API reference

### Phase 2 — Product-console entry experience

- Make **Handoff** the primary “Run a benchmark” path.
- Reduce nav to primary: **Runs · New run · Onboard · Docs**; move Benchmarks/Models/Harnesses/Agents under a secondary “Catalog” menu.
- Add a first-run checklist:
  1. Docker reachable
  2. Model endpoint + key
  3. Harness scanned/frozen
  4. Benchmark registered/healthy
  5. First run started
- After start, land directly on the run page.
- Add a clear “what is happening now” status, ETA, and cost.
- Keep advanced pages, but secondary.

### Phase 3 — Hosted demo / optional SaaS

- A read-only hosted demo with seeded runs is the best marketing asset.
- A real hosted execution service needs auth, tenancy, storage, billing, and abuse controls — later, only on demand.

---

## 4. Website tech recommendation

- Public site: static **Astro** or plain HTML/CSS. It can be a separate `website/` directory.
- Keep the product console dependency-free (`benchy/web`); do not add a build step to it.
- Node is not installed in WSL; Windows Node is available at
  `/mnt/c/Program Files/nodejs/node.exe`. If a build step is used, install Node in WSL or build via Docker.
- Deploy to Cloudflare Pages, Vercel, or GitHub Pages.
- Keep the site fast, mobile-first, and privacy-friendly (no tracking by default).

Suggested route structure:

```
website/
  src/pages/index.astro
  src/pages/how-it-works.astro
  src/pages/docs/[...slug].astro
  src/pages/demo.astro
  src/pages/benchmarks.astro
  src/content/docs/*.md
  public/screenshots/*.png
  public/demo/*.json
```

Alternatively, plain static HTML is acceptable for Phase 1 if it ships faster.

---

## 5. Demo strategy

Best first version: a **read-only seeded demo**, no backend.

- Generate a small completed run with `benchy demo` or a real Aider run.
- Export the report JSON/Markdown and a few evidence artifacts into `website/public/demo/`.
- Add a demo page that renders:
  - score + denominator
  - trial results
  - verifier repeats
  - cost truth
  - event timeline
  - “verified bundle” badge
- Do not commit large real bundles or secrets. Use a fixture/demo run.

Later: a hosted read-only server with seeded SQLite if the static demo is insufficient.

---

## 6. Acceptance criteria for the website milestone

A visitor can:

1. Understand what Benchy does in **10 seconds**.
2. See a real/sample run and verified evidence **without installing**.
3. Copy one command and get the local demo running in **under 5 minutes**.
4. Find setup, onboarding, and verification docs without asking.
5. Understand it is local-first/open source, not a leaderboard or hosted SaaS yet.
6. Use the site on mobile without layout or navigation problems.

The product console should have:

- one obvious primary action
- a first-run checklist
- a clear empty state
- a run page that is the default destination after start
- no fake data or dead buttons

---

## 7. Repo map / commands

```bash
cd /mnt/c/Users/hkhan/evalops
source .venv/bin/activate          # or use .venv/bin/python directly
benchy up                          # http://127.0.0.1:8787
benchy demo                        # fixture acceptance run
benchy handoff evaluate --repo fixture://demo-harness --json
benchy run report --help
pytest -q
pytest tests/benchy -q
```

- Main app: `benchy/`
- Product console: `benchy/web/`
- Legacy public site: `site/`
- Docs: `README.md`, `docs/benchy/`, `docs/TRUST.md`, `docs/LIMITS.md`
- QA evidence/logs from this session: `/tmp/opencode/benchy-qa/`
- Feature worktrees: `/mnt/c/Users/hkhan/evalops-qa/*` (branches already merged; safe to remove after review)
- Real Terminal-Bench checkout used for QA:
  `/tmp/opencode/benchy-qa/terminal-bench/tasks/session-window-debug`
  (temporary; re-clone if missing)
- `.env` in the main repo has `OPENROUTER_*` and `NVIDIA_NIM_*` keys. Never commit it.

When running from a worktree with the main venv:

```bash
cd /mnt/c/Users/hkhan/evalops-qa/<branch>
PYTHONPATH=$PWD /mnt/c/Users/hkhan/evalops/.venv/bin/python -m pytest ...
PYTHONPATH=$PWD /mnt/c/Users/hkhan/evalops/.venv/bin/python -m benchy ...
```

---

## 8. Gotchas / known state

- **Onboarding `auto` requires Docker** when Docker is available; it fails closed without Docker unless `BENCHY_RUNTIME=process` is explicit.
- Docker agent gateway reachability is preflighted per trial, but keep an eye on Docker Desktop/WSL route flakiness. Failures are classified `INFRA_MODEL` and retried boundedly.
- Aider source installs use a `MANIFEST.in` fallback when the agent image lacks git.
- OpenCode HEAD declares `2.3.0`, which is not published on npm. Use `v1.19.5` for a green scan; HEAD fails closed.
- `session-window-debug` is a hard task; use a simpler healthy Terminal-Bench task for the first real agent PASS.
- `benchy run report --format md/html` and `run start --wait --json` are fixed.
- Docker checkpoints now capture real `fsdiff` workspace payloads (including task `/app` workdirs).
- `site/` is legacy evalops content — do not present it as the Benchy website.
- Issue #24 is fixed: CLI preempt from a separate process captures a `MID_TRIAL`
  checkpoint through the worker when one is alive, and otherwise requeues with
  an explicit "no checkpoint captured" reason. Mid-trial resume is still not
  implemented, so a preempted trial always restarts clean — see
  [`docs/RECOVERY.md`](docs/RECOVERY.md).

---

## 9. Suggested first tasks for the next agent

1. **Create `website/`** and build the landing page (Benchy brand, hero, quickstart, trust blocks, GitHub CTA).
2. **Write the docs MVP**: install, quickstart, onboarding, runs, evidence, self-hosting, CLI/API.
3. **Make a static sample-run demo** from `benchy demo` or a small real run; link it from the landing page.
4. **Simplify the product console**: primary nav, first-run checklist, Handoff-first CTA, run page as default.
5. **Deploy** the public site (Cloudflare Pages/Vercel/GitHub Pages) once the repo is public.
6. **Get one real agent PASS** on an easier healthy task and add it to the site as a real example.
7. Before making the repo public: scan the full git history for secrets, add CONTRIBUTING/SECURITY/CODE_OF_CONDUCT, issue/PR templates, and release/tag `v2.1.0`.

---

## 10. Open decisions

- Domain/brand (`benchy.dev`? another domain?).
- Public site stack: Astro vs plain static.
- Hosting provider.
- Repo visibility timing (private → public).
- First real PASS task/model.
- Whether the hosted demo is static or a read-only server.
- Whether #24 is fixed before the OSS announcement or documented as a known limitation.
