// 已知无效设计（lint 应失败）：悬空信号
module invalid (
    input  wire clk,
    output wire [3:0] oops
);
    assign oops = undefined_signal_xyz;
endmodule
