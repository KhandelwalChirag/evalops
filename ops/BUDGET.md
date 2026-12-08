# Budget

Marginal model cost is currently zero: agents use the OpenCode Go subscription
(`deepseek-v4.1-flash`) and bench runs use NVIDIA NIM free models. Treat quota as
the budget, not dollars.

## Caps

- Max 3 concurrent workers (lead + dev1 + dev2; QA may run alongside).
- Max 30 new cards per day; max 5 in `running` at once.
- Max 1 full Docker suite per 6 hours; prefer targeted tests.
- Marketing: max 4 posts and 12 replies per day.
- No paid X API requests. No paid cloud compute without a human decision.
- Public repo: standard GitHub-hosted runners are free; do not assume this for
  private forks or larger runners.

## Quota rules

- NIM free tier is rate-limited. If a bench run hits 429, classify it as
  `INFRA_MODEL`, stop the run, and schedule it later. Never retry in a loop.
- OpenCode Go: if the subscription returns 429/402, `chief` pauses dev work and
  escalates; do not burn the remaining quota on retries.
- If a model endpoint fails twice, switch to the fallback model for that role
  and record the switch on the card.

## Reporting

`chief` writes spend/quota status into the daily digest. No invented dollar
figures: state `unknown` when the provider does not expose a price.
