"""Software background and compact Debug candidate catalogs."""

from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

from pathlib import Path
from typing import Any
import json
import os


SOFTWARE_CONTEXTS = {
    "circt": "CIRCT 面向硬件设计的编译器基础设施，与 MLIR/LLVM 生态相关。关注中间表示、变换、合法化和代码生成；具体语义以源码为准。",
    "cva6": "CVA6 是 RISC-V 处理器核项目。相关仓库可能涉及处理器实现、配置、集成或验证；按源码区分硬件行为与辅助工具逻辑。",
    "librelane": "LibreLane 面向数字芯片实现流程的组织和自动化。相关代码可涉及流程步骤、工具调用、设计产物和结果检查；不要假定工具链已安装。",
    "openroad": "OpenROAD 面向数字芯片物理设计自动化。关注设计数据库、几何、布局布线、约束与流程集成，保留源码中的接口和单位约定。",
    "opensta": "OpenSTA 是静态时序分析软件。相关代码可能处理网表、时序约束、延迟或时序图；从代码确定量的含义、单位和传播规则。",
    "opentitan": "OpenTitan 是开源安全芯片项目。相关仓库可包含硬件、固件、验证及生成工具；按实际文件职责出题，不猜测安全模型。",
    "siliconcompiler": "SiliconCompiler 面向芯片设计流程的配置、执行和工具集成。区分流程编排逻辑与被调用工具的算法。",
    "surelog_uhdm": "Surelog/UHDM 与 SystemVerilog 前端及设计模型表示相关。区分解析、预处理、展开、模型遍历和序列化职责。",
    "symbiyosys": "SymbiYosys 与基于 Yosys 的硬件形式验证流程相关。区分属性检查、验证任务、引擎和结果处理。",
    "cocotb": "cocotb 使用 Python 支持 HDL 仿真测试。关注协程、触发器、仿真时间、信号访问和测试断言，仅使用源码明确的调度语义。",
    "ibex": "Ibex 是 RISC-V 处理器核项目。相关仓库可包含 RTL、配置、验证和集成工具；范围以 seed 的真实职责为准。",
    "icarus": "Icarus Verilog 与 Verilog 编译和仿真相关。仓库既可能包含 HDL，也可能包含编译器、运行时或测试工具；语言和执行方式由 seed 决定。",
    "ihp": "IHP 分类与半导体工艺、PDK 及其设计工具生态相关。相关代码可处理工艺数据、器件、版图或工具集成，不猜测工艺参数。",
    "klayout": "KLayout 是芯片版图查看与编辑软件，并提供脚本化操作能力。关注几何、层、单元层次、PCell 和版图检查，按源码确定数据库单位和 API。",
    "ngspice": "ngspice 是电路仿真软件。相关代码可涉及网表、器件模型、数值计算、仿真控制或结果处理，保持源码中的单位和误差判据。",
    "open_pdks": "open_pdks 与工艺设计套件的构建、整理和工具集成相关。相关代码可处理工艺数据、文件转换和生成产物，不把安装脚本改成电路题。",
    "openvaf": "OpenVAF 是与 Verilog-A 器件模型相关的编译器项目。相关代码可涉及语言前端、模型语义、变换或代码生成。",
    "slang": "Slang 指 SystemVerilog 编译器及相关工具生态，可能涉及解析、语法树、语义分析、设计展开、语言服务、索引和转换；不能因软件名把 C++ 工具改成 HDL 题。",
    "verible": "Verible 提供 Verilog/SystemVerilog 分析、风格检查及格式化工具。区分 token/语法规则、文本变换与硬件功能正确性。",
    "verilator": "Verilator 与 Verilog/SystemVerilog 模型编译、检查和仿真生态相关；不要由软件名称推定当前 seed 的实现语言。",
    "xschem": "Xschem 是电路原理图编辑及网表生成软件。相关代码可能处理符号、连接、属性、交互或网表，仅在源码支持时要求图形或仿真环境。",
    "yosys": "Yosys 是硬件逻辑综合框架。相关代码可能涉及 HDL 前端、中间表示、设计变换、优化、映射或流程脚本，保持实际设计语义和接口约束。",
}


