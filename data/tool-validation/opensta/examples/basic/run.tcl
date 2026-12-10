set platform /OpenROAD-flow-scripts/flow/platforms/nangate45
read_liberty $platform/lib/NangateOpenCellLibrary_typical.lib
read_verilog top.v
link_design top
read_sdc top.sdc
report_checks -path_delay max -digits 3
report_wns
report_tns
