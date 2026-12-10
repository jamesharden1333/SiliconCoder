# Collecting and synthesizing tasks

| Input | Implementation | Output |
| --- | --- | --- |
| Repository URLs and pinned revisions | `collection/repository_revisions.json`, `collection/checkout.py` | Git checkout at the recorded commit |
| Implementation files and their surrounding modules | `planning/src/prepare_summary_sources.py`, `planning/src/summarize_code.py` | Filtered files and source summaries |
| Source summaries and functional context | `planning/src/select_task_seeds.py`, `planning/src/run_task_plans.py`, `planning/src/validate_batch_plans.py` | Task plans and validation decisions |
| Software manuals and retrieved passages | `blueprint-foundry/`, `user-guides/` | Evidence-linked task designs and questions |
| Task plan and repository evidence | `qa/generator/`, `qa/coding_repo/generation/`, `qa/coding_repo/review_engine/` | Reviewed question and reference answer |
| Input artifacts and expected tool behavior | `tool-validation/` | Tool-specific validation results |
| Reviewed question | `qa/cot/qonly.py`, `qa/scripts/judge_answer_constraints.py` | Teacher response and answer review |

The collection manifest pins 19 source repositories by commit and Git tree.

## Collect and filter a repository

The collection and source-filtering commands use Git and Python 3.10 or later. Run them from the repository root on Linux. Use an empty work directory for a new checkout.

```bash
WORK="$(mktemp -d)"
python3 data/collection/checkout.py --list
python3 data/collection/checkout.py --repo UCSBarchlab/PyRTL --output "$WORK/pyrtl"
python3 data/planning/src/prepare_summary_sources.py \
  --source-root "$WORK/pyrtl" --output "$WORK/filtered"
python3 data/planning/src/summarize_code.py \
  --source-root "$WORK/filtered/source" --input-manifest "$WORK/filtered/eligible.jsonl" \
  --output "$WORK/summaries.jsonl" --dry-run
```

The filter writes a file inventory and an eligible-source manifest. The dry run counts eligible inputs. To generate summaries, supply the model name with `--model`, configure `OPENAI_BASE_URL` and `OPENAI_API_KEY`, and omit `--dry-run`. The [planning workflow](planning/README.md) takes source summaries through seed selection and task planning.

## Generate and verify blueprint-based QA

This entry point consumes a task-blueprint JSONL and a skills JSONL keyed by `node_id`. The [Yosys example](examples/yosys/) provides a small blueprint and matching skill card for a synchronous counter task. `MODEL`, `OPENAI_BASE_URL` and `OPENAI_API_KEY` configure the model service. For executable tasks, install the relevant EDA tools in the validation environment and select a validator from [tool-validation](tool-validation/).

```bash
WORK="${WORK:-$(mktemp -d)}"
python3 -m pip install -r data/qa/requirements.txt yowasp-yosys==0.71.0.0.post1285
export YOSYS_ENGINE=yowasp-yosys
: "${MODEL:?Set MODEL to the ID served by your endpoint}"
: "${OPENAI_BASE_URL:?Set the OpenAI-compatible API base URL including /v1}"
: "${OPENAI_API_KEY:?Set the credential for that service}"
export BLUEPRINTS="$PWD/data/examples/yosys/blueprints.jsonl"
export SKILLS="$PWD/data/examples/yosys/skills.jsonl"
export CODE_VALIDATION_WORKLOAD_ROOT="$PWD/data/tool-validation"
export CODE_VALIDATION_WORK_ROOT="$(mktemp -d)"
python3 data/qa/scripts/run_blueprint_qa_pipeline.py \
  --blueprints-jsonl "$BLUEPRINTS" --skills-jsonl "$SKILLS" \
  --base-url "$OPENAI_BASE_URL" --model "$MODEL" \
  --adapter local_sh --run-dir "$WORK/qa"
```

The pipeline generates QA, screens for leakage, checks the question, runs the configured validator, repairs answers and applies the final QA judges. Reviewed pairs are written to `04_final/verified_qa.jsonl` inside the run directory. Use `--stop-after generate --limit 1` to inspect a single generated pair. The training projection is `04_final/final_sft_verified.jsonl`. An empty file means the sample was rejected. In the example, YoWASP runs real synthesis and structural checks. The model judges score the requirements and answer separately. For the Linux/amd64 Docker backend, build the workload with `docker build --platform linux/amd64 -t local/yosys-workload:0.67 -f data/tool-validation/yosys/Dockerfile data/tool-validation` and unset `YOSYS_ENGINE`.

Teacher distillation subsequently prompts with the question alone and uses the reference for verification.
