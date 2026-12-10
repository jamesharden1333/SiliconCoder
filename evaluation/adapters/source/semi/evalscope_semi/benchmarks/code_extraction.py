from __future__ import annotations

import re


_FENCE = re.compile(r"```(?:\w+)?\s*\n?(.*?)```", re.DOTALL)
_CODE_TAG = re.compile(r"<code>\s*(.*?)\s*</code\s*>", re.DOTALL | re.IGNORECASE)
_MODULE = re.compile(r"(?ms)^\s*module\b.*?^\s*endmodule\b")


def extract_code(prediction: str, mode: str) -> str:
    text = prediction
    if "assistantfinal" in text:
        text = text.rsplit("assistantfinal", 1)[1]
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    code_blocks = _CODE_TAG.findall(text)
    if code_blocks:
        text = code_blocks[-1]
    fenced_blocks = _FENCE.findall(text)
    if fenced_blocks:
        text = fenced_blocks[-1]
    if mode == "verilog":
        modules = _MODULE.findall(text)
        return modules[-1].strip() if modules else text.strip()
    if mode == "notsotiny":
        lines = []
        for line in text.splitlines():
            stripped = line.strip().lower()
            if stripped.startswith("module ") or stripped.startswith("endmodule"):
                continue
            if "module implementation begin" in stripped or "module implementation end" in stripped:
                continue
            lines.append(line)
        return "\n".join(lines).strip()
    return text.strip()
