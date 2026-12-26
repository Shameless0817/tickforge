# Vivado 2022.2 non-project mode. Run once per frequency, from a build dir.
if {$argc != 1 || [lindex $argv 0] ni {322.265625 156.25}} {
    error "expected -tclargs 322.265625 or -tclargs 156.25"
}
set mhz [lindex $argv 0]
set net [file dirname [file normalize [info script]]]
set hw [file dirname $net]
set reports [file join [pwd] reports_${mhz}]
file mkdir $reports
set_param general.maxThreads 2
read_verilog -sv [file join $hw frozen tickforge_wire_pkg.sv]
read_verilog -sv [file join $hw frozen hard_risk_guard.sv]
read_verilog -sv [file join $hw strategies autopilot_crypto_v3 rtl strategy_core.sv]
read_verilog -sv [file join $hw frozen t2t_shell_wrap.sv]
foreach rtl {net_pkg mold_rx line_merge itch_book order_queue order_tx tickforge_net_top} {
    read_verilog -sv [file join $net ${rtl}.sv]
}
read_xdc [file join $net u50_${mhz}.xdc]
synth_design -top tickforge_net_top -part xcu50-fsvh2104-2-e -mode out_of_context
opt_design
place_design
phys_opt_design
route_design
report_route_status -file [file join $reports route_status.rpt]
report_timing_summary -delay_type min_max -max_paths 5 -report_unconstrained \
    -file [file join $reports timing_summary.rpt]
report_utilization -file [file join $reports utilization.rpt]
report_power -file [file join $reports power.rpt]
write_checkpoint -force [file join $reports routed.dcp]
exit
