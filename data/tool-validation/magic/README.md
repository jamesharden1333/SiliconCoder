# Magic VLSI workload

Magic 8.3.681 (tag `8.3.681`, commit `4432d7ec00ca744f5c9c3312662dece73ffbe83a`, HPND) is built from its checksum-pinned source archive. The workload loads one `.mag` database headlessly with the bundled `scmos` technology, runs DRC, requires zero errors, exports `layout.gds`, and requires a non-empty artifact.

```sh
./validate.sh examples/rectangle.mag
./validate.sh layout.mag --output ./magic-output
```

On success, `drc-report.json` records the zero-error result and `layout.gds` is
independently read back by Magic. The default invocation reports diagnostics on
stdout/stderr without keeping a log; `--output` also writes `workload.log`.

This check does not perform LVS, parasitic extraction, process-specific signoff,
or analog simulation. A production PDK needs a separately reviewed
technology-file contract.

```sh
docker buildx build --platform linux/amd64 --load \
  -f magic/Dockerfile \
  -t local/magic-vlsi-workload:8.3.681 .
magic/ci.sh local/magic-vlsi-workload:8.3.681
```
