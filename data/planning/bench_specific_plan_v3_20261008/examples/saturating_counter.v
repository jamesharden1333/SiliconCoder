module SaturatingCounter (
    input wire clk,
    input wire reset,
    input wire enable,
    output reg [7:0] count
);
    always @(posedge clk) begin
        if (reset) begin
            count <= 8'd0;
        end else if (enable) begin
            if (count != 8'hff) begin
                count <= count + 8'd1;
            end
        end
    end
endmodule
