#!/usr/bin/env python3

import argparse
import json
import re
from pathlib import Path

from .ir_numeric import parse_numeric_literal
from .netlist_to_ir import parse_netlist_file, parse_netlist_text
from .pyspice_to_ir import parse_pyspice_file


def load_case(case_path: Path) -> dict:
    with case_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_ir_file(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def parse_input_to_ir(path: Path, input_format: str) -> dict:
    if input_format == "spice":
        return parse_netlist_file(path)
    if input_format == "pyspice":
        return parse_pyspice_file(path)
    if input_format == "ir":
        return load_ir_file(path)
    raise ValueError(f"Unsupported input format: {input_format}")


_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)


def _strip_code_fences(text: str) -> str:
    """Return the content of the first markdown code fence, else text unchanged.

    Spec: docs/specs/oracle-candidate-fence-normalization.md.
    """
    m = _FENCE_RE.search(text)
    return m.group(1) if m else text


def parse_candidate_to_ir(path: Path, input_format: str) -> dict:
    """Parse a model *candidate* to IR, tolerating a markdown code fence.

    Applies fence-stripping to SPICE candidates only (per spec); other formats
    and the expected ground-truth artifact use strict parse_input_to_ir.
    """
    if input_format == "spice":
        text = path.read_text(encoding="utf-8", errors="replace")
        return parse_netlist_text(_strip_code_fences(text))
    return parse_input_to_ir(path, input_format)

def _norm_atom(value: str) -> str:
    return str(value).strip().lower()


def _norm_device_name(name: str) -> str:
    return str(name).strip().upper()


_PASSIVE_SYMMETRIC_KINDS = {"resistor", "capacitor", "inductor"}
_GLOBAL_PORT_NODES = {"0", "gnd", "gnd!", "vdd", "vdd!", "vss", "vss!"}


def top_level_view(ir: dict) -> dict:
    if not isinstance(ir, dict):
        return {"devices": {}, "directives": []}
    devices = ir.get("devices")
    directives = ir.get("directives")
    if isinstance(devices, dict):
        return {
            "devices": devices,
            "directives": directives if isinstance(directives, list) else [],
        }
    top = ir.get("top_level")
    if isinstance(top, dict):
        top_devices = top.get("devices")
        top_directives = top.get("directives")
        return {
            "devices": top_devices if isinstance(top_devices, dict) else {},
            "directives": top_directives if isinstance(top_directives, list) else [],
        }
    return {"devices": {}, "directives": []}


def ir_device_topology_equal(expected: dict, actual: dict, *, relax_subckt_instance_order: bool = True) -> bool:
    """Compare two IR device dicts ignoring value/params.

    For symmetric passive devices (resistor, capacitor, inductor) node order
    is also ignored because those are undirected two-terminal elements.
    """
    if expected.get("kind") != actual.get("kind"):
        return False
    exp_nodes = expected.get("nodes", [])
    act_nodes = actual.get("nodes", [])
    if expected.get("kind") in _PASSIVE_SYMMETRIC_KINDS:
        return set(exp_nodes) == set(act_nodes)
    if expected.get("kind") == "subckt_instance" and relax_subckt_instance_order:
        # Compare by explicit connectivity map when available so argument order
        # differences are tolerated if port-node mapping is preserved.
        exp_conns = expected.get("connections")
        act_conns = actual.get("connections")
        if isinstance(exp_conns, list) and isinstance(act_conns, list):
            # Ignore connectivity pairs whose node is a global supply/ground net;
            # those ports may be explicitly present or omitted without changing
            # benchmark semantics for this comparison mode.
            exp_pairs = {
                (str(item.get("port")), str(item.get("node")))
                for item in exp_conns
                if isinstance(item, dict) and _norm_atom(str(item.get("node", ""))) not in _GLOBAL_PORT_NODES
            }
            act_pairs = {
                (str(item.get("port")), str(item.get("node")))
                for item in act_conns
                if isinstance(item, dict) and _norm_atom(str(item.get("node", ""))) not in _GLOBAL_PORT_NODES
            }
            return exp_pairs == act_pairs
    return exp_nodes == act_nodes


def _filter_nonsemantic_ports(ports: list[str]) -> set[str]:
    return {p for p in ports if _norm_atom(p) not in _GLOBAL_PORT_NODES}


