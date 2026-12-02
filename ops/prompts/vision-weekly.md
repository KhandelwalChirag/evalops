# Vision weekly — Monday 07:00

1. If `ops/STOP` exists, stop.
2. Read `ops/VISION.md`, `ops/NORTH_STAR.md`, `ops/ROADMAP.md`, the last two
   vision memos, and the last week of daily reports.
3. Research with cited sources:
   - arXiv cs.SE / cs.AI;
   - Hacker News and X lists;
   - GitHub trending and competitor changelogs (Harbor/Terminal-Bench,
     SWE-bench harnesses, LangSmith/Braintrust, E2B/Modal);
   - funding and launch signals in agent evaluation.
4. Write `ops/reports/vision/$(date +%G-W%V).md`:
   - three signals with URLs;
   - three opportunities scored on moat fit, proof value, effort, revenue path;
   - one thing to stop doing;
   - at most three proposed epics, each with the north-star metric it moves.
5. Update `ops/ROADMAP.md` only for changes you can defend with a source and a
   metric. Do not rewrite `VISION.md` non-goals.
6. Create at most three cards assigned to `chief` or `lead`. No duplicates.
7. Commit and push. Reply with the three signals and the three bets.

Never write product code. Never create more than three epics in a week.
