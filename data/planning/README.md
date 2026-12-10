# Source-based task planning

Use Python 3.10 or later on Linux. The planner filters implementation files, builds source summaries, selects task seeds and generates plans for debugging, completion, feature implementation and module implementation.

Start with [collection and source preparation](../README.md). To configure planning for a software project, copy `configs/workflow.example.json`, set `software.source_root` to the checked-out sources, and supply the project's background and task presets. Set `SUMMARY_MODEL`, `OPENAI_BASE_URL` and `OPENAI_API_KEY` for the summary stage. The default planner uses a configured `codex` executable on PATH. For an OpenAI Responses backend, set `model_backend` to `openai_api` and set `model_api.base_url`, `model_api.model` and `model_api.api_key_env` in the copied workflow configuration. Set `run_root` to the output directory and configure the selected model backend.

Run these commands from this directory, replacing the configuration path with your copy.

```bash
python3 src/workflow/run.py --config configs/workflow.example.json --plan
python3 src/workflow/run.py --config configs/workflow.example.json
```

The [workflow guide](src/workflow/README.md) describes stage ordering, resumable execution and export.
