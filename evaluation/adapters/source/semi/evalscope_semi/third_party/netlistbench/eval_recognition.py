#!/usr/bin/env python3
"""Phase 3 — oracle for recognition tasks (T1/T2a/T2b/T3/T4/T5).

CLI:
  eval_recognition.py --case <case_dir> --raw <raw_output_path>
  eval_recognition.py --case <case_dir> --raw-text "<inline>"
  eval_recognition.py --grade-run <run_dir> --cases-root <cases_root>   # batch grade
  eval_recognition.py --self-check <cases_dir>   # verify expected JSON passes oracle

Failure modes (spec §2.5):
  pass, wrong_value, wrong_keys, format_error, refused, truncated
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from .ir_numeric import normalize_scalar

REFUSAL_PHRASES = (
    "i cannot", "i can't", "sorry,", "as an ai", "i'm unable",
)


# ---------- JSON recovery layers (spec §2.2) ----------

def _strip_fences(text: str) -> str:
    """Strip ```json ... ``` or ``` ... ``` wrappers."""
    s = text.strip()
    m = re.match(r"^```(?:json|JSON|python)?\s*\n?(.*?)\n?```\s*$", s, flags=re.DOTALL)
    if m:
        return m.group(1).strip()
    return s


def _extract_first_object(text: str) -> str | None:
    """Brace-balanced extraction of the first {...} block."""
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            continue
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start != -1:
                return text[start:i + 1]
    return None


_COT_ANSWER_DELIMITER = "--- ANSWER ---"


def parse_response(raw: str) -> tuple[object | None, str]:
    """Return (parsed_obj, failure_mode_if_unparsable_or_empty_string).

    If the raw text contains the CoT delimiter '--- ANSWER ---' on its own
    line (emitted by run_recognition_cot.py), strip everything up to and
    including the delimiter before parsing. This is a no-op for non-CoT
    runs (the delimiter never appears in default-runner output), so the
    main-benchmark grading path is unchanged.
    """
    if not raw or not raw.strip():
        return None, "refused"
    if _COT_ANSWER_DELIMITER in raw:
        raw = raw.split(_COT_ANSWER_DELIMITER, 1)[1].lstrip()
        if not raw.strip():
            return None, "refused"
    lowered = raw.lower()
    if any(p in lowered for p in REFUSAL_PHRASES) and len(raw) < 400:
        return None, "refused"
    # Layer 1
    try:
        return json.loads(raw), ""
    except Exception:
        pass
    # Layer 2: fence strip
    stripped = _strip_fences(raw)
    if stripped != raw:
        try:
            return json.loads(stripped), ""
        except Exception:
            pass
    # Layer 3: first {...} balanced
    block = _extract_first_object(raw) or _extract_first_object(stripped)
    if block is not None:
        try:
            return json.loads(block), ""
        except Exception:
            pass
    return None, "format_error"


# ---------- normalization helpers (spec §2.3–2.4) ----------

def _norm_name(x) -> str:
    if x is None:
        return ""
    return str(x).strip().lower()


def _norm_value_for_t1(v) -> tuple[str, str | None]:
    """For T1, treat both expected and actual via normalize_scalar.

    Returns (raw_lower, numeric_or_None).
    """
    if isinstance(v, dict):
        # Already a normalize_scalar result.
        raw = v.get("raw")
        num = v.get("numeric")
        return ((raw or "").strip().lower(), num)
    s = str(v) if v is not None else ""
    n = normalize_scalar(s)
    return (n.get("raw", ""), n.get("numeric"))


def _values_equal_t1(expected, actual) -> bool:
    er, en = _norm_value_for_t1(expected)
    ar, an = _norm_value_for_t1(actual)
    if en is not None and an is not None:
        return en == an
    return er == ar


# ---------- per-task evaluators ----------

def eval_t1(expected: dict, actual) -> tuple[str, str]:
    if not isinstance(actual, dict):
        return "wrong_keys", "not_a_dict"
    e_keys = {k.upper() for k in expected.keys()}
    a_keys = {str(k).strip().upper() for k in actual.keys()}
    if e_keys != a_keys:
        return "wrong_keys", f"expected={sorted(e_keys)} got={sorted(a_keys)}"
    actual_norm = {str(k).upper(): v for k, v in actual.items()}
    for k in e_keys:
        if not _values_equal_t1(expected[k], actual_norm[k]):
            return "wrong_value", f"key={k}"
    return "pass", ""


def _eval_keyed_strings(expected: dict, actual, required_keys: set[str]) -> tuple[str, str]:
    """Compare a dict with a fixed key set; case-insensitive on keys AND values (spec §2.3)."""
    if not isinstance(actual, dict):
        return "wrong_keys", "not_a_dict"
    req_lc = {k.lower() for k in required_keys}
    a_keys_lc = {str(k).strip().lower() for k in actual.keys()}
    if a_keys_lc != req_lc:
        return "wrong_keys", f"expected={sorted(required_keys)} got={sorted(actual.keys())}"
    actual_by_lc = {str(k).strip().lower(): v for k, v in actual.items()}
    expected_by_lc = {k.lower(): v for k, v in expected.items()}
    for k in req_lc:
        if _norm_name(actual_by_lc[k]) != _norm_name(expected_by_lc[k]):
            return "wrong_value", f"key={k}"
    return "pass", ""


def eval_t2a(expected: dict, actual) -> tuple[str, str]:
    return _eval_keyed_strings(expected, actual, set(expected.keys()))


def eval_t2b(expected: dict, actual) -> tuple[str, str]:
    return _eval_keyed_strings(expected, actual, {"n1", "n2"})


_SYMMETRIC_KINDS = {"resistor", "capacitor", "inductor", "diode", "voltage_source", "current_source"}
_ASYM_KINDS = {"mos", "bjt"}


def _atom_key(atom, ir_kinds_by_dev: dict[str, str] | None = None) -> tuple[str, str | None] | None:
    """Accept either a compact string token "M1:D" / "R0" (canonical v0.2)
    or a legacy {"device": ..., "terminal": ...} JSON object.
    Returns (device_lc, terminal_upper_or_None) or None if malformed.

    When ir_kinds_by_dev is supplied, the terminal is dropped for devices
    classified as symmetric (R/C/L/diode/V/I) — these have no spec-meaningful
    pin index, so `L0:1` and `L0` are equivalent.
    """
    if isinstance(atom, str):
        s = atom.strip()
        if not s:
            return None
        if ":" in s:
            d, _, t = s.partition(":")
            d = d.strip().lower()
            t = t.strip().upper()
            if not d:
                return None
            key = (d, t if t else None)
        else:
            key = (s.lower(), None)
    elif isinstance(atom, dict):
        dev = atom.get("device")
        term = atom.get("terminal")
        if dev is None:
            return None
        dev_norm = _norm_name(dev)
        term_norm = None if term is None else str(term).strip().upper()
        key = (dev_norm, term_norm)
    else:
        return None

    if ir_kinds_by_dev is not None and ir_kinds_by_dev.get(key[0]) in _SYMMETRIC_KINDS:
        return (key[0], None)
    return key


def _enforce_atom_kind_rules(atoms: list, ir_kinds_by_dev: dict[str, str] | None) -> str | None:
    """Returns failure-mode string or None.

    Asymmetric devices (mos/bjt) MUST include terminal. Symmetric devices
    (r/c/l/diode/v/i) are normalized in `_atom_key` (terminal dropped if
    present) so we no longer reject a redundant pin index here.
    """
    for atom in atoms:
        k = _atom_key(atom)
        if k is None:
            return "wrong_keys"
        if ir_kinds_by_dev is None:
            continue
        dev_name, term = k
        kind = ir_kinds_by_dev.get(dev_name)
        if kind in _ASYM_KINDS and term is None:
            return "wrong_keys"
    return None


def _ir_kinds_lookup(ir: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for n, d in ir.get("devices", {}).items():
        out[n.lower()] = d.get("kind", "")
    return out


def eval_t3(expected: dict, actual, ir: dict | None) -> tuple[str, str]:
    if not isinstance(actual, dict):
        return "wrong_keys", "not_a_dict"
    incidents = actual.get("incidents")
    if not isinstance(incidents, list):
        return "wrong_keys", "incidents_not_list"
    # Optional `node` sanity check.
    if "node" in actual and _norm_name(actual["node"]) != _norm_name(expected.get("node")):
        return "wrong_value", "node_mismatch"

    ir_kinds = _ir_kinds_lookup(ir) if ir else None
    rule_fail = _enforce_atom_kind_rules(incidents, ir_kinds)
    if rule_fail:
        return rule_fail, "atom_rule_violation"

    exp_set = {a for a in (_atom_key(a, ir_kinds) for a in expected["incidents"]) if a is not None}
    got_set = {a for a in (_atom_key(a, ir_kinds) for a in incidents) if a is not None}
    if exp_set == got_set:
        return "pass", ""
    diff_missing = exp_set - got_set
    diff_extra = got_set - exp_set
    # If the device-name sets differ, call wrong_keys; otherwise wrong_value.
    if {d for d, _ in exp_set} != {d for d, _ in got_set}:
        return "wrong_keys", f"missing={diff_missing} extra={diff_extra}"
    return "wrong_value", f"missing={diff_missing} extra={diff_extra}"


def eval_t4(expected: dict, actual) -> tuple[str, str]:
    if not isinstance(actual, dict):
        return "wrong_keys", "not_a_dict"
    if set(actual.keys()) != {"ports"}:
        return "wrong_keys", f"keys={sorted(actual.keys())}"
    ports = actual["ports"]
    if not isinstance(ports, list):
        return "wrong_keys", "ports_not_list"
    e = [_norm_name(p) for p in expected["ports"]]
    a = [_norm_name(p) for p in ports]
    if len(e) != len(a):
        return "wrong_keys", f"len_exp={len(e)} len_got={len(a)}"
    if e != a:
        # Same set but wrong order ⇒ wrong_value; different set ⇒ wrong_keys.
        if set(e) == set(a):
            return "wrong_value", "order_mismatch"
        return "wrong_keys", f"expected_set={sorted(set(e))} got_set={sorted(set(a))}"
    return "pass", ""


def eval_t5(expected: dict, actual) -> tuple[str, str]:
    if not isinstance(actual, dict):
        return "wrong_keys", "not_a_dict"
    return _eval_keyed_strings(expected, actual, set(expected.keys()))


def eval_t6(expected: dict, actual, ir: dict | None, target: dict | None = None) -> tuple[str, str]:
    """T6: device-terminal adjacency. Same atom rules as T3 (§2.7).

    Sanity-checks the echoed `device`/`terminal` fields against the case target
    (per spec §3.7: wrong echoes → wrong_keys, model has lost context).
    """
    if not isinstance(actual, dict):
        return "wrong_keys", "not_a_dict"
    neighbors = actual.get("neighbors")
    if not isinstance(neighbors, list):
        return "wrong_keys", "neighbors_not_list"
    # Echo sanity check.
    if target is not None:
        if "device" in actual and _norm_name(actual["device"]) != _norm_name(target.get("device")):
            return "wrong_keys", "device_echo_mismatch"
        if "terminal" in actual:
            t_exp = str(target.get("terminal", "")).strip().upper()
            t_got = str(actual["terminal"]).strip().upper()
            if t_exp != t_got:
                return "wrong_keys", "terminal_echo_mismatch"

    ir_kinds = _ir_kinds_lookup(ir) if ir else None
    rule_fail = _enforce_atom_kind_rules(neighbors, ir_kinds)
    if rule_fail:
        return rule_fail, "atom_rule_violation"

    exp_set = {a for a in (_atom_key(a, ir_kinds) for a in expected["neighbors"]) if a is not None}
    got_set = {a for a in (_atom_key(a, ir_kinds) for a in neighbors) if a is not None}
    if exp_set == got_set:
        return "pass", ""
    diff_missing = exp_set - got_set
    diff_extra = got_set - exp_set
    if {d for d, _ in exp_set} != {d for d, _ in got_set}:
        return "wrong_keys", f"missing={diff_missing} extra={diff_extra}"
    return "wrong_value", f"missing={diff_missing} extra={diff_extra}"


EVAL_FNS = {
    "T1": lambda exp, act, ir, tgt: eval_t1(exp, act),
    "T2a": lambda exp, act, ir, tgt: eval_t2a(exp, act),
    "T2b": lambda exp, act, ir, tgt: eval_t2b(exp, act),
    "T3": lambda exp, act, ir, tgt: eval_t3(exp, act, ir),
    "T4": lambda exp, act, ir, tgt: eval_t4(exp, act),
    "T5": lambda exp, act, ir, tgt: eval_t5(exp, act),
    "T6": lambda exp, act, ir, tgt: eval_t6(exp, act, ir, tgt),
}

TASK_DISPLAY_NAMES = {
    "T1": "device_parameter",
    "T2a": "semantic_terminal_connectivity",
    "T2b": "ordered_terminal_connectivity",
    "T3": "node_incidence",
    "T4": "subckt_port_list",
    "T5": "instance_port_mapping",
    "T6": "terminal_neighbor_incidence",
}


def grade_case(case_dir: Path, raw_text: str) -> dict:
    case = json.loads((case_dir / "case.json").read_text())
    task = case["task"]
    expected = case["expected"]
    ir = None
    ir_path = case_dir / "ir.json"
    if ir_path.exists():
        try:
            ir = json.loads(ir_path.read_text())
        except Exception:
            ir = None

    parsed, fmt_err = parse_response(raw_text or "")
    if parsed is None:
        output_format_ok, output_format_category = _output_format_status(fmt_err or "format_error", "")
        return {
            "case_id": case["case_id"],
            "task": task,
            "task_display_name": TASK_DISPLAY_NAMES.get(task, task),
            "verdict": fmt_err or "format_error",
            "detail": "",
            "output_format_ok": output_format_ok,
            "output_format_category": output_format_category,
        }
    verdict, detail = EVAL_FNS[task](expected, parsed, ir, case.get("target"))
    output_format_ok, output_format_category = _output_format_status(verdict, detail)
    return {
        "case_id": case["case_id"],
        "task": task,
        "task_display_name": TASK_DISPLAY_NAMES.get(task, task),
        "verdict": verdict,
        "detail": detail,
        "output_format_ok": output_format_ok,
        "output_format_category": output_format_category,
    }


def _output_format_status(verdict: str, detail: str) -> tuple[bool, str]:
    """Classify whether the model output satisfied the requested JSON shape.

    This is diagnostic only: it does not affect the benchmark verdict. Some
    recognition evaluators use `wrong_keys` for semantic set mismatches, so this
    layer separates schema/format failures from structurally valid wrong answers.
    """
    if verdict == "pass":
        return True, "ok"
    if verdict == "wrong_value":
        return True, "semantic_value"
    if verdict in {"format_error", "refused", "truncated"}:
        return False, verdict
    if verdict != "wrong_keys":
        return False, "unknown"

    d = detail or ""
    schema_details = {
        "not_a_dict",
        "neighbors_not_list",
        "incidents_not_list",
        "ports_not_list",
        "atom_rule_violation",
        "device_echo_mismatch",
        "terminal_echo_mismatch",
    }
    if d in schema_details:
        return False, "schema"
    if d.startswith(("expected=", "keys=")):
        return False, "schema"
    if d.startswith(("missing=", "expected_set=", "len_exp=")):
        return True, "semantic_set"
    return False, "schema"


def grade_with_expected_as_output(case_dir: Path) -> dict:
    """Self-oracle: feed expected JSON back through the grader; must PASS."""
    case = json.loads((case_dir / "case.json").read_text())
    return grade_case(case_dir, json.dumps(case["expected"]))


def _wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Two-sided Wilson score CI for a binomial proportion."""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    z2 = z * z
    denom = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z2 / (4 * n * n)) ** 0.5) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def _output_format_summary(results: list[dict]) -> dict:
    n = len(results)
    ok = sum(1 for r in results if r.get("output_format_ok"))
    categories = sorted({str(r.get("output_format_category", "unknown")) for r in results})
    return {
        "ok": ok,
        "bad": n - ok,
        "ok_rate": round(ok / n, 4) if n else 0.0,
        "category_counts": {
            cat: sum(1 for r in results if r.get("output_format_category") == cat)
            for cat in categories
        },
    }


