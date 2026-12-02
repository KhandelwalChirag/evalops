# Marketeer metrics — 22:30

1. If `ops/STOP` exists, stop.
2. Read `ops/marketing/queue.json` for today's posted entries.
3. Use the browser driver for each post:
   `cd ops/marketing && node x_browser.mjs metrics --url "<post url>" --headless`.
   Capture impressions, likes, reposts, replies, profile clicks.
4. Capture the current follower count.
5. Append one row per post to `ops/marketing/metrics.csv` with today's date.
   Never guess a number; leave it blank and note `unknown` if the UI does not
   show it.
6. Commit and push. Reply with today's totals and the best/worst post.

No invented metrics. If the account is unavailable, record that and escalate.
