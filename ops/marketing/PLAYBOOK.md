# Marketing playbook

## CURRENT MODE — draft-only (2026-12-03)

The human publishes. The marketeer produces **exactly two drafts a day** and
never logs in to X. Every publishing, warm-up, or scheduling instruction below
is historical context, not a task. The 09:00 job writes the two drafts to
`queue.json` with status `for_human` and returns them in copy-paste form.

## Operating facts

- Publishing is the human's job. The bot has no X session and must not create
  one.
- The account is under a temporary X login limit; do not retry it.
- Times are IST. The audience is global; the strongest windows are
  09:00–11:00 (Europe/India) and 18:30–22:30 (US morning).

## Warm-up (do not skip)

| Days | Actions |
|---|---|
| 1–3 | Browse home/search 10 min, follow 8–10 relevant accounts, like 10 posts, publish 1 post/day. No links. |
| 4–7 | Publish 2 posts/day. 1 reply per post. No links in half the posts. |
| 8–14 | Publish 3 posts/day. Up to 12 substantive replies/day. One link post/day maximum. |
| 15+ | Up to 4 posts/day. Keep replies substantive; stop if reach per post falls two weeks running. |

Any challenge, lock, or "unusual activity" banner: stop publishing, screenshot,
comment on the marketing card, and escalate to `chief`. Never try to bypass it.

## Daily loop

1. Read `ops/marketing/queue.json` and `ops/marketing/metrics.csv`.
2. Research: home timeline, search, notifications, and 3–5 target accounts.
   Record candidate hooks with a source link.
3. Draft 4–6 posts across the pillars in `BRAND.md`. Specific, short, no
   hashtags unless they add meaning. One idea per post.
4. Self-check every draft against the claim rules. If a claim has no link, cut
   the claim or link the proof.
5. Move the best 1–4 to `ready` for today's slots.
6. Publish through the browser profile. Record the URL, timestamp, and a
   screenshot path in the queue entry.
7. Reply to relevant conversations with substance; never "great post".
8. At 22:30, capture impressions, engagements, profile clicks, and follower
   count into `metrics.csv`.

## Formats that work for dev tools

- A concrete number plus what it means ("2/2 scored, 0 exclusions, bundle
  verifies offline").
- Before/after with the failure mode named.
- A short thread: the problem, the evidence, the mechanism, the link.
- A screenshot of a real run, crop to the interesting row.
- A contrarian but defensible take, followed by the evidence.
- "We shipped / we broke / we fixed" build-in-public receipts.

## Banned

- Engagement bait, rage bait, follow-for-follow, mass replies, DMs.
- Fake or estimated metrics presented as measured.
- Claims about a model's quality from n=1.
- Competitor attacks without a linked source.
- Posting the same text twice, or deleting a wrong post instead of correcting it.

## Weekly retro (Sunday)

- Top 3 and bottom 3 posts by impressions and by profile clicks.
- Which pillar and format over/under-performed.
- One change to the playbook, with the metric it should move.
- Update `PLAYBOOK.md`; do not rewrite the brand.
