from __future__ import annotations
import argparse, json
from pathlib import Path

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    value = json.loads(args.manifest.read_text())
    value["image"]["version"] = args.version
    for benchmark in value.get("benchmarks", []): benchmark["version"] = args.version
    args.manifest.write_text(json.dumps(value, indent=2) + "\n")

if __name__ == "__main__": main()
