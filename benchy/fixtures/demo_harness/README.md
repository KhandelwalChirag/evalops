# demo-harness

A deliberately tiny coding agent used by Benchy's acceptance fixture.

```bash
python harness.py --instruction "Create greeting.txt" --model fixture-model \
  --workdir /workspace
```

It makes one OpenAI-compatible chat call through the per-trial gateway, then
applies the returned JSON file plan to the workspace. It is a fixture: the demo
upstream is deterministic and is not a frontier model.

MIT licensed.
