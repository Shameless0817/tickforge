// Single-clock v2 integration. Instantiate the locked guard itself: its
// snoop is independent of the order port. The frozen convenience wrapper
// couples snoop to one strategy's ready and cannot provide that isolation.
module tickforge_net_top_v2
    import net_pkg::*;
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned NUM_INSTRUMENTS = 4,
    parameter logic [NUM_INSTRUMENTS-1:0][31:0] MAX_ORDER_QTY = {NUM_INSTRUMENTS{32'd20}},
    parameter logic [NUM_INSTRUMENTS-1:0][31:0] MAX_NET_POS = {NUM_INSTRUMENTS{32'd100}},
    parameter logic [NUM_INSTRUMENTS-1:0][31:0] PRICE_COLLAR_TICKS = {NUM_INSTRUMENTS{32'd50}},
    parameter logic [NUM_INSTRUMENTS-1:0][31:0] MAX_ORDERS_PER_WINDOW = {NUM_INSTRUMENTS{32'd64}},
    parameter logic [NUM_INSTRUMENTS-1:0][63:0] RATE_WINDOW_NS = {NUM_INSTRUMENTS{64'd1000}},
    parameter logic [NUM_INSTRUMENTS-1:0][63:0] LOSS_LIMIT_TICKS = {NUM_INSTRUMENTS{64'd1000}},
    parameter logic [NUM_INSTRUMENTS-1:0][63:0] STALE_NS = {NUM_INSTRUMENTS{64'd1000000}},
    parameter logic [NUM_INSTRUMENTS-1:0][15:0] VENUE_IDS =
        (16*NUM_INSTRUMENTS)'({16'd99,16'd77,16'd42,16'd11}),
    parameter logic [47:0] RX_A_MAC = 48'h01005e010203, RX_B_MAC = 48'h01005e010204,
    parameter logic [31:0] RX_A_IP = 32'hef010203, RX_B_IP = 32'hef010204,
    parameter logic [15:0] RX_A_PORT = 16'd18000, RX_B_PORT = 16'd18001,
    parameter logic [79:0] SESSION = "TICKFORGE ",
    parameter logic [63:0] FIRST_SEQ = 64'd1,
    parameter int unsigned GAP_WAIT_CYCLES = 512, RX_ADDR_BITS = 8, TX_ADDR_BITS = 3, ORDER_BITS = 4,
    parameter logic [47:0] TX_SRC_MAC = 48'h020000000001, TX_DST_MAC = 48'h020000000002,
    parameter logic [31:0] TX_SRC_IP = 32'hc0000201, TX_DST_IP = 32'hc0000202,
    parameter logic [15:0] TX_SRC_PORT = 16'd19000, TX_DST_PORT = 16'd19001
) (
    input  logic clk, rst_n, kill_switch_i, itch_i, time_synced_i,
    input  logic [63:0] now_ns_i,
    input  logic [NUM_INSTRUMENTS-1:0] clear_loss_i,
    input  logic [63:0] s_axis_a_tdata, s_axis_b_tdata,
    input  logic [7:0] s_axis_a_tkeep, s_axis_b_tkeep,
    input  logic s_axis_a_tlast, s_axis_a_tuser, s_axis_a_tvalid,
    input  logic s_axis_b_tlast, s_axis_b_tuser, s_axis_b_tvalid,
    input  logic [255:0] s_axis_exec_tdata,
    input  logic s_axis_exec_tvalid,
    output logic s_axis_exec_tready,
    output logic [63:0] m_axis_tx_tdata,
    output logic [7:0] m_axis_tx_tkeep,
    output logic m_axis_tx_tlast, m_axis_tx_tuser, m_axis_tx_tvalid,
    input  logic m_axis_tx_tready,

    output rx_stats_t rx_a_o, rx_b_o,
    output logic line_a_warning_o, line_b_warning_o, gap_o, ended_o,
    output logic time_fault_o, strategy_fault_o,
    output logic [63:0] expected_o, missing_o,
    output logic [31:0] accepted_o, duplicates_o, gaps_o, heartbeats_o, ends_o, after_end_o,
    output logic [31:0] ignored_o, skipped_o, md_dropped_o, exec_ignored_o,
    output logic [31:0] refused_o, pressure_refused_o, coalesced_o,
    output logic [31:0] order_high_water_o, no_action_o, voided_o, local_done_o, tx_frames_o,
    output logic [4:0] book_errors_o,
    output logic [NUM_INSTRUMENTS-1:0] trading_halted_o,
    output logic signed [31:0] hw_net_pos_o [NUM_INSTRUMENTS],
    output logic [31:0] hw_open_buy_o [NUM_INSTRUMENTS], hw_open_sell_o [NUM_INSTRUMENTS],
    output logic [31:0] hw_ref_mid_o [NUM_INSTRUMENTS], hw_last_md_seq_o [NUM_INSTRUMENTS],
    output logic signed [63:0] hw_pnl_o [NUM_INSTRUMENTS],
    output logic [63:0] hw_last_md_ns_o [NUM_INSTRUMENTS],
    output logic [31:0] hw_cancel_pending_o [NUM_INSTRUMENTS],
    output logic [NUM_INSTRUMENTS-1:0] hw_loss_latched_o, hw_gap_o, hw_stale_o, hw_feed_fault_o, hw_fatal_o,
    output logic [31:0] risk_reject_cnt_o,

    // Passive audit taps: snoop and guard use internal lane IDs; launch is
    // the irrevocable hand-off to order_tx, in the venue namespace.
    output logic [255:0] snoop_data_o, checked_data_o, launch_data_o,
    output logic [2:0] snoop_source_o,
    output logic checked_valid_o, checked_ready_o, checked_auto_o, launch_o,
    // Raw causes, not the stop expression being checked.
    output logic audit_strategy_fire_o, audit_book_fault_o,
    output logic [NUM_INSTRUMENTS-1:0] audit_invalidating_o
);
    localparam int N = NUM_INSTRUMENTS;
    typedef logic [N-1:0] lanes_t;
    initial begin
        if (TX_ADDR_BITS < 2) $fatal(1, "TX queue needs at least four slots");
        for (int i = 0; i < N; i++) begin
            if (VENUE_IDS[i] == 0) $fatal(1, "Every risk lane needs a venue ID");
            for (int j = 0; j < i; j++)
                if (VENUE_IDS[i] == VENUE_IDS[j]) $fatal(1, "Venue IDs must be unique");
        end
    end

    logic itch_q;
    logic [63:0] cycle_q, time_high_q;
    // Check the clock in the cycle it arrives and use the result in the next.
    // Unregistered, these compares sat in front of the snoop arbiter and the
    // guard and were the slowest path of the routed design.
    wire clock_valid = time_synced_i && (!itch_q || now_ns_i < 64'd86400000000000);
    wire [63:0] time_high = rst_n ? time_high_q : 64'd0;
    wire clock_bad = !clock_valid || now_ns_i < time_high;
    logic [63:0] guard_time;
    always_ff @(posedge clk) begin
        // These run through reset. The sample taken in its last cycle is the first
        // one used, so the high mark must include it, and a constant fault here
        // would cancel everything on the first cycle after reset.
        guard_time <= clock_valid ? now_ns_i : time_high;
        time_fault_o <= clock_bad;
        time_high_q <= clock_bad ? time_high : now_ns_i;
    end
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            itch_q <= itch_i;
            cycle_q <= 0;
        end else begin
            cycle_q <= cycle_q + 1'b1;
        end
    end

    line_item_t a, b;
    logic a_valid, b_valid, a_ready, b_ready;
    mold_rx #(
        .DST_MAC(RX_A_MAC), .DST_IP(RX_A_IP), .DST_PORT(RX_A_PORT),
        .SESSION(SESSION), .ADDR_BITS(RX_ADDR_BITS), .MARKET_ONLY(1)
    ) rx_a (
        .clk, .rst_n, .itch_i(itch_q), .cycle_i(cycle_q),
        .s_axis_tdata(s_axis_a_tdata), .s_axis_tkeep(s_axis_a_tkeep),
        .s_axis_tlast(s_axis_a_tlast), .s_axis_tuser(s_axis_a_tuser), .s_axis_tvalid(s_axis_a_tvalid),
        .item_o(a), .valid_o(a_valid), .ready_i(a_ready), .stats_o(rx_a_o), .warning_o(line_a_warning_o)
    );
    mold_rx #(
        .DST_MAC(RX_B_MAC), .DST_IP(RX_B_IP), .DST_PORT(RX_B_PORT),
        .SESSION(SESSION), .ADDR_BITS(RX_ADDR_BITS), .MARKET_ONLY(1)
    ) rx_b (
        .clk, .rst_n, .itch_i(itch_q), .cycle_i(cycle_q),
        .s_axis_tdata(s_axis_b_tdata), .s_axis_tkeep(s_axis_b_tkeep),
        .s_axis_tlast(s_axis_b_tlast), .s_axis_tuser(s_axis_b_tuser), .s_axis_tvalid(s_axis_b_tvalid),
        .item_o(b), .valid_o(b_valid), .ready_i(b_ready), .stats_o(rx_b_o), .warning_o(line_b_warning_o)
    );
    body_t body;
    logic [31:0] seqno;
    logic tainted, msg_valid, msg_ready, merge_fault, new_gap;
    line_merge #(.FIRST_SEQ(FIRST_SEQ), .GAP_WAIT_CYCLES(GAP_WAIT_CYCLES)) merge_ab (
        .clk, .rst_n, .a_i(a), .b_i(b), .a_valid_i(a_valid), .b_valid_i(b_valid),
        .a_ready_o(a_ready), .b_ready_o(b_ready),
        .body_o(body), .seq_o(seqno), .tainted_o(tainted), .valid_o(msg_valid), .ready_i(msg_ready),
        .expected_o, .missing_o, .accepted_o, .duplicates_o, .gaps_o, .heartbeats_o,
        .ends_o, .after_end_o, .gap_o, .ended_o, .fault_o(merge_fault), .new_gap_o(new_gap)
    );

    lanes_t book_halted;
    logic [255:0] book_tick;
    logic book_ready, book_valid, book_partial, md_ready;
    itch_book #(.NUM_LOCATES(N), .LOCATES(VENUE_IDS), .ORDER_BITS(ORDER_BITS)) book (
        .clk, .rst_n, .body_i(body), .seq_i(seqno), .tainted_i(tainted),
        .valid_i(msg_valid && itch_q), .ready_o(book_ready),
        .tick_o(book_tick), .partial_o(book_partial), .valid_o(book_valid), .ready_i(md_ready),
        .errors_o(book_errors_o), .halted_o(book_halted), .ignored_o, .skipped_o
    );
    assign trading_halted_o = itch_q ? book_halted : '0;
    assign msg_ready = itch_q ? book_ready : md_ready;
    wire book_fault = itch_q && (merge_fault || |book_errors_o);

    lanes_t invalidating, stop_lanes, auto_debt;
    logic retire_valid, retire_ready, strategy_fire;
    logic [255:0] queue_head;
    assign audit_strategy_fire_o = strategy_fire;
    assign audit_book_fault_o = book_fault;
    assign audit_invalidating_o = invalidating;
    net_snoop_v2 #(.LANES(N), .VENUE_IDS(VENUE_IDS)) router (
        .clk, .rst_n, .itch_i(itch_q), .time_fault_i(time_fault_o), .book_fault_i(book_fault),
        .now_ns_i(guard_time), .gap_event_i(new_gap), .halted_i(trading_halted_o),
        .mid_i(hw_ref_mid_o), .last_md_i(hw_last_md_seq_o),
        .md_i(itch_q ? book_tick : body[255:0]), .md_valid_i(itch_q ? book_valid : msg_valid),
        .md_partial_i(book_partial), .md_ready_o(md_ready),
        .exec_i(s_axis_exec_tdata), .exec_valid_i(s_axis_exec_tvalid), .exec_ready_o(s_axis_exec_tready),
        .retire_i(queue_head), .retire_valid_i(retire_valid), .retire_ready_o(retire_ready),
        .invalidating_o(invalidating), .snoop_o(snoop_data_o), .source_o(snoop_source_o),
        .strategy_fire_o(strategy_fire), .md_dropped_o, .exec_ignored_o, .local_done_o
    );

    logic [255:0] candidate;
    logic candidate_valid, candidate_ready, pressure;
    for (genvar i = 0; i < N; i++) begin : g_debt
        assign auto_debt[i] = |hw_cancel_pending_o[i];
    end
    net_strategy_v2 #(.LANES(N)) strategies (
        .clk, .rst_n, .tick_i(snoop_data_o), .tick_fire_i(strategy_fire),
        .pressure_i(pressure), .slot_free_i(!checked_valid_o || checked_ready_o), .auto_due_i(|auto_debt),
        .candidate_o(candidate), .valid_o(candidate_valid), .ready_i(candidate_ready),
        .refused_o, .pressure_refused_o, .coalesced_o, .fault_o(strategy_fault_o)
    );

    // Pressure NEVER enters kill. Global incidents cancel all instruments;
    // the guard detects local incidents and emits per-lane cancels itself.
    wire global_stop = kill_switch_i || ended_o || time_fault_o || strategy_fault_o;
    assign stop_lanes = hw_feed_fault_o | hw_loss_latched_o | trading_halted_o |
                        invalidating | {N{book_fault}};
    hard_risk_guard_v2 #(
        .NUM_INSTRUMENTS(N), .MAX_ORDER_QTY(MAX_ORDER_QTY), .MAX_NET_POS(MAX_NET_POS),
        .PRICE_COLLAR_TICKS(PRICE_COLLAR_TICKS), .MAX_ORDERS_PER_WINDOW(MAX_ORDERS_PER_WINDOW),
        .RATE_WINDOW_NS(RATE_WINDOW_NS), .LOSS_LIMIT_TICKS(LOSS_LIMIT_TICKS), .STALE_NS(STALE_NS)
    ) guard (
        .clk, .rst_n, .now_ns_i(guard_time), .kill_switch_i(global_stop), .clear_loss_i,
        .snoop_tick_tdata(snoop_data_o), .snoop_tick_fire(|snoop_source_o),
        .s_axis_order_tdata(candidate), .s_axis_order_tvalid(candidate_valid),
        .s_axis_order_tready(candidate_ready),
        .m_axis_order_tdata(checked_data_o), .m_axis_order_tvalid(checked_valid_o),
        .m_axis_order_tready(checked_ready_o), .m_axis_order_auto_o(checked_auto_o),
        .hw_net_pos_o, .hw_open_buy_o, .hw_open_sell_o, .hw_ref_mid_o, .hw_pnl_o,
        .hw_last_md_seq_o, .hw_last_md_ns_o, .hw_cancel_pending_o,
        .hw_loss_latched_o, .hw_gap_o, .hw_stale_o, .hw_feed_fault_o, .hw_fatal_o, .risk_reject_cnt_o
    );

    logic launch_ready;
    logic [31:0] unused_v1_throttled;
    order_queue #(.ADDR_BITS(TX_ADDR_BITS), .TRACK_RESERVATIONS(1), .LANES(N)) orders (
        .clk, .rst_n, .stop_i(global_stop), .lane_stop_i(stop_lanes), .pressure_o(pressure),
        .order_i(checked_data_o), .valid_i(checked_valid_o), .ready_o(checked_ready_o),
        .launch_data_o(queue_head), .launch_o, .launch_ready_i(launch_ready),
        .retire_valid_o(retire_valid), .retire_ready_i(retire_ready),
        .high_water_o(order_high_water_o), .no_action_o, .throttled_o(unused_v1_throttled), .voided_o
    );
    always_comb begin
        launch_data_o = queue_head;
        launch_data_o[111:96] = 0;
        for (int i = 0; i < N; i++)
            if (order_symbol(queue_head) == 16'(i+1)) launch_data_o[111:96] = VENUE_IDS[i];
    end
    order_tx #(
        .SRC_MAC(TX_SRC_MAC), .DST_MAC(TX_DST_MAC), .SRC_IP(TX_SRC_IP), .DST_IP(TX_DST_IP),
        .SRC_PORT(TX_SRC_PORT), .DST_PORT(TX_DST_PORT)
    ) tx (
        .clk, .rst_n, .s_axis_order_tdata(launch_data_o), .s_axis_order_tvalid(launch_o),
        .s_axis_order_tready(launch_ready),
        .m_axis_tdata(m_axis_tx_tdata), .m_axis_tkeep(m_axis_tx_tkeep),
        .m_axis_tlast(m_axis_tx_tlast), .m_axis_tuser(m_axis_tx_tuser),
        .m_axis_tvalid(m_axis_tx_tvalid), .m_axis_tready(m_axis_tx_tready), .frames_o(tx_frames_o)
    );
endmodule