def _subckt_semantic_equal(
    expected_subckt: dict,
    actual_subckt: dict,
    value_free_devices: set[str],
    *,
    relax_subckt_port_order: bool,
    relax_subckt_instance_order: bool,
) -> bool:
    exp_ports = expected_subckt.get("ports", [])
    act_ports = actual_subckt.get("ports", [])
    if not isinstance(exp_ports, list) or not isinstance(act_ports, list):
        return False
    if relax_subckt_port_order:
        # For extract tasks, port order is not semantic here; also ignore global ports.
        if _filter_nonsemantic_ports(exp_ports) != _filter_nonsemantic_ports(act_ports):
            return False
    else:
        # For non-extract tasks, port order is semantic (while still ignoring global rails).
        exp_seq = [p for p in exp_ports if _norm_atom(p) not in _GLOBAL_PORT_NODES]
        act_seq = [p for p in act_ports if _norm_atom(p) not in _GLOBAL_PORT_NODES]
        if exp_seq != act_seq:
            return False

    if expected_subckt.get("directives", []) != actual_subckt.get("directives", []):
        return False

    exp_devices = expected_subckt.get("devices", {})
    act_devices = actual_subckt.get("devices", {})
    if not isinstance(exp_devices, dict) or not isinstance(act_devices, dict):
        return False
    if set(exp_devices) != set(act_devices):
        return False

    for name in exp_devices:
        exp_dev = exp_devices[name]
        act_dev = act_devices[name]
        mismatch = (
            not ir_device_topology_equal(exp_dev, act_dev, relax_subckt_instance_order=relax_subckt_instance_order)
            if name in value_free_devices
            else not ir_objects_equal(exp_dev, act_dev)
        )
        if mismatch:
            return False
    return True


def compare_ir(
    expected: dict,
    actual: dict,
    value_free_devices: set[str] | None = None,
    *,
    relax_subckt_port_order: bool = False,
    relax_subckt_instance_order: bool = False,
    relax_subckt_names: set[str] | None = None,
) -> list[dict]:
    value_free: set[str] = value_free_devices or set()
    diagnostics: list[dict] = []

    expected_top = top_level_view(expected)
    actual_top = top_level_view(actual)

    expected_names = set(expected_top["devices"])
    actual_names = set(actual_top["devices"])

    for name in sorted(expected_names - actual_names):
        diagnostics.append(
            {
                "code": "DEVICE_MISSING",
                "layer": "structural",
                "message": f"Expected device {name} is missing.",
                "severity": "error",
                "details": {"device": name},
            }
        )

    for name in sorted(actual_names - expected_names):
        diagnostics.append(
            {
                "code": "DEVICE_EXTRA",
                "layer": "structural",
                "message": f"Unexpected device {name} is present.",
                "severity": "error",
                "details": {"device": name},
            }
        )

    relax_names = {str(n).strip().lower() for n in (relax_subckt_names or set())}

    for name in sorted(expected_names & actual_names):
        exp_dev = expected_top["devices"][name]
        act_dev = actual_top["devices"][name]
        # Always compare subckt instances by topology/connectivity semantics
        # rather than strict object equality.
        if exp_dev.get("kind") == "subckt_instance" and act_dev.get("kind") == "subckt_instance":
            exp_sub = str(exp_dev.get("subckt", "")).strip().lower()
            act_sub = str(act_dev.get("subckt", "")).strip().lower()
            per_subckt_relax = bool(relax_names) and exp_sub == act_sub and exp_sub in relax_names
            if relax_subckt_instance_order or per_subckt_relax:
                mismatch = not ir_device_topology_equal(exp_dev, act_dev, relax_subckt_instance_order=True)
            else:
                mismatch = not ir_objects_equal(exp_dev, act_dev)
        else:
            mismatch = (
                not ir_device_topology_equal(exp_dev, act_dev, relax_subckt_instance_order=relax_subckt_instance_order)
                if name in value_free
                else not ir_objects_equal(exp_dev, act_dev)
            )
        if mismatch:
            diagnostics.append(
                {
                    "code": "DEVICE_MISMATCH",
                    "layer": "structural",
                    "message": f"Device {name} does not match expected IR.",
                    "severity": "error",
                    "details": {
                        "device": name,
                        "expected": expected_top["devices"][name],
                        "actual": actual_top["devices"][name],
                    },
                }
            )

    if expected_top.get("directives", []) != actual_top.get("directives", []):
        diagnostics.append(
            {
                "code": "DIRECTIVE_MISMATCH",
                "layer": "structural",
                "message": "Directive lines do not match expected IR.",
                "severity": "error",
                "details": {
                    "expected": expected_top.get("directives", []),
                    "actual": actual_top.get("directives", []),
                },
            }
        )

    expected_subckts = expected.get("subckts", {})
    actual_subckts = actual.get("subckts", {})
    expected_subckt_names = set(expected_subckts)
    actual_subckt_names = set(actual_subckts)

    for name in sorted(expected_subckt_names - actual_subckt_names):
        diagnostics.append(
            {
                "code": "SUBCKT_MISSING",
                "layer": "structural",
                "message": f"Expected subckt {name} is missing.",
                "severity": "error",
                "details": {"subckt": name},
            }
        )

    for name in sorted(actual_subckt_names - expected_subckt_names):
        diagnostics.append(
            {
                "code": "SUBCKT_EXTRA",
                "layer": "structural",
                "message": f"Unexpected subckt {name} is present.",
                "severity": "error",
                "details": {"subckt": name},
            }
        )

    for name in sorted(expected_subckt_names & actual_subckt_names):
        per_subckt_relax = bool(relax_names) and str(name).strip().lower() in relax_names
        if not _subckt_semantic_equal(
            expected_subckts[name],
            actual_subckts[name],
            value_free,
            relax_subckt_port_order=relax_subckt_port_order or per_subckt_relax,
            relax_subckt_instance_order=relax_subckt_instance_order or per_subckt_relax,
        ):
            diagnostics.append(
                {
                    "code": "SUBCKT_MISMATCH",
                    "layer": "structural",
                    "message": f"Subckt {name} does not match expected IR.",
                    "severity": "error",
                    "details": {
                        "subckt": name,
                        "expected": expected_subckts[name],
                        "actual": actual_subckts[name],
                    },
                }
            )

    return diagnostics