def _debug_preset(
    name: str,
    candidate_types: list[str],
    invariant: str,
    source_signals: list[str],
    verification: list[str],
) -> dict[str, Any]:
    return {
        "name": name,
        "candidate_types": candidate_types,
        "invariant": invariant,
        "source_signals": source_signals,
        "verification": verification,
    }


DEBUG_PRESET_GROUPS = {
    "compiler_frontend": (
        _debug_preset(
            "parser_boundary",
            ["control_logic/wrong_boundary_condition", "data_computation/wrong_index"],
            "Tokens, syntax nodes, and source ranges cover exactly the language constructs intended by the parser.",
            ["lexer", "parser", "token", "syntax", "source range", "span"],
            ["parser regression", "diagnostic range check"],
        ),
        _debug_preset(
            "scope_binding",
            [
                "interface_connectivity/wrong_result_mapping",
                "interface_connectivity/wrong_argument_binding",
            ],
            "Names, symbols, arguments, and model objects remain bound to the correct scope and declaration.",
            ["scope", "symbol", "bind", "lookup", "instance", "AST"],
            ["semantic analysis", "binding regression"],
        ),
        _debug_preset(
            "type_semantics",
            ["type_representation/wrong_width", "type_representation/wrong_conversion"],
            "Elaborated types preserve language-defined width, signedness, and conversion semantics.",
            ["type", "width", "signed", "cast", "conversion"],
            ["type checking", "elaboration regression"],
        ),
    ),
    "compiler_ir": (
        _debug_preset(
            "ir_rewrite_mapping",
            [
                "interface_connectivity/wrong_result_mapping",
                "data_computation/wrong_index",
            ],
            "An IR transformation preserves operand/result correspondence, ownership, and operation invariants.",
            ["operation", "operand", "result", "rewrite", "pattern", "builder"],
            ["IR verification", "focused rewrite test"],
        ),
        _debug_preset(
            "type_legalization",
            ["type_representation/wrong_type", "type_representation/wrong_conversion"],
            "A lowering produces the representation required by the next IR or code-generation stage.",
            ["type", "cast", "conversion", "legalize", "lower"],
            ["IR/type verifier", "lowering regression"],
        ),
        _debug_preset(
            "pass_precondition",
            [
                "control_logic/wrong_branch_condition",
                "state_lifecycle/missing_state_update",
            ],
            "A pass runs only when its preconditions hold and leaves the expected transformed state.",
            ["pass", "pipeline", "precondition", "run", "transform"],
            ["pass pipeline test", "before/after IR comparison"],
        ),
    ),
    "rtl": (
        _debug_preset(
            "pipeline_state_and_reset",
            [
                "state_lifecycle/wrong_reset_value",
                "state_lifecycle/wrong_state_transition",
                "temporal_ordering/wrong_cycle_alignment",
            ],
            "Pipeline and control state reset, advance, and retire on the cycles specified by the RTL contract.",
            ["always_ff", "reset", "state", "pipeline", "valid", "ready"],
            ["HDL simulation", "reset and transaction checks"],
        ),
        _debug_preset(
            "protocol_and_enable",
            [
                "control_logic/wrong_enable_condition",
                "interface_connectivity/wrong_signal_binding",
            ],
            "A transaction is accepted, stalled, and completed only when the actual handshake conditions hold.",
            ["valid", "ready", "enable", "stall", "handshake"],
            ["HDL simulation", "handshake trace"],
        ),
        _debug_preset(
            "width_and_exception_boundary",
            [
                "type_representation/wrong_width",
                "control_logic/wrong_boundary_condition",
            ],
            "Architectural values and exceptional cases retain their specified width and boundaries.",
            ["logic [", "width", "exception", "cause", "boundary"],
            ["directed simulation", "synthesis or simulation"],
        ),
    ),
    "hdl_frontend": (
        _debug_preset(
            "elaboration_and_connectivity",
            [
                "interface_connectivity/wrong_result_mapping",
                "interface_connectivity/wrong_argument_binding",
            ],
            "HDL constructs elaborate into the intended hierarchy, ports, and behavioral objects.",
            ["parse", "elaborate", "module", "port", "scope", "instance"],
            ["compile regression", "elaborated design query"],
        ),
        _debug_preset(
            "event_and_scheduling",
            [
                "temporal_ordering/wrong_assignment_semantics",
                "temporal_ordering/wrong_cycle_alignment",
            ],
            "Events and updates occur in the language-defined simulation order.",
            ["event", "schedule", "delta", "nonblocking", "net", "update"],
            ["small simulation", "event assertion"],
        ),
        _debug_preset(
            "width_and_value_semantics",
            ["type_representation/wrong_width", "type_representation/wrong_signedness"],
            "Expression sizing and four-state values follow HDL representation rules.",
            ["width", "signed", "x", "z", "bit", "expression"],
            ["compile and simulation", "sized-expression regression"],
        ),
    ),
    "flow": (
        _debug_preset(
            "task_graph_and_artifacts",
            [
                "state_lifecycle/missing_state_update",
                "interface_connectivity/wrong_result_mapping",
            ],
            "Each flow step consumes intended inputs and publishes the correct artifact and status for the next step.",
            ["step", "task", "artifact", "result", "status", "state"],
            ["focused flow test", "artifact/status assertion"],
        ),
        _debug_preset(
            "option_propagation",
            [
                "interface_connectivity/wrong_argument_binding",
                "data_computation/wrong_assignment_source",
            ],
            "A user option reaches the intended task with its value intact.",
            ["option", "constraint", "config", "argument", "settings"],
            ["minimal flow invocation", "captured arguments"],
        ),
        _debug_preset(
            "completion_and_retry",
            ["control_logic/wrong_branch_condition", "state_lifecycle/stale_state"],
            "Completion, failure, and retry states reflect the actual task outcome.",
            ["status", "success", "failure", "complete", "retry", "return"],
            ["success/failure matrix", "status assertion"],
        ),
    ),
    "geometry": (
        _debug_preset(
            "dbu_and_geometry",
            [
                "type_representation/wrong_dbu_conversion",
                "data_computation/wrong_coordinate",
                "data_computation/wrong_geometry_formula",
            ],
            "Physical dimensions and coordinates convert between user units and database units without changing geometry intent.",
            ["dbu", "to_itype", "to_dtype", "box", "point", "um", "nm"],
            ["batch geometry assertion", "coordinate check"],
        ),
        _debug_preset(
            "layer_and_hierarchy",
            [
                "interface_connectivity/wrong_layer_binding",
                "state_lifecycle/wrong_hierarchy_update",
            ],
            "Shapes are inserted into the intended layer and cell hierarchy with the correct transform.",
            ["layer", "cell", "hierarchy", "instance", "transform", "insert"],
            ["layout query", "layer/count assertion"],
        ),
        _debug_preset(
            "rule_and_parameter_boundary",
            [
                "control_logic/wrong_boundary_condition",
                "data_computation/wrong_layer_operation",
            ],
            "PCell or DRC behavior applies parameters and rule thresholds to the intended geometries.",
            ["produce_impl", "DRC", "width", "space", "threshold", "edge"],
            ["parameter sweep", "violation geometry/count"],
        ),
    ),
    "physical_database": (
        _debug_preset(
            "technology_mapping",
            [
                "interface_connectivity/wrong_result_mapping",
                "interface_connectivity/wrong_layer_binding",
            ],
            "Technology files, devices, terminals, and layers remain mapped to intended objects.",
            ["layer", "device", "terminal", "technology", "mapping", "model"],
            ["small EDA flow", "mapping assertion"],
        ),
        _debug_preset(
            "geometry_and_units",
            [
                "data_computation/wrong_geometry_formula",
                "type_representation/wrong_precision_or_unit",
            ],
            "Technology-specific dimensions preserve source-defined units and spatial relationships.",
            ["geometry", "dimension", "unit", "coordinate", "width"],
            ["geometry assertion", "technology data check"],
        ),
        _debug_preset(
            "parameter_boundary",
            [
                "control_logic/wrong_boundary_condition",
                "type_representation/wrong_conversion",
            ],
            "Technology parameters accept and reject exactly the legal values defined by the implementation.",
            ["parameter", "min", "max", "guard", "valid", "range"],
            ["parameter sweep", "boundary checks"],
        ),
    ),
    "timing": (
        _debug_preset(
            "timing_graph_propagation",
            [
                "interface_connectivity/wrong_result_mapping",
                "temporal_ordering/wrong_cycle_alignment",
            ],
            "Arrival, required, and slack values propagate along the intended timing graph edges.",
            ["timing", "arrival", "required", "slack", "edge", "graph"],
            ["small timing graph", "arrival/slack assertion"],
        ),
        _debug_preset(
            "delay_and_units",
            [
                "data_computation/wrong_operator",
                "type_representation/wrong_precision_or_unit",
            ],
            "Delay arithmetic preserves source-defined sign, unit, precision, and accumulation rules.",
            ["delay", "slew", "cap", "rise", "fall", "unit"],
            ["golden timing values", "boundary delay test"],
        ),
        _debug_preset(
            "clock_edge_boundary",
            [
                "temporal_ordering/wrong_clock_edge",
                "control_logic/wrong_boundary_condition",
            ],
            "Clock edges and timing exceptions apply to exactly the source-defined endpoints and boundaries.",
            ["clock", "posedge", "negedge", "endpoint", "exception"],
            ["clock constraint test", "endpoint inclusion check"],
        ),
    ),
    "formal": (
        _debug_preset(
            "property_and_trace_mapping",
            [
                "interface_connectivity/wrong_result_mapping",
                "expectation_diagnostic/wrong_expected_value",
            ],
            "A property, engine result, and counterexample trace remain associated with the intended design.",
            ["property", "assert", "trace", "engine", "result", "counterexample"],
            ["small formal run", "trace/result assertion"],
        ),
        _debug_preset(
            "temporal_property_boundary",
            [
                "temporal_ordering/wrong_cycle_alignment",
                "control_logic/wrong_boundary_condition",
            ],
            "Temporal assumptions and conclusions cover exact cycles and reset boundaries required by the property.",
            ["always", "past", "clock", "reset", "assume", "assert"],
            ["bounded proof", "counterexample comparison"],
        ),
        _debug_preset(
            "verification_state_flow",
            [
                "state_lifecycle/wrong_state_transition",
                "control_logic/wrong_branch_condition",
            ],
            "Verification setup, engine selection, and result handling advance through intended states.",
            ["mode", "engine", "prepare", "run", "status", "finish"],
            ["targeted verification flow", "status check"],
        ),
    ),
    "cocotb": (
        _debug_preset(
            "coroutine_and_trigger_order",
            [
                "temporal_ordering/wrong_cycle_alignment",
                "control_logic/wrong_branch_condition",
            ],
            "Coroutines resume on the intended trigger and sample or drive signals in the required order.",
            ["async", "await", "Trigger", "Timer", "RisingEdge", "ReadOnly"],
            ["HDL simulation", "cycle-by-cycle trace"],
        ),
        _debug_preset(
            "signal_value_conversion",
            [
                "type_representation/wrong_conversion",
                "data_computation/wrong_bit_slice",
            ],
            "Values crossing the Python/HDL boundary preserve width, bit order, and four-state interpretation.",
            ["value", "integer", "binary", "signal", "bits", "signed"],
            ["signal read/write assertion", "boundary simulation"],
        ),
        _debug_preset(
            "test_observation",
            [
                "interface_connectivity/wrong_result_mapping",
                "expectation_diagnostic/wrong_expected_value",
            ],
            "The test observes the intended DUT signal and reports the actual pass/fail condition.",
            ["dut", "assert", "expect", "result", "error", "log"],
            ["targeted cocotb test", "signal assertion"],
        ),
    ),
    "numeric": (
        _debug_preset(
            "equation_and_units",
            [
                "data_computation/wrong_operator",
                "type_representation/wrong_precision_or_unit",
            ],
            "Equations preserve source-defined signs, units, parameters, and numerical relationships.",
            ["current", "voltage", "conductance", "model", "temperature", "unit"],
            ["small circuit/model", "golden numeric values"],
        ),
        _debug_preset(
            "simulation_state_and_step",
            [
                "state_lifecycle/stale_state",
                "temporal_ordering/wrong_cycle_alignment",
                "control_logic/wrong_boundary_condition",
            ],
            "The simulator initializes and advances numerical state according to analysis mode and step boundaries.",
            ["timestep", "iteration", "state", "transient", "converge", "initial"],
            ["transient/DC/AC comparison", "convergence boundary"],
        ),
        _debug_preset(
            "netlist_result_mapping",
            [
                "interface_connectivity/wrong_result_mapping",
                "data_computation/wrong_index",
            ],
            "Nodes, terminals, and reported results remain associated with intended elements.",
            ["node", "branch", "terminal", "netlist", "output", "index"],
            ["node query", "result vector assertion"],
        ),
    ),
    "model_language": (
        _debug_preset(
            "model_parser_boundary",
            [
                "control_logic/wrong_boundary_condition",
                "interface_connectivity/wrong_result_mapping",
            ],
            "Model syntax and AST nodes preserve token boundaries and source constructs.",
            ["lexer", "parser", "AST", "token", "expression", "statement"],
            ["parser regression", "AST comparison"],
        ),
        _debug_preset(
            "equation_mapping",
            [
                "data_computation/wrong_operator",
                "interface_connectivity/wrong_result_mapping",
            ],
            "Equations and derivatives map each variable and contribution to the intended representation.",
            ["equation", "derivative", "contribution", "variable", "model", "codegen"],
            ["model evaluation", "generated code comparison"],
        ),
        _debug_preset(
            "physical_type_conversion",
            [
                "type_representation/wrong_conversion",
                "type_representation/wrong_precision_or_unit",
            ],
            "Physical quantities preserve units, scale, and precision across analysis and code generation.",
            ["unit", "scale", "dimension", "real", "precision", "convert"],
            ["dimensional check", "numeric regression"],
        ),
    ),
    "schematic": (
        _debug_preset(
            "symbol_and_net_connectivity",
            [
                "interface_connectivity/wrong_result_mapping",
                "interface_connectivity/wrong_argument_binding",
            ],
            "Symbol pins, wires, nets, and generated connections remain attached to intended terminals.",
            ["symbol", "pin", "wire", "net", "connect", "terminal"],
            ["netlist comparison", "connectivity query"],
        ),
        _debug_preset(
            "attribute_mapping",
            [
                "data_computation/wrong_assignment_source",
                "type_representation/wrong_conversion",
            ],
            "Component attributes and parameter values preserve source meaning and output representation.",
            ["attribute", "property", "value", "parameter", "model", "convert"],
            ["golden netlist comparison", "attribute assertion"],
        ),
        _debug_preset(
            "hierarchy_export",
            [
                "state_lifecycle/stale_state",
                "control_logic/wrong_branch_condition",
                "interface_connectivity/wrong_result_mapping",
            ],
            "Hierarchical traversal and export preserve intended parent-child relationships.",
            ["hierarchy", "cell", "instance", "export", "traverse", "parent"],
            ["small schematic export", "hierarchy assertion"],
        ),
    ),
    "formatting": (
        _debug_preset(
            "token_and_rule_boundary",
            ["control_logic/wrong_boundary_condition", "data_computation/wrong_index"],
            "Token selection and syntax-rule traversal cover exactly the constructs intended by the rule.",
            ["token", "syntax", "tree", "node", "rule", "match"],
            ["lint regression", "source span assertion"],
        ),
        _debug_preset(
            "formatting_transformation",
            [
                "data_computation/wrong_assignment_source",
                "interface_connectivity/wrong_result_mapping",
            ],
            "Formatting preserves token order, text meaning, and input/output range association.",
            ["format", "rewrite", "text", "token", "range", "transform"],
            ["golden text comparison", "formatter regression"],
        ),
        _debug_preset(
            "diagnostic_option_binding",
            [
                "interface_connectivity/wrong_argument_binding",
                "control_logic/wrong_branch_condition",
            ],
            "A rule and its options apply to intended syntax nodes and diagnostic outcome.",
            ["config", "option", "diagnostic", "severity", "filter", "rule"],
            ["lint output comparison", "option matrix"],
        ),
    ),
}


