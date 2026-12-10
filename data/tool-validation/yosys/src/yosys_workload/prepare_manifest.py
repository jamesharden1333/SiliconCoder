from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="Stamp the workload artifact version into ImageManifest")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    if not args.version.strip():
        parser.error("version must not be empty")
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    manifest["image"]["version"] = args.version
    args.manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
