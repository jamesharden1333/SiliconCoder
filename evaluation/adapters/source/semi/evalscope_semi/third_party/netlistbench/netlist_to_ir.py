#!/usr/bin/env python3

import argparse
import json
from pathlib import Path

from .ir_numeric import normalize_scalar

SUPPORTED_DEVICE_KINDS = {"m", "r", "c", "l", "v", "i", "d", "x"}


def normalize_atom(value: str) -> str:
    return value.strip().lower()


def normalize_device_name(name: str) -> str:
    return name.strip().upper()


def parse_param_tokens(tokens: list[str]) -> dict[str, str]:
    params: dict[str, str] = {}
    for token in tokens:
        if "=" not in token:
            raise ValueError(f"Unsupported parameter token: {token}")
        key, value = token.split("=", 1)
        params[normalize_atom(key)] = normalize_atom(value)
    return params


def parse_device_line(line: str) -> dict:
    tokens = line.split()
    if not tokens:
        raise ValueError("Empty device line")

    name = tokens[0]
    kind = name[0].lower()
    if kind not in SUPPORTED_DEVICE_KINDS:
        raise ValueError(f"Unsupported device kind in line: {line}")

    if kind == "m":
        if len(tokens) < 6:
            raise ValueError(f"Malformed MOS line: {line}")
        nodes = [normalize_atom(tok) for tok in tokens[1:5]]
        model = normalize_atom(tokens[5])
        params = parse_param_tokens(tokens[6:])
        return {
            "kind": "mos",
            "name": normalize_device_name(name),
            "nodes": nodes,
            "model": model,
            "params": {key: normalize_scalar(value) for key, value in params.items()},
        }

    if kind in {"r", "c", "l", "v", "i"}:
        # Accept both:
        # - V/I/R/C/L <n1> <n2> <value>
        # - V/I <n1> <n2> DC <value>
        # - V/I <n1> <n2> DC <value> AC <value>
        # - V/I <n1> <n2> <value> AC <value>
        if kind in {"v", "i"} and len(tokens) >= 4:
            name = normalize_device_name(tokens[0])
            nodes = [normalize_atom(tokens[1]), normalize_atom(tokens[2])]
            tail = tokens[3:]
            dc_value: str | None = None
            ac_value: str | None = None
            idx = 0
            while idx < len(tail):
                tok = tail[idx].lower()
                if tok == "dc" and idx + 1 < len(tail):
                    dc_value = tail[idx + 1]
                    idx += 2
                    continue
                if tok == "ac" and idx + 1 < len(tail):
                    ac_value = tail[idx + 1]
                    idx += 2
                    continue
                if dc_value is None:
                    dc_value = tail[idx]
                idx += 1
            if dc_value is None:
                raise ValueError(f"Malformed {kind.upper()} line: {line}")
            out = {
                "kind": {
                    "v": "voltage_source",
                    "i": "current_source",
                }[kind],
                "name": name,
                "nodes": nodes,
                "value": normalize_scalar(dc_value),
            }
            if ac_value is not None:
                out["ac_value"] = normalize_scalar(ac_value)
            return out
        if len(tokens) != 4:
            raise ValueError(f"Malformed {kind.upper()} line: {line}")
        return {
            "kind": {
                "r": "resistor",
                "c": "capacitor",
                "l": "inductor",
                "v": "voltage_source",
                "i": "current_source",
            }[kind],
            "name": normalize_device_name(name),
            "nodes": [normalize_atom(tokens[1]), normalize_atom(tokens[2])],
            "value": normalize_scalar(tokens[3]),
        }

    if kind == "d":
        if len(tokens) != 4:
            raise ValueError(f"Malformed D line: {line}")
        return {
            "kind": "diode",
            "name": normalize_device_name(name),
            "nodes": [normalize_atom(tokens[1]), normalize_atom(tokens[2])],
            "model": normalize_atom(tokens[3]),
        }

    if kind == "x":
        if len(tokens) < 3:
            raise ValueError(f"Malformed X line: {line}")
        return {
            "kind": "subckt_instance",
            "name": normalize_device_name(name),
            "nodes": [normalize_atom(tok) for tok in tokens[1:-1]],
            "subckt": normalize_atom(tokens[-1]),
        }

    raise ValueError(f"Unsupported line: {line}")


def add_explicit_subckt_connections(devices: dict[str, dict], subckts: dict[str, dict]) -> None:
    for device in devices.values():
        if device.get("kind") != "subckt_instance":
            continue
        subckt_name = device["subckt"]
        subckt = subckts.get(subckt_name)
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


def parse_netlist_text(text: str) -> dict:
    top_level_devices: dict[str, dict] = {}
    top_level_directives: list[str] = []
    subckts: dict[str, dict] = {}
    current_scope_devices = top_level_devices
    current_scope_directives = top_level_directives
    current_subckt_name: str | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("*"):
            continue
        if line.startswith("."):
            tokens = line.split()
            directive = normalize_atom(tokens[0])

            if directive == ".subckt":
                if current_subckt_name is not None:
                    raise ValueError("Nested .subckt definitions are not supported")
                if len(tokens) < 2:
                    raise ValueError("Malformed .subckt line")
                subckt_name = normalize_atom(tokens[1])
                if subckt_name in subckts:
                    raise ValueError(f"Duplicate subckt definition: {subckt_name}")
                subckts[subckt_name] = {
                    "name": subckt_name,
                    "ports": [normalize_atom(token) for token in tokens[2:]],
                    "devices": {},
                    "directives": [],
                }
                current_subckt_name = subckt_name
                current_scope_devices = subckts[subckt_name]["devices"]
                current_scope_directives = subckts[subckt_name]["directives"]
                continue

            if directive == ".ends":
                if current_subckt_name is None:
                    raise ValueError(".ends without active .subckt")
                # Accept both `.ends` and `.ends <name>`.
                # When a name is present, do not require exact match; this keeps
                # parsing tolerant to formatting/name-annotation differences.
                current_subckt_name = None
                current_scope_devices = top_level_devices
                current_scope_directives = top_level_directives
                continue

            if directive != ".end":
                current_scope_directives.append(normalize_atom(line))
            continue

        device = parse_device_line(line)
        name = device["name"]
        if name in current_scope_devices:
            raise ValueError(f"Duplicate device name: {name}")
        current_scope_devices[name] = device

    if current_subckt_name is not None:
        raise ValueError(f"Missing .ends for active .subckt {current_subckt_name}")

    for scope_devices in [top_level_devices, *(entry["devices"] for entry in subckts.values())]:
        add_explicit_subckt_connections(scope_devices, subckts)

    return {
        "format": "spice_ir_v0",
        "devices": top_level_devices,
        "directives": sorted(top_level_directives),
        "subckts": {
            name: {
                "name": entry["name"],
                "ports": entry["ports"],
                "devices": entry["devices"],
                "directives": sorted(entry["directives"]),
            }
            for name, entry in sorted(subckts.items())
        },
    }


def parse_netlist_file(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    return parse_netlist_text(text)


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert a supported SPICE netlist into a simple IR JSON.")
    parser.add_argument("input", help="Path to the input SPICE netlist")
    parser.add_argument("--out", help="Optional path to write the IR JSON")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    args = parser.parse_args()

    ir = parse_netlist_file(Path(args.input))
    output_text = json.dumps(ir, indent=2 if args.pretty else None)

    if args.out:
        Path(args.out).write_text(output_text + ("\n" if not output_text.endswith("\n") else ""), encoding="utf-8")
    else:
        print(output_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
