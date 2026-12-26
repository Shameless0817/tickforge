source [file join [file dirname [info script]] common.tcl]
foreach file $board_sources {read_verilog -sv $file}
read_xdc [file join $here board.xdc]
synth_design -top $kernel -part $part -mode out_of_context
opt_design
place_design
phys_opt_design
route_design
write_checkpoint [file join [pwd] board_routed.dcp]
source [file join $here reports.tcl]
exit