SOFTWARE_DEBUG_PRESETS = {
    "circt": DEBUG_PRESET_GROUPS["compiler_ir"],
    "cva6": DEBUG_PRESET_GROUPS["rtl"],
    "librelane": DEBUG_PRESET_GROUPS["flow"],
    "openroad": DEBUG_PRESET_GROUPS["physical_database"],
    "opensta": DEBUG_PRESET_GROUPS["timing"],
    "opentitan": DEBUG_PRESET_GROUPS["rtl"],
    "siliconcompiler": DEBUG_PRESET_GROUPS["flow"],
    "surelog_uhdm": DEBUG_PRESET_GROUPS["compiler_frontend"],
    "symbiyosys": DEBUG_PRESET_GROUPS["formal"],
    "cocotb": DEBUG_PRESET_GROUPS["cocotb"],
    "ibex": DEBUG_PRESET_GROUPS["rtl"],
    "icarus": DEBUG_PRESET_GROUPS["hdl_frontend"],
    "ihp": DEBUG_PRESET_GROUPS["physical_database"],
    "klayout": DEBUG_PRESET_GROUPS["geometry"],
    "ngspice": DEBUG_PRESET_GROUPS["numeric"],
    "open_pdks": DEBUG_PRESET_GROUPS["flow"],
    "openvaf": DEBUG_PRESET_GROUPS["model_language"],
    "slang": DEBUG_PRESET_GROUPS["compiler_frontend"],
    "verible": DEBUG_PRESET_GROUPS["formatting"],
    "verilator": DEBUG_PRESET_GROUPS["hdl_frontend"],
    "xschem": DEBUG_PRESET_GROUPS["schematic"],
    "yosys": (
        _debug_preset(
            "rtlil_connectivity_and_mapping",
            [
                "interface_connectivity/wrong_result_mapping",
                "interface_connectivity/wrong_argument_binding",
                "data_computation/wrong_index",
            ],
            "RTLIL wires, cells, ports, and signals remain connected to intended design objects through a pass.",
            ["RTLIL", "wire", "cell", "port", "signal", "connect"],
            ["RTLIL dump comparison", "netlist connectivity assertion"],
        ),
        _debug_preset(
            "width_and_signedness_preservation",
            [
                "type_representation/wrong_width",
                "type_representation/wrong_signedness",
                "data_computation/wrong_bit_slice",
            ],
            "A synthesis pass preserves specified bit width, signedness, and slice semantics.",
            ["width", "signed", "unsigned", "bit", "slice", "extend", "truncate"],
            ["RTLIL/Verilog comparison", "width-focused synthesis test"],
        ),
        _debug_preset(
            "pass_transformation_invariant",
            [
                "control_logic/wrong_branch_condition",
                "data_computation/wrong_operator",
                "state_lifecycle/missing_state_update",
            ],
            "A pass changes only the intended representation while preserving functional behavior.",
            ["pass", "opt", "rewrite", "map", "const", "process"],
            ["before/after synthesis", "simulation or equivalence"],
        ),
    ),
}


