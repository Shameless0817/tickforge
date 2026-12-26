// Simulation only. Observe the actual protected instance ports, with no
// reference to replay phase, wrapper counters or memory addresses.
module board_port_probe (
    input logic clk, rst_n, itch_i, kill_switch_i, time_synced_i,
    input logic [63:0] now_ns_i,
    input logic [3:0] clear_loss_i,
    input logic [63:0] s_axis_a_tdata, s_axis_b_tdata, m_axis_tx_tdata,
    input logic [7:0] s_axis_a_tkeep, s_axis_b_tkeep, m_axis_tx_tkeep,
    input logic s_axis_a_tvalid, s_axis_a_tlast, s_axis_a_tuser,
    input logic s_axis_b_tvalid, s_axis_b_tlast, s_axis_b_tuser,
    input logic m_axis_tx_tvalid, m_axis_tx_tlast, m_axis_tx_tuser, m_axis_tx_tready,
    input logic [255:0] s_axis_exec_tdata,
    input logic s_axis_exec_tvalid, s_axis_exec_tready
);
    import "DPI-C" function void sample_ports(input bit [511:0] pins, input bit [79:0] tx);
    always @(posedge clk) begin
        if (rst_n)
            sample_ports({
                s_axis_exec_tvalid ? s_axis_exec_tdata : 256'd0, now_ns_i,
                12'd0, clear_loss_i, 5'd0, s_axis_exec_tready, s_axis_exec_tvalid, time_synced_i,
                4'd0, itch_i, kill_switch_i, m_axis_tx_tready, rst_n,
                5'd0, s_axis_b_tuser, s_axis_b_tlast, s_axis_b_tvalid, s_axis_b_tkeep, s_axis_b_tdata,
                5'd0, s_axis_a_tuser, s_axis_a_tlast, s_axis_a_tvalid, s_axis_a_tkeep, s_axis_a_tdata
            }, {5'd0, m_axis_tx_tuser, m_axis_tx_tlast, m_axis_tx_tvalid, m_axis_tx_tkeep, m_axis_tx_tdata});
    end
endmodule
bind tickforge_net_top_v2 board_port_probe port_observer (.*);
