# User-guide QA synthesis

The KLayout workflow takes reviewed QA records with excerpts from tool documentation. It generates a candidate answer from the question and checks that answer against the question and cited evidence. Configuration selects the model endpoints, code validation and repair behavior.

## Input

Each input JSONL record contains the software, question, answer, QA review status, code validation result and source citations. The generation step receives the question. The verification step also receives the evidence.

## Run

Install the package from this directory and supply a pipeline configuration and an input JSONL.

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/user-guide-qa-cot validate-user-guide-input --config "$CONFIG" --input "$INPUT_JSONL"
.venv/bin/user-guide-qa-cot run-user-guide-pipeline --config "$CONFIG" --input "$INPUT_JSONL"
```

The [schemas](schemas/) describe the record formats. Model services read their credentials from the environment variables named in the configuration.
