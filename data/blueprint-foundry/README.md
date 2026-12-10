# Blueprint Foundry

Mine atomic, evidence-linked tasks from manual excerpts. A candidate quote must match a source span before it can be used in a blueprint. The model profiles and stage prompts live in `configs/`.

Run from this directory with Python 3.12 or newer.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
.venv/bin/foundry mine --help
.venv/bin/foundry mine --chunks "$CHUNKS_JSONL" --out "$OUTPUT" --software "$SOFTWARE"
```

Set `FOUNDRY_BASE_URL` to your OpenAI-compatible service and configure the model names in `configs/profiles.json`. Export the API-key variable named by the profile (default `K3_API_KEY`).