def ir_objects_equal(expected, actual) -> bool:
    if isinstance(expected, dict) and isinstance(actual, dict):
        # Compare normalized numeric values semantically when available.
        if set(expected.keys()) == {"raw", "numeric"} and set(actual.keys()) == {"raw", "numeric"}:
            exp_numeric = parse_numeric_literal(str(expected["numeric"]))
            act_numeric = parse_numeric_literal(str(actual["numeric"]))
            if exp_numeric is not None and act_numeric is not None:
                return exp_numeric == act_numeric
            return expected["numeric"] == actual["numeric"]
        if set(expected.keys()) == {"raw"} and set(actual.keys()) == {"raw"}:
            return expected["raw"] == actual["raw"]
        if expected.keys() != actual.keys():
            return False
        # Symmetric two-terminal passive devices (R/C/L) have no node polarity;
        # compare their nodes as sets while keeping all other fields strict.
        if expected.get("kind") in _PASSIVE_SYMMETRIC_KINDS and "nodes" in expected:
            if set(expected["nodes"]) != set(actual.get("nodes", [])):
                return False
            return all(
                ir_objects_equal(expected[key], actual[key])
                for key in expected if key != "nodes"
            )
        return all(ir_objects_equal(expected[key], actual[key]) for key in expected)

    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return False
        return all(ir_objects_equal(left, right) for left, right in zip(expected, actual))

    return expected == actual


def format_normalized_ir(ir: dict) -> dict:
    top_level = top_level_view(ir)
    return {
        "format": ir.get("format", "spice_ir_v0"),
        "devices": top_level["devices"],
        "directives": top_level.get("directives", []),
        "subckts": ir.get("subckts", {}),
    }


_MOS_ROLE_INDEX = {"drain": 0, "gate": 1, "source": 2, "bulk": 3}
_TWO_TERM_ROLE_INDEX = {"terminal_1": 0, "terminal_2": 1}


def _numeric_equal_ir_value(ir_value, expected_literal: str) -> bool:
    """Compare an IR scalar value dict against a numeric literal string.

    IR stores scalars as {"raw": ..., "numeric": ...}. We compare via the parsed
    numeric value when available for stable equality across formatting.
    """
    exp = parse_numeric_literal(str(expected_literal))
    if exp is None:
        return False
    if not isinstance(ir_value, dict):
        return False
    numeric = ir_value.get("numeric")
    if numeric is None:
        return False
    act = parse_numeric_literal(str(numeric))
    return act == exp if act is not None else False


