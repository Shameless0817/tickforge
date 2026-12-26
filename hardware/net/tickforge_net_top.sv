// Single-clock dual-line market data -> frozen strategy/risk shell -> MAC TX.
// RX has deliberately NO tready. Configuration is static for a whole session.
module tickforge_net_top
    import net_pkg::*;
#(
    parameter logic [47:0] RX_A_MAC  = 48'h01005e010203,
    parameter logic [47:0] RX_B_MAC  = 48'h01005e010204,
    parameter logic [31:0] RX_A_IP   = 32'hef010203,
    parameter logic [31:0] RX_B_IP   = 32'hef010204,
    parameter logic [15:0] RX_A_PORT = 16'd18000,
    parameter logic [15:0] RX_B_PORT = 16'd18001,
    parameter logic [79:0] SESSION   = "TICKFORGE ",
    parameter logic [63:0] FIRST_SEQ = 64'd1,
    parameter int unsigned GAP_WAIT_CYCLES = 512,
    parameter int unsigned RX_ADDR_BITS = 8,
    parameter int unsigned TX_ADDR_BITS = 6,
    parameter logic [15:0] LOCATE_0 = 16'd11,
    parameter logic [15:0] LOCATE_1 = 16'd42,
    parameter int unsigned ORDER_BITS = 4,
    parameter logic [47:0] TX_SRC_MAC  = 48'h020000000001,
    parameter logic [47:0] TX_DST_MAC  = 48'h020000000002,
    parameter logic [31:0] TX_SRC_IP   = 32'hc0000201,
    parameter logic [31:0] TX_DST_IP   = 32'hc0000202,
    parameter logic [15:0] TX_SRC_PORT = 16'd19000,
    parameter logic [15:0] TX_DST_PORT = 16'd19001
) (
    input  logic         clk, rst_n, kill_switch_i, itch_i,
    input  logic [63:0]  s_axis_a_tdata, s_axis_b_tdata,
    input  logic [7:0]   s_axis_a_tkeep, s_axis_b_tkeep,
    input  logic         s_axis_a_tlast, s_axis_a_tuser, s_axis_a_tvalid,
    input  logic         s_axis_b_tlast, s_axis_b_tuser, s_axis_b_tvalid,
    output logic [63:0]  m_axis_tx_tdata,
    output logic [7:0]   m_axis_tx_tkeep,
    output logic         m_axis_tx_tlast, m_axis_tx_tuser, m_axis_tx_tvalid,
    input  logic         m_axis_tx_tready,

    // Passive observation point, including the second ITCH symbol.
    output logic [255:0] tick_data_o,
    output logic         tick_fire_o,
    output rx_stats_t    rx_a_o, rx_b_o,
    output logic [63:0]  expected_o, missing_o,
    output logic [31:0]  accepted_o, duplicates_o, gaps_o, heartbeats_o, ends_o, after_end_o,
    output logic [31:0]  ignored_o, skipped_o, ticks_o, tx_frames_o,
    output logic [31:0]  order_high_water_o, no_action_o, throttled_o, voided_o,
    output logic         line_a_warning_o, line_b_warning_o,
    output logic         gap_o, ended_o, feed_fault_o,
    output logic [1:0]   trading_halted_o,
    output logic [4:0]   book_errors_o,
    output logic signed [31:0] hw_net_pos_o,
    output logic [31:0]  hw_ref_mid_o, risk_reject_cnt_o
);
    logic [63:0] cycle_q;
    logic itch_q;
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            cycle_q <= 0;
            itch_q <= itch_i;
            ticks_o <= 0;
        end else begin
            cycle_q <= cycle_q + 1'b1;
            if (tick_fire_o) ticks_o <= ticks_o + 1'b1;
        end
    end

    line_item_t a, b;
    logic a_valid, b_valid, a_ready, b_ready, a_warning, b_warning;
    assign line_a_warning_o = a_warning;
    assign line_b_warning_o = b_warning;
    mold_rx #(
        .DST_MAC(RX_A_MAC), .DST_IP(RX_A_IP), .DST_PORT(RX_A_PORT),
        .SESSION(SESSION), .ADDR_BITS(RX_ADDR_BITS)
    ) rx_a (
        .clk, .rst_n, .itch_i(itch_q), .cycle_i(cycle_q),
        .s_axis_tdata(s_axis_a_tdata), .s_axis_tkeep(s_axis_a_tkeep),
        .s_axis_tlast(s_axis_a_tlast), .s_axis_tuser(s_axis_a_tuser), .s_axis_tvalid(s_axis_a_tvalid),
        .item_o(a), .valid_o(a_valid), .ready_i(a_ready), .stats_o(rx_a_o), .warning_o(a_warning)
    );
    mold_rx #(
        .DST_MAC(RX_B_MAC), .DST_IP(RX_B_IP), .DST_PORT(RX_B_PORT),
        .SESSION(SESSION), .ADDR_BITS(RX_ADDR_BITS)
    ) rx_b (
        .clk, .rst_n, .itch_i(itch_q), .cycle_i(cycle_q),
        .s_axis_tdata(s_axis_b_tdata), .s_axis_tkeep(s_axis_b_tkeep),
        .s_axis_tlast(s_axis_b_tlast), .s_axis_tuser(s_axis_b_tuser), .s_axis_tvalid(s_axis_b_tvalid),
        .item_o(b), .valid_o(b_valid), .ready_i(b_ready), .stats_o(rx_b_o), .warning_o(b_warning)
    );

    body_t body;
    logic [31:0] seqno;
    logic tainted, msg_valid, msg_ready, merge_fault;
    logic unused_new_gap; // used by the v2 arbiter only
    line_merge #(.FIRST_SEQ(FIRST_SEQ), .GAP_WAIT_CYCLES(GAP_WAIT_CYCLES)) merge_ab (
        .clk, .rst_n, .a_i(a), .b_i(b), .a_valid_i(a_valid), .b_valid_i(b_valid),
        .a_ready_o(a_ready), .b_ready_o(b_ready),
        .body_o(body), .seq_o(seqno), .tainted_o(tainted), .valid_o(msg_valid), .ready_i(msg_ready),
        .expected_o, .missing_o, .accepted_o, .duplicates_o, .gaps_o, .heartbeats_o,
        .ends_o, .after_end_o, .gap_o, .ended_o, .fault_o(merge_fault), .new_gap_o(unused_new_gap)
    );

    logic [255:0] book_tick;
    logic [1:0] book_halted;
    logic book_ready, book_valid, tick_valid, tick_ready;
    logic unused_partial; // used by the v2 arbiter only
    itch_book #(.LOCATE_0(LOCATE_0), .LOCATE_1(LOCATE_1), .ORDER_BITS(ORDER_BITS)) book (
        .clk, .rst_n, .body_i(body), .seq_i(seqno), .tainted_i(tainted),
        .valid_i(msg_valid && itch_q), .ready_o(book_ready),
        .tick_o(book_tick), .partial_o(unused_partial), .valid_o(book_valid), .ready_i(tick_ready),
        .errors_o(book_errors_o), .halted_o(book_halted), .ignored_o, .skipped_o
    );
    assign msg_ready = itch_q ? book_ready : tick_ready;
    assign tick_data_o = itch_q ? book_tick : body[255:0];
    assign tick_valid = itch_q ? book_valid : msg_valid;
    assign tick_fire_o = tick_valid && tick_ready;
    assign feed_fault_o = merge_fault || |book_errors_o;
    assign trading_halted_o = itch_q ? book_halted : 2'b00;

    // The frozen strategy and risk state are single-instrument. Keep other
    // ITCH books observable but never mix their quotes into the trading book.
    logic selected, shell_ready, order_valid, order_ready;
    logic [255:0] order_data;
    logic stop_active, pressure;
    assign stop_active = kill_switch_i || feed_fault_o || ended_o || trading_halted_o[0];
    assign selected = !itch_q || tickforge_wire_pkg::tick_symbol(tick_data_o) == LOCATE_0;
    assign tick_ready = !selected || shell_ready;
    t2t_shell_wrap shell (
        .clk, .rst_n, .kill_switch_i(stop_active || pressure),
        .s_axis_tick_tdata(tick_data_o), .s_axis_tick_tvalid(tick_valid && selected),
        .s_axis_tick_tready(shell_ready),
        .m_axis_order_tdata(order_data), .m_axis_order_tvalid(order_valid), .m_axis_order_tready(order_ready),
        .hw_net_pos_o, .hw_ref_mid_o, .risk_reject_cnt_o
    );

    logic [255:0] launch_data;
    logic launch, launch_ready;
    logic unused_retire_valid;
    order_queue #(.ADDR_BITS(TX_ADDR_BITS)) orders (
        .clk, .rst_n, .stop_i(stop_active), .pressure_o(pressure),
        .lane_stop_i('0), .retire_valid_o(unused_retire_valid), .retire_ready_i(1'b1),
        .order_i(order_data), .valid_i(order_valid), .ready_o(order_ready),
        .launch_data_o(launch_data), .launch_o(launch), .launch_ready_i(launch_ready),
        .high_water_o(order_high_water_o), .no_action_o, .throttled_o, .voided_o
    );
    order_tx #(
        .SRC_MAC(TX_SRC_MAC), .DST_MAC(TX_DST_MAC), .SRC_IP(TX_SRC_IP), .DST_IP(TX_DST_IP),
        .SRC_PORT(TX_SRC_PORT), .DST_PORT(TX_DST_PORT)
    ) tx (
        .clk, .rst_n,
        .s_axis_order_tdata(launch_data), .s_axis_order_tvalid(launch), .s_axis_order_tready(launch_ready),
        .m_axis_tdata(m_axis_tx_tdata), .m_axis_tkeep(m_axis_tx_tkeep),
        .m_axis_tlast(m_axis_tx_tlast), .m_axis_tuser(m_axis_tx_tuser),
        .m_axis_tvalid(m_axis_tx_tvalid), .m_axis_tready(m_axis_tx_tready), .frames_o(tx_frames_o)
    );
endmodule
