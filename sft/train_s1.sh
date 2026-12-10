#!/usr/bin/env bash
set -euo pipefail
if [[ $# -lt 3 || $# -gt 4 || ( $# == 4 && "$4" != "--cpu-smoke" ) ]]; then
  echo "Usage: bash sft/train_s1.sh MODEL_PATH TRAIN_JSONL OUTPUT_DIR [--cpu-smoke]" >&2
  exit 2
fi
[[ -f "$2" ]] || { echo "Missing training JSONL: $2" >&2; exit 2; }
recipe=(--max_length 32768 --packing true --per_device_train_batch_size 2
        --gradient_accumulation_steps 4 --deepspeed zero2 --bf16 true
        --gradient_checkpointing true --attn_impl flash_attention_3 --use_liger_kernel true)
if [[ ${4:-} == --cpu-smoke ]]; then
  recipe=(--max_length 256 --packing false --per_device_train_batch_size 1
          --gradient_accumulation_steps 1 --warmup_ratio 0 --max_steps 1 --use_cpu true
          --torch_dtype float32 --bf16 false --fp16 false --attn_impl eager
          --gradient_checkpointing false --use_liger_kernel false --dataloader_num_workers 0)
fi
exec swift sft --model "$1" --model_type qwen3_5 --template qwen3_8 \
  --dataset "$2" --output_dir "$3" --tuner_type full \
  --freeze_vit true --freeze_aligner true --num_train_epochs 5 \
  --learning_rate 1e-4 --lr_scheduler_type linear --warmup_ratio 0.03 \
  --weight_decay 0 --split_dataset_ratio 0 --seed 42 --report_to none \
  --loss_scale default+ignore_empty_think "${recipe[@]}"
