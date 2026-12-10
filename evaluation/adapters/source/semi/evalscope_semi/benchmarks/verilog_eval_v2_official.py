from __future__ import annotations

import re
from typing import Any


OFFICIAL_REVISION = "c498220d0a52248f8e3fdffe279075215bde2da6"
CODE_COMPLETE_SUBSET = "code-complete-iccad2023"
SYSTEM_PROMPTS = {
    CODE_COMPLETE_SUBSET: (
        "You only complete chats with syntax correct Verilog code. End the Verilog "
        "module code completion with 'endmodule'. Do not include module, input and "
        "output definitions."
    ),
    "spec-to-rtl": (
        "You are a Verilog RTL designer that only writes code using correct Verilog syntax."
    ),
}
CODE_COMPLETE_PREFIX = (
    "\n// Implement the Verilog module based on the following description. "
    "Assume that signals are positive clock/clk triggered unless otherwise stated.\n"
)
NO_EXPLANATION_SUFFIX = (
    "Enclose your code with [BEGIN] and [DONE]. Only output the code snippet\n"
    "and do NOT output anything else."
)


def official_prompt(case: dict[str, Any]) -> str:
    subset = str(case.get("subset", ""))
    prompt = str(case.get("input", {}).get("prompt", ""))
    if subset == CODE_COMPLETE_SUBSET:
        prefix = True
        lines: list[str] = []
        for line in prompt.splitlines():
            if "module TopModule" in line:
                lines.append("")
                prefix = False
            lines.append("// " + line if prefix else line)
        task_prompt = CODE_COMPLETE_PREFIX + "\n".join(lines)
    elif subset == "spec-to-rtl":
        task_prompt = (
            "\nQuestion:\n"
            + prompt.strip()
            + "\n\n"
            + NO_EXPLANATION_SUFFIX
            + "\n\nAnswer:\n"
        )
    else:
        raise ValueError(f"unsupported VerilogEval subset: {subset}")
    return "\n" + SYSTEM_PROMPTS[subset] + "\n" + task_prompt


def extract_verilog(model_output: str) -> str:
    begin_done = re.search(
        r"\[BEGIN\]\s*(.*?)\s*\[DONE\]", model_output, flags=re.IGNORECASE | re.DOTALL
    )
    if begin_done:
        return begin_done.group(1).strip()
    fences = re.findall(
        r"```(?:systemverilog|sv|verilog)?\s*\n(.*?)```",
        model_output,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if fences:
        return "\n\n".join(block.strip() for block in fences if block.strip()).strip()
    return model_output.strip()


def prepare_official_candidate(
    case: dict[str, Any], candidate: str
) -> tuple[dict[str, Any], str]:
    """Accept both official body completions and complete TopModule responses.

    The ICCAD code-complete prompt includes the module header. Models commonly
    return either the missing body or a complete module. The frozen harness
    should prepend the prompt header only for the former; otherwise it creates
    two nested module declarations and turns valid answers into compile errors.
    """
    if case.get("subset") != CODE_COMPLETE_SUBSET:
        return case, candidate
    if not re.search(r"\bmodule\s+TopModule\b", candidate, flags=re.IGNORECASE):
        return case, candidate
    if not re.search(r"\bendmodule\b", candidate, flags=re.IGNORECASE):
        return case, candidate
    prepared_case = {
        **case,
        "output": {**case.get("output", {}), "prefix": "", "suffix": ""},
    }
    return prepared_case, candidate
