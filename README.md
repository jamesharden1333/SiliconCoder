# SiliconCoder

**Learning to Code Professionally across the Semiconductor Design Flow**

SiliconCoder is a 27B code model for semiconductor engineering. Its training tasks connect software interfaces and design-flow operations to evidence from source repositories and tool documentation. A two-stage training recipe distills verified teacher solutions and then trains on verified student solutions and repairs. [Paper](https://arxiv.org/abs/2612.09384)

## Using this repository

| Task | Start here |
| --- | --- |
| Collect source code and synthesize verified QA | [Collection and synthesis commands](data/README.md) |
| Fine-tune the model on verified demonstrations | [SFT setup and launch](sft/README.md) |
| Score saved model responses | [Benchmark evaluation](evaluation/README.md) |

Run the shell examples from the repository root. Each component lists its own dependencies. For a small end-to-end run, generate one Yosys QA with your model service, pass `04_final/final_sft_verified.jsonl` to the CPU training example, then run the saved-prediction NetlistBench example to check the scorer. For full benchmarks, supply the corresponding cases and predictions.

## Data pipeline

1. Collect repository revisions and tool documentation. Group source files by software and function, then select implementation-bearing files and extract evidence for individual tasks.
2. Build task plans for code completion, debugging, feature implementation and module implementation. Each plan records the evidence needed to write and check its question.
3. Generate a question and reference answer from the plan. Review question, answer and source evidence. Run the tool validator for tasks with an executable contract.
4. Give the teacher the question alone. Verify the response against the reference. Partition the dataset by functional node so that training and validation use distinct nodes.

See [data collection and synthesis](data/README.md) for inputs and entry points.

## Training

Stage 1 distills verified teacher demonstrations. Stage 2 samples three responses per selected task, groups tasks by their pass count, and increases the sampling weight of difficult and repaired examples over training. See [training](sft/README.md) for parameters, launch instructions and supervision masks.

## Evaluation

The [evaluation directory](evaluation/README.md) contains EvalScope adapters for semiconductor coding tasks and the benchmark-specific inference settings.

## Citation

Hongcheng Gao, Yipeng Wei, Hongda Li, Xinyi Zhou, Jianwei Wen, Yi Li, Shuo Sun, Yu Lei, Weiheng Li, and Yajiao Wang. *SiliconCoder: Learning to Code Professionally across the Semiconductor Design Flow*. 2026. [arXiv:2612.09384](https://arxiv.org/abs/2612.09384)

## Project website

[SiliconCoder project page](https://albertwyp.github.io/SiliconCoder/) is served by GitHub Pages from this repository's `main` branch root. The website template is adapted from [Nerfies](https://github.com/nerfies/nerfies.github.io) (CC BY-SA 4.0).
