# Vivado 2022.2, non-project OOC. Invoke from a build directory.
if {$argc != 1 || [lindex $argv 0] ni {322.265625 156.25}} {
    error "expected -tclargs 322.265625 or -tclargs 156.25"
}
set mhz [lindex $argv 0]
set net [file dirname [file normalize [info script]]]
set hw [file dirname $net]
set reports [file join [pwd] reports_v2_${mhz}]
file mkdir $reports

# Use the same checked manifest and packed, least-significant-lane-first
# generics as the Python oracle and Verilator. Abort on any config failure.
set python python3
if {[info exists ::env(TICKFORGE_PYTHON)]} { set python $::env(TICKFORGE_PYTHON) }
# Vivado exports PYTHONHOME and PYTHONPATH for its own Python 3.8; another version cannot start with them.
set params [exec env -u PYTHONHOME -u PYTHONPATH $python -B -c {
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from tickforge.risk.guard_v2 import RiskLimitsV2, verify_frozen_contract_v2
verify_frozen_contract_v2(root / "hardware/frozen_v2")
limits = RiskLimitsV2.from_yaml(root / "configs/risk_limits_v2.yaml")
for key, value in limits.rtl_parameters().items():
    print(f"{key}={value}")
} [file dirname $hw]]
set fd [open [file join $reports risk_parameters.txt] w]
puts $fd $params
close $fd
set options {}
foreach setting [split $params "\n"] { lappend options -generic $setting }

set_param general.maxThreads 2
read_verilog -sv [file join $hw frozen_v2 tickforge_wire_pkg.sv]
read_verilog -sv [file join $hw frozen_v2 hard_risk_guard_v2.sv]
read_verilog -sv [file join $hw strategies autopilot_crypto_v3 rtl strategy_core.sv]
foreach rtl {net_pkg mold_rx line_merge itch_book net_snoop_v2 net_strategy_v2 order_queue order_tx tickforge_net_top_v2} {
    read_verilog -sv [file join $net ${rtl}.sv]
}
read_xdc [file join $net u50_${mhz}.xdc]
synth_design -top tickforge_net_top_v2 -part xcu50-fsvh2104-2-e -mode out_of_context {*}$options
opt_design
place_design
phys_opt_design
route_design
report_route_status -file [file join $reports route_status.rpt]
report_timing_summary -delay_type min_max -max_paths 10 -report_unconstrained \
    -file [file join $reports timing_summary.rpt]
report_utilization -hierarchical -file [file join $reports utilization.rpt]
report_power -file [file join $reports power.rpt]
write_checkpoint -force [file join $reports routed.dcp]
exit
