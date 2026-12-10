# coding-repo

This branch is the compact entry layer for coding QA synthesis and review in `data-syn`.

The branch keeps the existing generation prompts and durable running-request paths. The new
entrypoint delegates to the maintained guide-native pipeline instead of duplicating its stage
logic:

```bash
python scripts/run_coding_repo.py native \
  --software verilator \
  --run-dir runs/coding_repo/verilator_001
```

Use `stream-verify` when generated `part-*.jsonl` files should be consumed while generation is
still running. The watcher writes durable per-part state and can be restarted against the same
run directory.

```bash
python scripts/run_coding_repo.py stream-verify \
  --generated-parts-dir runs/coding_repo/verilator_001/02_generated/parts \
  --generation-run-dir runs/coding_repo/verilator_001/02_generated \
  --verify-run-dir runs/coding_repo/verilator_001/03_stream_verify \
  --verified-parts-dir runs/coding_repo/verilator_001/03_verified_parts
```

The current three-stage Qwen review implementation is maintained under `coding_repo/review_engine/`.
Its answer stage is QA-only: it audits the delivered GT Answer directly against the literal Question,
without using or grading CoT. Older golden/upstream answers are supporting evidence rather than an
absolute oracle. Question conflicts and missing evidence are routed separately from repairable GT
Answer defects. The maintained review prompt revision is QA-only v4.3 (2026-09-13), and the maintained K3 authoring revision is `k3-qa-authoring-v3.5-acceptance-witness-20260913`. Both were exercised on real old-pass/new-reject and old-reject/new-pass samples. The review engine uses durable stage
folders, request fingerprints, retries, streaming receipts and `enable_thinking=true` with the
Qwen sampling defaults recorded in `coding_repo/config.py`.

The older scripts remain available for compatibility. New coding-repo work should use the facade
so running-request and resume behavior stays consistent.

## K3 QA generation and joint rewrite

`coding_repo/generation/prompts.py` is the canonical K3 authoring layer. First-pass generation and review-driven rewrite use the same QA correctness checklist: the Question must be independently answerable, the GT Answer must be correct against the literal Question, requested explanation/examples are graded content, and every evidence item must be an exact verified source quote.

Rewrite input is normalized into `question_contract`, `gt_answer`, `gt_answer_format`, `evidence_gap`, `context_assembly`, and `other`. All findings are sent in one K3 request, then the full revised QA is checked again. Reviewer requests for hidden exact text, comments, whitespace, or one arbitrary implementation do not override a behavioral public Question.


K3 authoring uses deterministic preflight after each model response. It verifies evidence, task type, public target identity, and the delivery contract. A failed target or contract check gets at most one targeted K3 repair; unresolved candidates stay out of the Qwen queue.
