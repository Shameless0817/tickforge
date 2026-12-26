create_clock -name ap_clk -period 6.400 [get_ports ap_clk]
set_input_delay -clock ap_clk 0.500 [get_ports -filter {DIRECTION == IN && NAME != ap_clk} *]
set_output_delay -clock ap_clk 0.500 [all_outputs]