def _compound_step_satisfied(step: dict, actual_ir: dict) -> tuple[bool, dict]:
    top = top_level_view(actual_ir)
    devices: dict = top.get("devices", {}) if isinstance(top, dict) else {}

    kind = step.get("kind", "")

    if kind == "device_param_edit":
        dev_name = _norm_device_name(step["device"])
        param = str(step.get("param", "")).strip().lower()
        new_value = str(step.get("new_value", ""))
        dev = devices.get(dev_name)
        if not isinstance(dev, dict):
            return False, {"reason": "device_missing", "device": dev_name}
        if param == "value":
            if "value" not in dev:
                return False, {"reason": "device_has_no_value", "device": dev_name}
            ok = _numeric_equal_ir_value(dev["value"], new_value)
            return ok, {"device": dev_name, "param": "value", "expected": new_value}
        params = dev.get("params", {})
        if not isinstance(params, dict) or param not in params:
            return False, {"reason": "param_missing", "device": dev_name, "param": param}
        ok = _numeric_equal_ir_value(params[param], new_value)
        return ok, {"device": dev_name, "param": param, "expected": new_value}

    if kind == "device_add":
        dev_name = _norm_device_name(step["device"])
        dev = devices.get(dev_name)
        if not isinstance(dev, dict):
            return False, {"reason": "device_missing", "device": dev_name}
        dev_type = step.get("device_type")
        if dev_type == "mos":
            ok = (
                dev.get("kind") == "mos"
                and dev.get("nodes") == [_norm_atom(n) for n in step.get("nodes", [])]
                and _norm_atom(str(dev.get("model", ""))) == _norm_atom(str(step.get("model", "")))
                and _numeric_equal_ir_value((dev.get("params") or {}).get("w"), str(step.get("params", {}).get("w", "")))
                and _numeric_equal_ir_value((dev.get("params") or {}).get("l"), str(step.get("params", {}).get("l", "")))
            )
            return ok, {"device": dev_name}
        # two-terminal kinds
        expected_kind = {
            "resistor": "resistor",
            "capacitor": "capacitor",
            "inductor": "inductor",
            "voltage_source": "voltage_source",
            "current_source": "current_source",
            "diode": "diode",
        }.get(str(dev_type), str(dev_type))
        if dev.get("kind") != expected_kind:
            return False, {"reason": "kind_mismatch", "device": dev_name, "expected_kind": expected_kind, "actual_kind": dev.get("kind")}
        exp_nodes = [_norm_atom(n) for n in step.get("nodes", [])]
        act_nodes = dev.get("nodes", [])
        if expected_kind in _PASSIVE_SYMMETRIC_KINDS:
            if set(act_nodes) != set(exp_nodes):
                return False, {"reason": "nodes_mismatch", "device": dev_name}
        else:
            if act_nodes != exp_nodes:
                return False, {"reason": "nodes_mismatch", "device": dev_name}
        if "value" in step:
            ok = _numeric_equal_ir_value(dev.get("value"), str(step.get("value")))
            return ok, {"device": dev_name}
        return True, {"device": dev_name}

    if kind == "device_remove":
        dev_name = _norm_device_name(step["device"])
        return (dev_name not in devices), {"device": dev_name}

    if kind == "device_pin_reconnect":
        dev_name = _norm_device_name(step["device"])
        role = str(step.get("pin_role", "")).strip().lower()
        new_node = _norm_atom(str(step.get("new_node", "")))
        dev = devices.get(dev_name)
        if not isinstance(dev, dict):
            return False, {"reason": "device_missing", "device": dev_name}
        nodes = dev.get("nodes", [])
        if dev.get("kind") == "mos":
            idx = _MOS_ROLE_INDEX.get(role)
        else:
            idx = _TWO_TERM_ROLE_INDEX.get(role)
        if idx is None or not isinstance(nodes, list) or idx >= len(nodes):
            return False, {"reason": "role_invalid", "device": dev_name, "role": role}
        return nodes[idx] == new_node, {"device": dev_name, "role": role, "expected": new_node}

    if kind == "device_replace":
        old_dev = _norm_device_name(step["old_device"])
        new_dev = _norm_device_name(step["new_device"])
        if old_dev in devices:
            return False, {"reason": "old_device_still_present", "old_device": old_dev}
        dev = devices.get(new_dev)
        if not isinstance(dev, dict):
            return False, {"reason": "new_device_missing", "new_device": new_dev}
        new_type = step.get("new_device_type")
        if new_type == "mos":
            ok = (
                dev.get("kind") == "mos"
                and dev.get("nodes") == [_norm_atom(n) for n in step.get("nodes", [])]
                and _norm_atom(str(dev.get("model", ""))) == _norm_atom(str(step.get("model", "")))
                and _numeric_equal_ir_value((dev.get("params") or {}).get("w"), str(step.get("params", {}).get("w", "")))
                and _numeric_equal_ir_value((dev.get("params") or {}).get("l"), str(step.get("params", {}).get("l", "")))
            )
            return ok, {"old_device": old_dev, "new_device": new_dev}
        expected_kind = str(new_type)
        if dev.get("kind") != expected_kind:
            return False, {"reason": "kind_mismatch", "new_device": new_dev, "expected_kind": expected_kind, "actual_kind": dev.get("kind")}
        exp_nodes = [_norm_atom(n) for n in step.get("nodes", [])]
        act_nodes = dev.get("nodes", [])
        if expected_kind in _PASSIVE_SYMMETRIC_KINDS:
            if set(act_nodes) != set(exp_nodes):
                return False, {"reason": "nodes_mismatch", "new_device": new_dev}
        else:
            if act_nodes != exp_nodes:
                return False, {"reason": "nodes_mismatch", "new_device": new_dev}
        ok = _numeric_equal_ir_value(dev.get("value"), str(step.get("value")))
        return ok, {"old_device": old_dev, "new_device": new_dev}

    if kind == "node_rename_propagation":
        old_node = _norm_atom(str(step.get("old_node", "")))
        new_node = _norm_atom(str(step.get("new_node", "")))
        affected = [_norm_device_name(d) for d in step.get("affected_devices", [])]
        for dev_name in affected:
            dev = devices.get(dev_name)
            if not isinstance(dev, dict):
                return False, {"reason": "affected_device_missing", "device": dev_name}
            nodes = dev.get("nodes", [])
            if not isinstance(nodes, list):
                return False, {"reason": "device_nodes_invalid", "device": dev_name}
            if old_node in nodes:
                return False, {"reason": "old_node_still_present_in_affected", "device": dev_name}
            if new_node not in nodes:
                return False, {"reason": "new_node_missing_in_affected", "device": dev_name}
        # Also require that the old node no longer appears anywhere.
        for dev in devices.values():
            nodes = dev.get("nodes", [])
            if isinstance(nodes, list) and old_node in nodes:
                return False, {"reason": "old_node_still_present_global"}
        return True, {"old_node": old_node, "new_node": new_node}

    return False, {"reason": "unsupported_step_kind", "kind": kind}


