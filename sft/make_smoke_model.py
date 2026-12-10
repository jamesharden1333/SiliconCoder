"""Create a small randomly initialized training fixture using release metadata."""
import argparse
import json
from pathlib import Path
import shutil

import torch
from transformers import Qwen3_5Config, Qwen3_5ForConditionalGeneration


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model_dir", type=Path, help="SiliconCoder model directory")
    parser.add_argument("output", type=Path, help="A new directory for the fixture")
    args = parser.parse_args()
    metadata = json.loads((args.model_dir / "config.json").read_text())
    if metadata["model_type"] != "qwen3_5":
        parser.error("Expected a Qwen3.5 configuration")
    metadata["dtype"] = "float32"
    text = metadata["text_config"]
    text.update(dtype="float32", hidden_size=32, intermediate_size=64, head_dim=32,
                num_hidden_layers=1, num_attention_heads=2, num_key_value_heads=1,
                layer_types=["full_attention"], max_position_embeddings=1024,
                partial_rotary_factor=1.0)
    text["rope_parameters"].update(mrope_section=[6, 5, 5], partial_rotary_factor=1.0)
    metadata["vision_config"].update(dtype="float32", depth=1, hidden_size=32,
                                     out_hidden_size=32, num_heads=2,
                                     intermediate_size=64, num_position_embeddings=16)
    names = ("tokenizer.json", "tokenizer_config.json", "chat_template.jinja",
             "processor_config.json", "preprocessor_config.json")
    for name in names:
        if not (args.model_dir / name).is_file():
            parser.error(f"Missing {name} in the model directory")
    args.output.mkdir(parents=True, exist_ok=False)
    torch.manual_seed(42)
    Qwen3_5ForConditionalGeneration(Qwen3_5Config(**metadata)).save_pretrained(args.output)
    for name in names:
        shutil.copyfile(args.model_dir / name, args.output / name)


if __name__ == "__main__":
    main()
