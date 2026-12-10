module top (clk, a, y);
  input clk;
  input a;
  output y;
  DFF_X1 u_ff (.D(a), .CK(clk), .Q(y));
endmodule
