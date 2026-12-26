# Source on the routed design, or call with a single routed shell DCP.
if {[file tail [info script]] eq "reports.tcl" && $argc == 1} {
    set_param general.maxThreads 4
    open_checkpoint [lindex $argv 0]
}
file mkdir signoff
report_route_status -file signoff/route.rpt
report_timing_summary -delay_type min_max -max_paths 20 -report_unconstrained \
    -check_timing_verbose -file signoff/timing.rpt
report_utilization -hierarchical -file signoff/utilization.rpt
report_power -file signoff/power.rpt

# Identify the *kernel* clock, not a fast successful shell clock.
set pins [get_pins -hierarchical -filter {REF_PIN_NAME == C && NAME =~ *tf_clock_counter_reg*}]
set clocks [get_clocks -of_objects $pins]
if {[llength $clocks] != 1} {error "ambiguous self-test clock"}
set period [get_property PERIOD $clocks]
set setup [get_property SLACK [get_timing_paths -delay_type max -max_paths 1]]
set hold [get_property SLACK [get_timing_paths -delay_type min -max_paths 1]]
foreach number [list $period $setup $hold] {
    if {![regexp {^-?[0-9]+([.][0-9]+)?$} $number]} {error "missing signoff metric: $number"}
}
set fd [open signoff/route.rpt r]
set route [read $fd]
close $fd
if {![regexp -nocase {nets with routing errors[^0-9\r\n]*([0-9,]+)} $route ignored errors] || $errors ne "0"} {
    error "routing errors or unrecognized route report"
}
if {abs($period-6.4) > 0.0001 || $setup < 0 || $hold < 0} {
    error "clock/timing failed: period $period WNS $setup WHS $hold"
}
# In the shell v++ derives this clock from another one. Record the kernel's own slack
# and what drives its clock generator: a programmable clock would void the period.
set linked ""
if {[get_property IS_GENERATED $clocks]} {
    set master [get_clocks [get_property MASTER_CLOCK $clocks]]
    set input [get_pins [get_property SOURCE $clocks]]
    set driver [get_pins -leaf -of_objects [get_nets -segments -of_objects $input] -filter {DIRECTION == OUT}]
    if {[llength $master] != 1 || [llength $driver] != 1} {error "ambiguous reference of the self-test clock"}
    set linked [format {,"kernel_wns_ns":%s,"kernel_whs_ns":%s,"reference_period_ns":%s,"reference_driver":"%s"} \
        [get_property SLACK [get_timing_paths -group $clocks -delay_type max -max_paths 1]] \
        [get_property SLACK [get_timing_paths -group $clocks -delay_type min -max_paths 1]] \
        [get_property PERIOD $master] $driver]
}
set fd [open signoff/timing.json w]
puts $fd [format {{"period_ns":%s,"wns_ns":%s,"whs_ns":%s%s}} $period $setup $hold $linked]
close $fd
if {$argc == 1} {exit}
