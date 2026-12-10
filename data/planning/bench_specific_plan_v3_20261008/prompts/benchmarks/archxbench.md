# BENCH-CODING-PLAN v3 / BENCHMARK archxbench

固定benchmark.id=archxbench。目标是从简单RTL到复杂层次、数值与专用加速器的完整设计；本次依据v1.5 commit 0db0d0de25aad5238393d51bd97ce952e579fa1a。REQUEST.subtask指定level-0/1a/1b/1c/2/3/4/5/6；不把版本修正前后的题面/测试混合。

## 能力筛选表

- A1 primitive_control：L0组合原语、寄存器/计数/基础控制。
- A2 hierarchical_integer：L1基础/参数化/层次/复杂整数算术，进位结构、树乘法、除法。
- A3 pipeline_numeric：L2流水算术及L4流水浮点中的延迟、吞吐与数值语义。
- A4 iterative_numeric：L3浮点运算、Newton-Raphson、Gauss-Seidel、梯度下降等可见算法。
- A5 dsp_transform_filter：L4–6 FFT/IFFT、FIR、DCT/IDCT等，蝶形/顺序/系数/缩放。
- A6 image_convolution：L5–6卷积、窗口/边界、图像处理、多通道与3D数据组织。
- A7 gemm_quantization：L5阵列GEMM、L6量化/zero-point/累加/反量化。
- A8 aes_round_schedule：单轮和完整AES，加解密状态、字节序、轮次/密钥扩展。

选择时写出源码实际算法步骤和支撑行，不因名叫FFT/AES就判覆盖。不能用普通加法器占A5/A8配额。direct目标是rtl_design，Verilog或给定harness允许的SystemVerilog。SystemC/Python模型只有transfer或验证支撑资格，不能代替目标RTL。

## 三类任务选择

- code_completion：选蝶形配对/系数访问、定点舍入、窗口推进、MAC累加提交、轮次控制等可由上下文决定的一段核心逻辑。必须能够解释对应能力，不只做通用循环补全。short_domain_unit=false。
- module_implementation：选择完整、内聚的参数化算术核、DSP子级、矩阵处理单元或加密单元。必须提供被保留子模块接口与数据常数；不能将缺失的系数库算作答题内容。standalone_domain_unit=false。
- feature_implementation：三材料按“算法核心＋数据组织/流控＋数值或结果提交”组合为一个具体加速功能。新功能限定规模和参数域，不强制三份材料都必须是同一完整算法；但核心算法不能由无关工具材料臆造。

## 必填输出契约

除RTL端口/时钟/复位/有效周期外，至少给出该能力适用的：定点Q格式或浮点子集、舍入/饱和/截断、系数/ROM内容或确定生成规则、矩阵/图像维度与展平顺序、帧边界、FFT输出排列、迭代终止、延迟/吞吐、容差定义。比特精确与容差比较不能混写；误差阈值需有源契约或新设计依据，不能临时调宽让golden通过。

AES只在材料支持时要求相应轮次/密钥扩展；量化GEMM明确输入、scale、zero-point、累加宽度及输出反量化，不简化为普通乘加后仍标完整量化能力。

## 必填验收

子单元和顶层两层验证；独立数值参考/算法oracle的定义、生成输入与比对点；至少两个合法参数/尺寸（若源支持）、帧/窗口边界、非对称输入、重复操作或连续帧。FFT用能区分位反转/自然序和缩放的输入；卷积区分padding/stride/通道次序；GEMM区分zero-point与溢出；AES区分字节序/轮次。只要求与本题能力相关场景，不把整个列表塞入每题。

指定golden文件缺失但有完整确定生成规格时标needs_setup；连数值定义都不清楚则拒绝。不能用“编译后输出非空”判正确。

format_alignment：补全context_assisted，匹配目标规格到RTL的模块/功能native_like，跨语言adapted_transfer。
