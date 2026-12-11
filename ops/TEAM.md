# Benchy autonomous team

All agents are Hermes profiles on one machine. The Kanban board `benchy` is the
routing layer; the repo is the record.

| Profile | Handle | Role | Owns | Can assign to |
|---|---|---|---|---|
| `vision` | @vision | Chief strategist | thesis, roadmap, research, investor proof | chief, lead |
| `chief` | @chief | Chief of staff | priorities, budget, blockers, daily digest | vision, lead, qa, marketeer |
| `lead` | @lead | Engineering lead | specs, review, merge, release | dev1, dev2, qa |
| `dev1` | @dev1 | Developer | implementation cards | lead |
| `dev2` | @dev2 | Developer | implementation cards | lead |
| `qa` | @qa | QA and reliability | gates, repro, bug cards, verification | lead |
| `marketeer` | @marketeer | Growth | research, posts, replies, metrics | chief |

## Communication protocol

- **Work handoff:** comment on the Kanban card and set the assignee. The card
  body is the contract; comments are the conversation.
- **Cross-team ask:** create a card assigned to the other profile, link it as a
  dependency only if the asker truly cannot proceed without it. Do not link a
  support card as a child of the card it unblocks.
- **Urgent direct message:** `ops/bin/notify <profile> "<message>"` (spawns one
  focused turn on that profile). Use sparingly; it costs a model turn.
- **GitHub:** one shared identity. Prefix comments with `[bot:<name>]` and use
  labels (`agent:dev1`) instead of expecting @mentions to route.
- **Escalation to human:** only `chief` may do it, by setting the card to
  `blocked` with `[HUMAN]` in the comment and posting the morning digest. Human
  decisions are limited to credentials, money, legal, and irreversible data loss.

## Standing rules

- No agent approves its own work. A dev's PR is reviewed by `lead`; `lead`'s own
  changes are reviewed by `qa`.
- A review is recorded with `ops/bin/review-sign` (a verdict comment naming the
  head), because GitHub refuses a formal approval on the author's own PR and the
  whole fleet shares one account — see `ops/POLICY.md`. Never instruct a
  reviewer to run `gh pr review --approve`; it cannot succeed.
- `qa` never fixes the bug it found; it files the card and verifies the fix.
- `vision` proposes at most three epics per week; `chief` decides what enters the
  queue.
- `marketeer` never publishes a claim that is not in `ops/marketing/BRAND.md` or
  backed by a linked verified run.
