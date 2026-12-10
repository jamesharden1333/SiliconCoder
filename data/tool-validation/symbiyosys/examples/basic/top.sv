module top(input logic clk, input logic reset, output logic [1:0] count);
  always_ff @(posedge clk) begin
    if (reset) count <= 0;
    else count <= count + 1'b1;
  end
  always_comb assert(count < 4);
endmodule
