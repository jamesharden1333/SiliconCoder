# Training

## Stage 1 • Verified teacher distillation

Give the teacher the question alone and keep the first verified demonstration in up to three attempts. Split tasks by functional node. The paper uses 19,354 training tasks, 3,416 validation tasks, five epochs and 204 optimizer updates. The language model is fully fine-tuned with the vision tower and aligner frozen. The global batch is 128 packed sequences at 32,768 tokens, with a peak learning rate of 1e-4, linear decay and 3% warmup.

`vendor/ms-swift/` contains the training framework with the model and chat-template registrations. Install it in a compatible CUDA training environment together with DeepSpeed, FlashAttention 3 and Liger. Supply the base model and verified chat-format training JSONL via paths. The example uses two eight-GPU hosts and must be launched on both with their respective node ranks.

```bash
python -m pip install ./sft/vendor/ms-swift "qwen-vl-utils>=0.0.14"
NNODES=2 NODE_RANK="${NODE_RANK:?Set 0 on the first host and 1 on the second}" MASTER_ADDR="${MASTER_ADDR:?Set the first host address}" MASTER_PORT=29500 NPROC_PER_NODE=8 \
  bash sft/train_s1.sh /models/base /data/train.swift.jsonl /runs/siliconcoder-s1
```

For a CPU smoke test, point `MODEL_DIR` to the released SiliconCoder model directory. The fixture builder reads only the configuration, processor and tokenizer, and initializes small random weights. With the same Python environment active and the data example completed, run

```bash
python sft/make_smoke_model.py "$MODEL_DIR" "$WORK/tiny-model"
bash sft/train_s1.sh "$WORK/tiny-model" "$WORK/qa/04_final/final_sft_verified.jsonl" "$WORK/sft-smoke" --cpu-smoke
```

This runs one optimizer step and writes a checkpoint. The distributed recipe above uses CUDA.

The dataset argument points to a UTF-8 JSONL file. Each row contains a `messages` array with the user question followed by the verified assistant completion. The output directory holds trainer state and intermediate checkpoints.

## Stage 2 • Pass-rate curriculum

Sample three solutions per question from S1. A pass count of 3, 2 or 1 maps to easy, medium or hard. Keep a verified student solution. For zero passes, use the reference answer to diagnose the failed attempt and resume decoding from the failed reasoning plus the diagnosis. Verify the resulting answer before adding it to the repaired tier.

The paper samples 4,688 tasks for self-assessment and draws 9,953 curriculum examples with replacement. For repairs, the prompt and original failed reasoning supply context. Only the diagnosis, continuation and corrected answer contribute to the loss. The global-step learning-rate schedule is warmup, stable, decay with a peak of 1e-4. [Stage 2 settings](s2_curriculum.json) record the tier counts and sampling schedule. [Repair components](repair/) cover reflection, native continuation and answer review.
