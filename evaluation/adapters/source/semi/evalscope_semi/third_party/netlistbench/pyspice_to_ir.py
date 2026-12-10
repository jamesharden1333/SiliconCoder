#!/usr/bin/env python3

import argparse
import ast
import json
from pathlib import Path

from .ir_numeric import normalize_scalar

def normalize_atom(value: str) -> str:
    return value.strip().lower()


def normalize_device_name(name: str) -> str:
    return name.strip().upper()


def expr_to_text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant):
        if node.value is None:
            return "none"
        text = normalize_atom(str(node.value))
        if text == "gnd":
            return "0"
        return text
    if isinstance(node, ast.Attribute):
        parts = []
        current = node
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            parts.append(current.id)
        text = ".".join(reversed(parts))
        if text.endswith(".gnd") or text == "gnd":
            return "0"
        return normalize_atom(text)
    if isinstance(node, ast.Name):
        if node.id.lower() == "gnd":
            return "0"
        return normalize_atom(node.id)
    try:
        return normalize_atom(ast.unparse(node))
    except Exception as exc:  # pragma: no cover - defensive
        raise ValueError(f"Unsupported expression: {ast.dump(node)}") from exc


def suffix_to_name(prefix: str, node: ast.AST) -> str:
    suffix = expr_to_text(node)
    if suffix.startswith(("'", '"')) and suffix.endswith(("'", '"')):
        suffix = suffix[1:-1]
    return normalize_device_name(f"{prefix}{suffix}")


def parse_resistor(call: ast.Call) -> dict:
    if len(call.args) < 4:
        raise ValueError("PySpice resistor call requires suffix, node1, node2, value")
    return {
        "kind": "resistor",
        "name": suffix_to_name("R", call.args[0]),
        "nodes": [expr_to_text(call.args[1]), expr_to_text(call.args[2])],
        "value": normalize_scalar(expr_to_text(call.args[3])),
    }


def parse_capacitor(call: ast.Call) -> dict:
    if len(call.args) < 4:
        raise ValueError("PySpice capacitor call requires suffix, node1, node2, value")
    return {
        "kind": "capacitor",
        "name": suffix_to_name("C", call.args[0]),
        "nodes": [expr_to_text(call.args[1]), expr_to_text(call.args[2])],
        "value": normalize_scalar(expr_to_text(call.args[3])),
    }


def parse_voltage_source(call: ast.Call) -> dict:
    if len(call.args) < 4:
        raise ValueError("PySpice voltage source call requires suffix, node1, node2, value")
    return {
        "kind": "voltage_source",
        "name": suffix_to_name("V", call.args[0]),
        "nodes": [expr_to_text(call.args[1]), expr_to_text(call.args[2])],
        "value": normalize_scalar(expr_to_text(call.args[3])),
    }


def parse_current_source(call: ast.Call) -> dict:
    if len(call.args) < 4:
        raise ValueError("PySpice current source call requires suffix, node1, node2, value")
    return {
        "kind": "current_source",
        "name": suffix_to_name("I", call.args[0]),
        "nodes": [expr_to_text(call.args[1]), expr_to_text(call.args[2])],
        "value": normalize_scalar(expr_to_text(call.args[3])),
    }


def parse_mosfet(call: ast.Call) -> dict:
    if len(call.args) < 6:
        raise ValueError("PySpice MOS call requires suffix, drain, gate, source, bulk, model")
    params = {normalize_atom(keyword.arg): expr_to_text(keyword.value) for keyword in call.keywords if keyword.arg}
    return {
        "kind": "mos",
        "name": suffix_to_name("M", call.args[0]),
        "nodes": [expr_to_text(call.args[1]), expr_to_text(call.args[2]), expr_to_text(call.args[3]), expr_to_text(call.args[4])],
        "model": expr_to_text(call.args[5]),
        "params": {key: normalize_scalar(value) for key, value in params.items()},
    }


def parse_inductor(call: ast.Call) -> dict:
    if len(call.args) < 4:
        raise ValueError("PySpice inductor call requires suffix, node1, node2, value")
    return {
        "kind": "inductor",
        "name": suffix_to_name("L", call.args[0]),
        "nodes": [expr_to_text(call.args[1]), expr_to_text(call.args[2])],
        "value": normalize_scalar(expr_to_text(call.args[3])),
    }


def parse_diode(call: ast.Call) -> dict:
    if len(call.args) < 4:
        raise ValueError("PySpice diode call requires suffix, node1, node2, model")
    return {
        "kind": "diode",
        "name": suffix_to_name("D", call.args[0]),
        "nodes": [expr_to_text(call.args[1]), expr_to_text(call.args[2])],
        "model": expr_to_text(call.args[3]),
    }


def parse_subckt_instance(call: ast.Call) -> dict:
    if len(call.args) < 3:
        raise ValueError("PySpice X call requires suffix, subckt name, and nodes")
    return {
        "kind": "subckt_instance",
        "name": suffix_to_name("X", call.args[0]),
        "nodes": [expr_to_text(node) for node in call.args[2:]],
        "subckt": expr_to_text(call.args[1]),
    }


def add_explicit_subckt_connections(devices: dict[str, dict], subckts: dict[str, dict]) -> None:
    for device in devices.values():
        if device.get("kind") != "subckt_instance":
            continue
        subckt = subckts.get(device["subckt"])
        if subckt is None:
            continue
        ports = subckt["ports"]
        nodes = device["nodes"]
        if len(ports) != len(nodes):
            continue
        device["connections"] = [
            {"port": port, "node": node}
            for port, node in zip(ports, nodes, strict=True)
        ]


