# Marketeer post slot — 10:30 / 14:30 / 18:30 / 21:30

## Positioning — check this before writing a single word

- The product is **Benchy: a complete hands-off benchmarking suite** for coding
  agents. Repo URL in, verified evidence out, no human step in between.
- **evalops is the measurement kernel inside the suite.** It is one component.
  Never lead with it, never describe a launch as "evalops going public", never
  explain the kernel as if it were the offer. The repository name is an
  implementation detail.
- Lead with what the user gets. Name the parts afterwards, if at all.
- If a draft's first line contains "evalops", rewrite it.

1. If `ops/STOP` exists, stop.
2. Read `ops/marketing/queue.json`, `BRAND.md`, and `PLAYBOOK.md`.
3. Pick the next `ready` post whose `scheduled_for` is due (or the oldest ready
   post). If none, reply `no post due` and stop.
4. Verify the account state. If logged out or challenged, stop and escalate.
5. Verify the post: one idea, claim backed by the link in the entry, no banned
   phrasing, no duplicate of a recent post.
6. Publish with the browser driver:
   `cd ops/marketing && node x_browser.mjs post --text "<exact text>"`.
   Capture the returned URL and screenshot path.
7. Update the queue entry: status `posted`, `posted_at`, `posted_url`,
   `screenshot`. Commit and push.
8. Reply with the URL and the exact text. If publishing fails, record `failed`
   with the error and escalate; never retry blindly.

Browser only. No paid API. No mass actions.
