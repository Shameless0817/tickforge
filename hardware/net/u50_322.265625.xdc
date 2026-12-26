# U50 net top: 1000 / 322.265625 MHz
create_clock -name ap_clk -period 3.103030303 [get_ports clk]
set_input_delay -clock ap_clk 0.500 [get_ports -filter {DIRECTION == IN && NAME != clk} *]
set_output_delay -clock ap_clk 0.500 [all_outputs]
