"""Fixed VUnit project driver used for untrusted mounted VHDL sources."""

from __future__ import annotations

import argparse
from pathlib import Path

from vunit import VUnit


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", required=True, type=Path)
    parser.add_argument("--output-path", required=True, type=Path)
    parser.add_argument("--run-tests", action="store_true")
    parser.add_argument("--xunit-xml", type=Path)
    parser.add_argument("--source", action="append", required=True)
    args = parser.parse_args()

    vunit_argv = [
            "--clean",
            "--no-color",
            "--output-path",
            str(args.output_path),
    ]
    if args.run_tests:
        if args.xunit_xml is None:
            parser.error("--run-tests requires --xunit-xml")
        vunit_argv.extend(["--xunit-xml", str(args.xunit_xml)])
    else:
        vunit_argv.append("--compile")
    vunit = VUnit.from_argv(
        argv=vunit_argv,
        compile_builtins=False,
        vhdl_standard="2008",
    )
    vunit.add_vhdl_builtins()
    # VHDL reserves "work" as the current-library alias; VUnit therefore
    # requires a concrete logical library name.
    library = vunit.add_library("lib")
    for relative in args.source:
        library.add_source_file(str(args.source_root / relative))
    vunit.main()


if __name__ == "__main__":
    main()
