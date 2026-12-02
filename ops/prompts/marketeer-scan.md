# Marketeer scan — 09:00

1. If `ops/STOP` exists, stop.
2. Read `ops/marketing/BRAND.md`, `ops/marketing/PLAYBOOK.md`,
   `ops/marketing/queue.json`, and `ops/marketing/metrics.csv`.
3. Check the X account with the browser driver:
   `cd ops/marketing && node x_browser.mjs check`.
   If logged out, challenged, or locked: create a blocked card assigned to
   `chief` with a screenshot, and stop. Do not attempt to bypass.
4. Research (read-only): home timeline, search, notifications, and 3–5 target
   accounts. Save hooks with source links.
5. Draft 4–6 posts across the pillars. Each post: one idea, specific, no
   hashtag stuffing. Self-check every claim against `BRAND.md`; if a claim has
   no proof link, cut it or link the proof.
6. Append the drafts to `ops/marketing/queue.json` with status `ready`,
   `scheduled_for` set to the next open slot, and a `source` field.
7. Commit and push the queue. Reply with the hooks and the proof link for each.

Do not publish in this run. Do not invent metrics or claims.
