# Benchy marketing strategy

Written 2026-12-08 after four days of drafts with zero published posts and zero
product mentions. This file supersedes guesswork; `BRAND.md` still owns voice.

## What we are actually selling

Private regression infrastructure for coding agents. Not a leaderboard, not a
hosted service. The buyer is an engineer who runs evals on their own repo and
needs a number they can defend in a review.

**The conversion is a clone, not a follow.** A like is worthless; a clone that
runs `benchy doctor` is the whole funnel. Measure `github stars / profile clicks`,
not impressions alone.

## Where it went wrong (2026-12-04 → 2026-12-08)

Six drafts, all `benchmark literacy`, quoting four other people's papers. Zero
mentioned Benchy. Zero were published. `metrics.csv` never got a row, so nothing
was measured either. That is not promotion; it is an account with no product and
no audience.

Two causes:

1. **A stale constraint.** The drafts skill said the repo was private, so "every
   product claim must link to a public URL" forced every post toward arXiv. The
   repo went public on 2026-11-16 (MIT, `github.com/KhandelwalChirag/evalops`).
   Papers were never the only option — they were the only option we believed in.
2. **Nobody owned the mix.** A job that drafts "two posts a day" will draft the
   easiest two, and paper summaries are always easier than a product post.

## Pillar mix (per week, 7 posts)

| Pillar | Share | Job |
|---|---|---|
| Proof / build in public | 3 posts | Show a real run, a bundle, a failure we found and fixed. This is what sells. |
| Benchmark literacy | 2 posts | Earn reach from the audience that already argues about evals. |
| Product thesis | 1 post | Why private beats public for teams. |
| Hands-off onboarding | 1 post | Unfamiliar repo → frozen manifest, with the rough edges admitted. |

Benchmark literacy is the **top of the funnel only**. It may never be the whole
week. A paper post without the product in the next slot is audience-building for
someone else's product.

## What a product post must contain

One of these, and a link:

- a run with its denominator, exclusions and bundle digest;
- a failure mode we hit, and the commit that fixed it;
- a docs page the reader can follow in one sitting.

If the only number available is n=1, the post is about the **shape of the
evidence**, not the score. Never post a fixture or a fake-harness number as if it
were a model result.

## Cadence

- 1 post/day until something lands; 2/day only once `metrics.csv` shows a day
  with more than 0 profile clicks.
- 3–5 substantive replies/day in other people's eval threads. This is where the
  first followers come from; a new account's own posts reach almost nobody.
- Never more than 1 link post/day.

## Why nothing has shipped

`PLAYBOOK.md` (2026-12-03) puts the account in draft-only mode: the human
publishes, the bot never logs in, and the account is under a temporary login
limit. That mode is why the queue has six unpublished drafts. **This is the one
decision that unblocks everything else** — either the human publishes, or the
mode is lifted and the bot publishes through the `x-marketing` profile.

Until that is resolved, more drafting adds to a backlog nobody reads.

## Metrics that matter, in order

1. Published posts per day (currently 0 — the only number that is truly zero).
2. Profile clicks per post.
3. GitHub stars and clones, read from the public API.
4. Followers last.

## Weekly review

Sunday: kill the worst-performing pillar share, double the best, rewrite one
sentence of this file. If reach falls two weeks running, stop posting and audit
the hooks instead of adding volume.
