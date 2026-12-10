module increment (
    input  wire [3:0] value,
    output wire [3:0] result
);
    assign result = value + 1'b1;
endmodule

module invert (
    input  wire value,
    output wire result
);
    assign result = ~value;
endmodule
