module datapath(
    input  wire [7:0] a,
    input  wire [7:0] b,
    input  wire       select_b,
    output wire [15:0] result
);
    wire [7:0] selected = select_b ? b : a;
    assign result = selected * (a + b);
endmodule

module top(
    input  wire       clk,
    input  wire       rst_n,
    input  wire       enable,
    input  wire       select_b,
    input  wire [3:0] addr,
    input  wire [7:0] a,
    input  wire [7:0] b,
    output wire [15:0] y,
    output reg  [7:0] stored
);
    reg [7:0] memory [0:15];
    wire [15:0] datapath_result;

    datapath u_datapath(
        .a(a),
        .b(b),
        .select_b(select_b),
        .result(datapath_result)
    );

    always @(posedge clk) begin
        if (!rst_n) begin
            stored <= 8'h00;
        end else if (enable) begin
            memory[addr] <= datapath_result[7:0];
            stored <= memory[addr];
        end
    end

    assign y = datapath_result;
endmodule
