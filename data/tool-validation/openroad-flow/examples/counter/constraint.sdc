current_design counter
create_clock -name core_clock -period 10.0 [get_ports clk]
set_input_delay 2.0 -clock core_clock [get_ports reset]
set_output_delay 2.0 -clock core_clock [get_ports count*]
