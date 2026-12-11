# Marketeer scan — 09:00

1. If `ops/STOP` exists, stop.
2. Read `ops/marketing/BRAND.md`, `ops/marketing/PLAYBOOK.md`,
   `ops/marketing/queue.json`, and `ops/marketing/metrics.csv`.
3. Do **not** check, probe, or log in to X in this run, and do not stop on a
   blocked browser context. Publishing is manual: the human copies from
   `queue.json` and posts by hand. The persistent profile answers 403; that is
   known, recorded on card `t_f8677b02`, and must not be re-probed, re-reported,
   or opened as a new card. The drafts below are the deliverable — a blocked X
   context is never a reason to thin the run or end early.
4. Research (read-only): arXiv, the repo (`ops/reports`, `runs/`, tests, recent
   commits) and other primary sources, each with a link. Home timeline, search
   and notifications are unreachable without a session; skip them rather than
   substituting a snippet aggregator for a primary source.
5. Draft 4–6 posts across the pillars. Each post: one idea, specific, no
   hashtag stuffing. Self-check every claim against `BRAND.md`; if a claim has
   no proof link, cut it or link the proof.
6. Append the drafts to `ops/marketing/queue.json` with status `ready`,
   `scheduled_for` set to the next open slot, and a `source` field.
7. Commit and push the queue. Reply with the hooks and the proof link for each.

Do not publish in this run. Do not invent metrics or claims.
