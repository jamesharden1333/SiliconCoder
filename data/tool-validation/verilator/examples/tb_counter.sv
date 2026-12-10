// 冒烟测试 testbench：跑 10 个周期，验证计数序列后 PASS
module tb_counter;
    reg        clk = 0;
    reg        rst_n = 0;
    wire [3:0] count;

    counter dut (.clk(clk), .rst_n(rst_n), .count(count));

    always #5 clk = ~clk;  // 10ns 周期（--timing 支持 #delay）

    initial begin
        repeat (3) @(posedge clk);   // 复位释放
        rst_n = 1;
        repeat (10) @(posedge clk);
        if (count == 4'd10) begin
            $display("TEST PASSED: count=%0d", count);
            $finish;                 // 正常结束 -> 仿真退出码 0
        end else begin
            $display("TEST FAILED: count=%0d, expected 10", count);
            $fatal(1, "count mismatch");
        end
    end
endmodule