def _grade_run(run_dir: Path, cases_root: Path, report_out: str | None) -> int:
    """Grade every <case_id>.txt under run_dir against its case manifest."""
    case_index: dict[str, Path] = {p.parent.name: p.parent for p in cases_root.rglob("case.json")}
    if not case_index:
        print(f"No case.json under {cases_root}", file=sys.stderr)
        return 1
    raw_files = sorted(run_dir.glob("*.txt"))
    if not raw_files:
        print(f"No <case_id>.txt under {run_dir}", file=sys.stderr)
        return 1

    results: list[dict] = []
    missing_case = 0
    for f in raw_files:
        cid = f.stem
        cd = case_index.get(cid)
        if cd is None:
            missing_case += 1
            continue
        raw = f.read_text(encoding="utf-8")
        results.append(grade_case(cd, raw))

    # Aggregate.
    n = len(results)
    by_task: dict[str, list[dict]] = {}
    for r in results:
        by_task.setdefault(r["task"], []).append(r)

    verdict_counts = {v: sum(1 for r in results if r["verdict"] == v) for v in
                      {"pass", "wrong_value", "wrong_keys", "format_error", "refused", "truncated"}}

    per_task: list[dict] = []
    for task in sorted(by_task):
        rs = by_task[task]
        passes = sum(1 for r in rs if r["verdict"] == "pass")
        lo, hi = _wilson_ci(passes, len(rs))
        vc = {v: sum(1 for r in rs if r["verdict"] == v) for v in
              {"pass", "wrong_value", "wrong_keys", "format_error", "refused"}}
        per_task.append({
            "task": task,
            "task_display_name": TASK_DISPLAY_NAMES.get(task, task),
            "n": len(rs),
            "pass": passes,
            "pass_rate": round(passes / len(rs), 4) if rs else 0.0,
            "wilson_95_lo": round(lo, 4),
            "wilson_95_hi": round(hi, 4),
            "verdict_counts": vc,
            "output_format": _output_format_summary(rs),
        })

    overall_pass = sum(1 for r in results if r["verdict"] == "pass")
    overall_lo, overall_hi = _wilson_ci(overall_pass, n)
    report = {
        "run_dir": str(run_dir),
        "cases_root": str(cases_root),
        "n_graded": n,
        "n_missing_case_manifest": missing_case,
        "overall": {
            "pass": overall_pass,
            "pass_rate": round(overall_pass / n, 4) if n else 0.0,
            "wilson_95_lo": round(overall_lo, 4),
            "wilson_95_hi": round(overall_hi, 4),
            "verdict_counts": verdict_counts,
            "output_format": _output_format_summary(results),
        },
        "per_task": per_task,
        "results": results,
    }

    # Console summary.
    print(f"=== Recognition oracle report: {run_dir.name} ===")
    print(f"graded {n} cases (missing manifests: {missing_case})")
    print(f"overall pass: {overall_pass}/{n} = {report['overall']['pass_rate']:.3f} "
          f"[95% CI {report['overall']['wilson_95_lo']:.3f}–{report['overall']['wilson_95_hi']:.3f}]")
    print(f"verdict counts: {verdict_counts}")
    fmt = report["overall"]["output_format"]
    print(f"output format ok: {fmt['ok']}/{n} = {fmt['ok_rate']:.3f}; "
          f"categories: {fmt['category_counts']}")
    print()
    print(f"{'Task':42s}{'n':>5s}{'pass':>6s}{'rate':>8s}{'fmt_ok':>8s}{'95% CI':>22s}   vc")
    for row in per_task:
        ci = f"[{row['wilson_95_lo']:.3f}, {row['wilson_95_hi']:.3f}]"
        vc_short = ", ".join(f"{k}={v}" for k, v in row["verdict_counts"].items() if v)
        label = f"{row['task_display_name']} ({row['task']})"
        fmt_rate = row["output_format"]["ok_rate"]
        print(f"{label:42s}{row['n']:>5d}{row['pass']:>6d}{row['pass_rate']:>8.3f}"
              f"{fmt_rate:>8.3f}{ci:>22s}   {vc_short}")

    out = Path(report_out) if report_out else (run_dir / "oracle_report.json")
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"\nwrote {out}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--case", help="Path to a case directory.")
    ap.add_argument("--raw", help="Path to a file containing the raw model output.")
    ap.add_argument("--raw-text", help="Inline raw model output.")
    ap.add_argument(
        "--self-check",
        help="Recursively self-grade all case.json files under this dir; expect 100%% pass.",
    )
    ap.add_argument(
        "--grade-run",
        help="Directory of <case_id>.txt raw outputs from the runner; needs --cases-root.",
    )
    ap.add_argument(
        "--cases-root",
        help="Cases root (used with --grade-run to look up each case's manifest).",
    )
    ap.add_argument(
        "--report-out",
        help="Optional path to write the per-case grading report as JSON.",
    )
    args = ap.parse_args()

    if args.grade_run:
        if not args.cases_root:
            ap.error("--cases-root is required with --grade-run")
        return _grade_run(Path(args.grade_run), Path(args.cases_root), args.report_out)

    if args.self_check:
        root = Path(args.self_check)
        case_dirs = sorted(p.parent for p in root.rglob("case.json"))
        if not case_dirs:
            print(f"No case.json under {root}", file=sys.stderr)
            return 1
        results = [grade_with_expected_as_output(c) for c in case_dirs]
        n = len(results)
        passed = sum(1 for r in results if r["verdict"] == "pass")
        failed = [r for r in results if r["verdict"] != "pass"]
        print(f"[self-check] {passed}/{n} pass")
        if failed:
            for r in failed[:20]:
                print(f"  FAIL {r['case_id']} task={r['task']} verdict={r['verdict']} detail={r['detail']}")
            return 2
        return 0

    if not args.case:
        ap.error("--case required (or use --self-check)")
    if args.raw is None and args.raw_text is None:
        ap.error("--raw or --raw-text required")
    raw_text = args.raw_text if args.raw_text is not None else Path(args.raw).read_text()
    result = grade_case(Path(args.case), raw_text)
    print(json.dumps(result, indent=2))
    return 0 if result["verdict"] == "pass" else 3


if __name__ == "__main__":
    raise SystemExit(main())
