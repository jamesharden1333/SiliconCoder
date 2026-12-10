set platform /OpenROAD-flow-scripts/flow/platforms/nangate45
read_lef $platform/lef/NangateOpenCellLibrary.tech.lef
read_lef $platform/lef/NangateOpenCellLibrary.macro.mod.lef
read_liberty $platform/lib/NangateOpenCellLibrary_typical.lib
read_verilog top.v
link_design top
read_sdc top.sdc
initialize_floorplan -die_area {0 0 40 40} -core_area {5 5 35 35} -site FreePDK45_38x28_10R_NP_162NW_34O
write_db top.odb
