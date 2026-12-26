# Vitis 2022.2 user-managed RTL kernel: no interrupt, master or streaming port.
source [file join [file dirname [info script]] common.tcl]
create_project package [file join [pwd] package] -part $part
add_files -norecurse $board_sources
set_property top $kernel [current_fileset]
update_compile_order -fileset sources_1
set ipdir [file join [pwd] ip]
ipx::package_project -root_dir $ipdir -vendor tickforge.org -library rtl \
    -taxonomy /KernelIP -import_files -set_current true
set core [ipx::current_core]
set_property name $kernel $core
set_property version 1.0 $core
set_property sdx_kernel true $core
set_property sdx_kernel_type rtl $core
set_property supported_families [list [get_property FAMILY [get_parts $part]] Production] $core
ipx::associate_bus_interfaces -busif s_axi_control -clock ap_clk $core
set slave [ipx::get_bus_interfaces s_axi_control -of_objects $core]
if {[llength $slave] != 1 || [get_property interface_mode $slave] ne "slave"} {
    error "expected a single AXI4-Lite control slave"
}
foreach port [ipx::get_ports -of_objects $core] {
    set name [get_property name $port]
    if {$name ni {ap_clk ap_rst_n} && ![string match s_axi_control_* $name]} {
        error "unexpected CU port: $name"
    }
}
set map [ipx::get_memory_maps s_axi_control -of_objects $core]
if {![llength $map]} {set map [ipx::add_memory_map s_axi_control $core]}
set_property slave_memory_map_ref s_axi_control $slave
set block [ipx::get_address_blocks -of_objects $map]
if {![llength $block]} {set block [ipx::add_address_block registers $map]}
set_property range 65536 $block
set_property width 32 $block
set_property base_address 0 $block
set_property usage register $block
# package_xo refuses a kernel without a described register, even a user-managed one.
# The full map is in docs/BOARD_TEST.md; XRT does not use this entry.
set reg [ipx::add_register command $block]
set_property address_offset 0x010 $reg
set_property size 32 $reg
ipx::create_xgui_files $core
ipx::update_checksums $core
ipx::check_integrity -kernel $core
ipx::save_core $core
package_xo -xo_path [file join [pwd] ${kernel}.xo] -kernel_name $kernel \
    -ip_directory $ipdir -ctrl_protocol user_managed
close_project
exit