def parse_device_call(call: ast.Call) -> dict | None:
    if not isinstance(call.func, ast.Attribute) or not isinstance(call.func.value, ast.Name):
        return None

    attr = call.func.attr
    if attr == "R":
        return parse_resistor(call)
    if attr == "C":
        return parse_capacitor(call)
    if attr == "V":
        return parse_voltage_source(call)
    if attr == "I":
        return parse_current_source(call)
    if attr in {"M", "MOSFET"}:
        return parse_mosfet(call)
    if attr == "L":
        return parse_inductor(call)
    if attr == "D":
        return parse_diode(call)
    if attr == "X":
        return parse_subckt_instance(call)
    return None


def add_device(devices: dict[str, dict], device: dict) -> None:
    name = device["name"]
    if name in devices:
        raise ValueError(f"Duplicate device name: {name}")
    devices[name] = device


def parse_class_subckt(class_def: ast.ClassDef) -> dict | None:
    base_names = {expr_to_text(base) for base in class_def.bases}
    if not {"subcircuit", "subcircuitfactory"} & base_names:
        return None

    subckt_name: str | None = None
    ports: list[str] = []
    devices: dict[str, dict] = {}

    for stmt in class_def.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target = stmt.targets[0].id
            if target == "__name__":
                subckt_name = expr_to_text(stmt.value)
            elif target == "__nodes__":
                if isinstance(stmt.value, (ast.Tuple, ast.List)):
                    ports = [expr_to_text(node) for node in stmt.value.elts]
                elif isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                    # Single-element tuple written without trailing comma: ('port')
                    ports = [stmt.value.value]
                else:
                    raise ValueError("__nodes__ must be a tuple or list")
        elif isinstance(stmt, ast.FunctionDef) and stmt.name == "__init__":
            for inner in ast.walk(stmt):
                if not isinstance(inner, ast.Call):
                    continue
                device = parse_device_call(inner)
                if device is not None:
                    add_device(devices, device)

    if subckt_name is None:
        subckt_name = normalize_atom(class_def.name)

    return {
        "name": subckt_name,
        "ports": ports,
        "devices": devices,
        "directives": [],
    }


def _strip_model_noise(text: str) -> str:
    """Strip common model output noise before/after the Python code block."""
    lines = text.splitlines()

    # Strip trailing code fence
    while lines and lines[-1].strip() in {"```", "~~~"}:
        lines.pop()

    # Strip leading non-Python lines: code fence markers, bare colons,
    # blank lines, or any line that clearly isn't Python syntax.
    _PYTHON_START = ("from ", "import ", "#", "class ", "def ", "circuit", "    ")
    while lines:
        first = lines[0].strip()
        if first.startswith("```") or first.startswith("~~~"):
            lines.pop(0)
        elif first == ":" or first == "":
            lines.pop(0)
        elif not any(first.startswith(p) for p in _PYTHON_START):
            # Heuristic: if the line doesn't look like Python, drop it
            lines.pop(0)
        else:
            break

    return "\n".join(lines)


def parse_pyspice_text(text: str) -> dict:
    text = _strip_model_noise(text)
    tree = ast.parse(text)
    top_level_devices: dict[str, dict] = {}
    subckts_by_class: dict[str, dict] = {}
    referenced_subckts: set[str] = set()

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            subckt = parse_class_subckt(node)
            if subckt is not None:
                subckts_by_class[node.name] = subckt
                subckts_by_class[subckt["name"]] = subckt

    for node in tree.body:
        if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
            attr = call.func.attr
            if attr == "subcircuit":
                if not call.args:
                    raise ValueError("circuit.subcircuit() requires a subcircuit instance")
                instance_expr = call.args[0]
                if isinstance(instance_expr, ast.Call):
                    class_name = expr_to_text(instance_expr.func)
                    if class_name not in subckts_by_class:
                        raise ValueError(f"Unknown subcircuit class referenced: {class_name}")
                    referenced_subckts.add(subckts_by_class[class_name]["name"])
                continue
            device = parse_device_call(call)
            if device is not None:
                add_device(top_level_devices, device)

    subckts = {
        name: {
            "name": subckt["name"],
            "ports": subckt["ports"],
            "devices": subckt["devices"],
            "directives": [],
        }
        for name, subckt in sorted(
            {
                subckt["name"]: subckt
                for subckt in subckts_by_class.values()
                if subckt["name"] in referenced_subckts
            }.items()
        )
    }

    for scope_devices in [top_level_devices, *(entry["devices"] for entry in subckts.values())]:
        add_explicit_subckt_connections(scope_devices, subckts)

    return {
        "format": "spice_ir_v0",
        "devices": top_level_devices,
        "directives": [],
        "subckts": subckts,
    }


def parse_pyspice_file(path: Path) -> dict:
    return parse_pyspice_text(path.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert a limited PySpice circuit description into spice_ir_v0 JSON.")
    parser.add_argument("input", help="Path to the input PySpice Python file")
    parser.add_argument("--out", help="Optional path to write the IR JSON")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    args = parser.parse_args()

    ir = parse_pyspice_file(Path(args.input))
    output_text = json.dumps(ir, indent=2 if args.pretty else None)

    if args.out:
        Path(args.out).write_text(output_text + ("\n" if not output_text.endswith("\n") else ""), encoding="utf-8")
    else:
        print(output_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
