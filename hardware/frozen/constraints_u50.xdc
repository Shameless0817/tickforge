# TickForge Frozen OOC Timing Constraints for AMD Alveo U50 (250 MHz target = 4.000 ns)
# SHA-256 locked: agents cannot relax clock period or inject false paths.
create_clock -name ap_clk -period 4.000 [get_ports clk]
set_input_delay -clock ap_clk 0.500 [all_inputs]
set_output_delay -clock ap_clk 0.500 [all_outputs]