def _compound_step_scope_view(step: dict, actual_ir: dict) -> dict:
    """Return the IR view that contains the compound step's target devices."""
    scope_subckt = str(step.get("scope_subckt", "")).strip()
    if not scope_subckt:
        return actual_ir

    subckts = actual_ir.get("subckts", {}) if isinstance(actual_ir, dict) else {}
    for name, subckt in subckts.items():
        if _norm_atom(name) == _norm_atom(scope_subckt) and isinstance(subckt, dict):
            return subckt

    # Let the existing per-step checks emit device/target-specific failures
    # when an output dropped the scoped subckt entirely.
    return {"devices": {}, "directives": []}


def evaluate(case_path: Path, output_path: Path, output_format: str, expected_format: str | None) -> dict:
    case = load_case(case_path)
    expected_path = Path(case["expected_artifact"]["path"])

    diagnostics: list[dict] = []
    syntax_pass = True

    resolved_expected_format = expected_format or case["expected_artifact"].get("format", "spice")

    try:
        expected_ir = format_normalized_ir(parse_input_to_ir(expected_path, resolved_expected_format))
    except (ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Expected artifact is not parseable by this evaluator: {exc}") from exc

    try:
        output_ir = format_normalized_ir(parse_candidate_to_ir(output_path, output_format))
    except (ValueError, json.JSONDecodeError, SyntaxError) as exc:
        syntax_pass = False
        output_ir = None
        diagnostics.append(
            {
                "code": "PARSE_FAILED",
                "layer": "syntax",
                "message": str(exc),
                "severity": "error",
                "details": {
                    "output_path": str(output_path),
                    "output_format": output_format,
                },
            }
        )

    oracle_hints = case.get("oracle_hints", {})
    value_free_devices = {d.upper() for d in oracle_hints.get("value_free_devices", [])}

    family = str(case.get("family", "")).strip().lower()
    relax_extract_port_order = family == "netlist_subckt_extract"
    # For subckt_port_add tasks, allow any insertion position as long as
    # subckt interface connectivity remains consistent between header and calls.
    relax_add_subckt_names: set[str] = set()
    for target in ((case.get("edit_intent") or {}).get("structured_targets") or []):
        if not isinstance(target, dict):
            continue
        if str(target.get("kind", "")).strip().lower() == "subckt_port_add":
            subckt_name = str(target.get("subckt_name", "")).strip()
            if subckt_name:
                relax_add_subckt_names.add(subckt_name.lower())

    if syntax_pass and output_ir is not None:
        diagnostics.extend(
            compare_ir(
                expected_ir,
                output_ir,
                value_free_devices=value_free_devices or None,
                relax_subckt_port_order=relax_extract_port_order,
                relax_subckt_instance_order=relax_extract_port_order,
                relax_subckt_names=relax_add_subckt_names,
            )
        )

    structural_pass = syntax_pass and not diagnostics
    locality_pass = structural_pass

    # Optional: for compound cases, attach a minimal "which step failed first" hint.
    # This is not used for scoring, only for debugging/reporting.
    if syntax_pass and output_ir is not None and case.get("family") == "netlist_basic_compound_edit_sequence":
        steps = (case.get("edit_intent") or {}).get("structured_targets", [])
        if isinstance(steps, list) and steps:
            step_results: list[dict] = []
            first_failed: int | None = None
            for idx, step in enumerate(steps, start=1):
                if not isinstance(step, dict):
                    continue
                ok, details = _compound_step_satisfied(
                    step,
                    _compound_step_scope_view(step, output_ir),
                )
                step_results.append({"step_index": idx, "kind": step.get("kind"), "pass": bool(ok), "details": details})
                if not ok and first_failed is None:
                    first_failed = idx
            diagnostics.append(
                {
                    "code": "COMPOUND_STEP_HINT",
                    "layer": "diagnostic",
                    "message": "Compound step hint (first failing step index is 1-based).",
                    "severity": "info",
                    "details": {
                        "first_failed_step_index": first_failed,
                        "step_results": step_results,
                    },
                }
            )

    return {
        "case_id": case["case_id"],
        "oracle_id": "oracle.ir_match",
        "oracle_version": "0.3.0",
        "syntax_pass": syntax_pass,
        "structural_pass": structural_pass,
        "behavioral_pass": None,
        "locality_pass": locality_pass,
        "diagnostics": diagnostics,
        "normalization_trace": [
            {
                "name": "parse_expected_to_ir",
                "applied": True,
                "details": {"format": resolved_expected_format},
            },
            {
                "name": "parse_output_to_ir",
                "applied": True,
                "details": {"format": output_format},
            },
            {
                "name": "compare_ir_objects",
                "applied": True,
                "details": {
                    "value_free_devices": sorted(value_free_devices) if value_free_devices else [],
                },
            },
        ],
        "pass": structural_pass,
    }


def spice_lines_are_noop(source_lines: list[str], expected_lines: list[str]) -> bool:
    """Return True if source and expected SPICE text are IR-equivalent (no effective edit).

    Used by generators to reject cases where the edit was normalised away.
    Returns False on any parse error (assume the case is not a no-op).
    """
    try:
        src_ir = format_normalized_ir(parse_netlist_text("\n".join(source_lines)))
        exp_ir = format_normalized_ir(parse_netlist_text("\n".join(expected_lines)))
    except Exception:
        return False
    diags = compare_ir(src_ir, exp_ir)
    return not any(d.get("severity") == "error" for d in diags)


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate spice, pyspice, or IR outputs by converting them to IR and comparing.")
    parser.add_argument("case", help="Path to case.json")
    parser.add_argument("output", help="Path to model output file")
    parser.add_argument("--output-format", choices=["spice", "pyspice", "ir"], required=True, help="Format of the model output file")
    parser.add_argument("--expected-format", choices=["spice", "pyspice", "ir"], help="Override expected artifact format")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    args = parser.parse_args()

    result = evaluate(Path(args.case), Path(args.output), args.output_format, args.expected_format)
    if args.pretty:
        print(json.dumps(result, indent=2))
    else:
        print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
