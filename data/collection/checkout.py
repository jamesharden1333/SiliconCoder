"""Check out one pinned source from the SiliconCoder collection."""
import argparse
import json
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--list", action="store_true")
    group.add_argument("--repo", help="owner/name in the manifest")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    rows = json.loads(Path(__file__).with_name("repository_revisions.json").read_text())
    repos = {row["repo"]: row for row in rows}
    if args.list:
        for name, row in repos.items():
            print(name, row["commit"])
        return
    if args.repo not in repos or not args.output:
        parser.error("choose a listed repository and supply --output")
    row = repos[args.repo]
    args.output.mkdir(parents=True, exist_ok=False)
    def git(*arguments):
        return subprocess.check_output(["git", "-C", str(args.output), *arguments], text=True).strip()
    git("init", "--quiet")
    git("remote", "add", "origin", row["url"])
    git("fetch", "--depth", "1", "origin", row["commit"])
    git("checkout", "--detach", "FETCH_HEAD")
    if git("rev-parse", "HEAD") != row["commit"] or git("rev-parse", "HEAD^{tree}") != row["tree"]:
        raise SystemExit("checkout failed revision verification")
    print(args.output, row["commit"])


if __name__ == "__main__":
    main()