CONTEXT_RULES = """软件背景只用于理解真实源码和应用语义，不是要生成软件使用问答或知识题。
数据集所属软件、当前来源仓库、seed 实现语言、直接依赖和验收工具是不同概念，不得混为一谈。
任务行为、接口、版本和 ground truth 以源码及明确提供的项目证据为准；不得根据背景猜测不可见实现、API 或测试入口。
应保留与目标代码有关的应用背景，但通用辅助代码不必强行调用该软件 API，也不必在每道题的标题中出现软件名。
软件背景不能弥补缺失的类型、依赖或调用契约；上下文不足时遵循对应题型的不适用规则。
不得把软件背景当作已安装的运行或验收环境；题型约束、公开题面与私有答案隔离规则仍须遵守。"""


def normalize_software(name: str) -> str:
    return name.strip().casefold().replace("-", "_")


def resolve_software_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Resolve external domain context outside the workflow orchestration layer."""
    result = dict(profile)
    result['name'] = normalize_software(result['name'])
    register_software_profile(result)
    result['background'] = SOFTWARE_CONTEXTS[result['name']]
    result['debug_presets'] = SOFTWARE_DEBUG_PRESETS[result['name']]
    return result


def register_software_profile(profile: dict[str, Any]) -> None:
    """Allow an experiment profile to register new software without editing code."""
    name = normalize_software(profile['name'])
    background = profile.get('background', SOFTWARE_CONTEXTS.get(name))
    presets = profile.get('debug_presets', SOFTWARE_DEBUG_PRESETS.get(name))
    if not isinstance(background, str) or not background.strip():
        raise ValueError('Software profile requires a nonempty background')
    if not isinstance(presets, (list, tuple)) or not presets:
        raise ValueError('Software profile requires nonempty debug_presets')
    for preset in presets:
        if not isinstance(preset, dict) or not all(isinstance(preset.get(k), str) and preset[k].strip() for k in ('name', 'invariant')):
            raise ValueError('Debug presets require name and invariant')
        candidates = preset.get('candidate_types')
        if not isinstance(candidates, (list, tuple)) or not candidates or any(not isinstance(c, str) or len(c.split('/')) != 2 or not all(c.split('/')) for c in candidates):
            raise ValueError('Debug candidate_types must contain family/subtype values')
    SOFTWARE_CONTEXTS[name] = background
    SOFTWARE_DEBUG_PRESETS[name] = presets


_WORKFLOW_PROFILE = os.getenv('WORKFLOW_SOFTWARE_PROFILE_PATH')
if _WORKFLOW_PROFILE:
    register_software_profile(json.loads(Path(_WORKFLOW_PROFILE).read_text()))


def debug_software_packet(software: str) -> dict[str, Any]:
    """Return the software catalog consumed by the Debug prompt."""
    normalized = normalize_software(software)
    if normalized not in SOFTWARE_DEBUG_PRESETS:
        raise ValueError(f"unknown software {normalized!r}")
    return {
        "software": normalized,
        "debug_presets": [
            {
                "name": preset["name"],
                "candidate_types": list(preset["candidate_types"]),
                "invariant": preset["invariant"],
            }
            for preset in SOFTWARE_DEBUG_PRESETS[normalized]
        ],
    }


def resolve_software(software: str | None, source_root: Path) -> str | None:
    parts = source_root.absolute().parts
    inferred = None
    for index, part in enumerate(parts):
        if part == "github_repo" and parts[index + 2 : index + 4] == (
            "high_quality",
            "code_selected_clean",
        ):
            inferred = normalize_software(parts[index + 1])
            break
    selected = normalize_software(software) if software is not None else inferred
    if selected is not None and selected not in SOFTWARE_CONTEXTS:
        raise ValueError(
            f"unknown software {selected!r}; add it to SOFTWARE_CONTEXTS first"
        )
    if inferred is not None and selected != inferred:
        raise ValueError(
            f"--software {selected!r} conflicts with source-root software {inferred!r}"
        )
    return selected


def software_preamble(software: str | None) -> str:
    if software is None:
        return ""
    return f"SOFTWARE_CONTEXT ({software}):\n{SOFTWARE_CONTEXTS[software]}\n\n{CONTEXT_RULES}"
