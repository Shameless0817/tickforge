// V2 shell. The strategy ABI is unchanged; only the guard owns risk state.
module t2t_shell_wrap_v2 #(
    parameter int unsigned NUM_INSTRUMENTS = 4,
    parameter logic [NUM_INSTRUMENTS-1:0][31:0] MAX_ORDER_QTY         = {NUM_INSTRUMENTS{32'd20}},
    parameter logic [NUM_INSTRUMENTS-1:0][31:0] MAX_NET_POS           = {NUM_INSTRUMENTS{32'd100}},
    parameter logic [NUM_INSTRUMENTS-1:0][31:0] PRICE_COLLAR_TICKS    = {NUM_INSTRUMENTS{32'd50}},
    parameter logic [NUM_INSTRUMENTS-1:0][31:0] MAX_ORDERS_PER_WINDOW = {NUM_INSTRUMENTS{32'd64}},
    parameter logic [NUM_INSTRUMENTS-1:0][63:0] RATE_WINDOW_NS        = {NUM_INSTRUMENTS{64'd1000}},
    parameter logic [NUM_INSTRUMENTS-1:0][63:0] LOSS_LIMIT_TICKS      = {NUM_INSTRUMENTS{64'd1000}},
    parameter logic [NUM_INSTRUMENTS-1:0][63:0] STALE_NS              = {NUM_INSTRUMENTS{64'd1000000}}
) (
    input  logic clk,
    input  logic rst_n,
    input  logic kill_switch_i,
    input  logic [63:0] now_ns_i,
    input  logic [NUM_INSTRUMENTS-1:0] clear_loss_i,

    input  logic [255:0] s_axis_tick_tdata,
    input  logic         s_axis_tick_tvalid,
    output logic         s_axis_tick_tready,
    output logic [255:0] m_axis_order_tdata,
    output logic         m_axis_order_tvalid,
    input  logic         m_axis_order_tready,
    output logic         m_axis_order_auto_o,

    output logic signed [31:0] hw_net_pos_o        [NUM_INSTRUMENTS],
    output logic        [31:0] hw_open_buy_o       [NUM_INSTRUMENTS],
    output logic        [31:0] hw_open_sell_o      [NUM_INSTRUMENTS],
    output logic        [31:0] hw_ref_mid_o        [NUM_INSTRUMENTS],
    output logic signed [63:0] hw_pnl_o            [NUM_INSTRUMENTS],
    output logic        [31:0] hw_last_md_seq_o    [NUM_INSTRUMENTS],
    output logic        [63:0] hw_last_md_ns_o     [NUM_INSTRUMENTS],
    output logic        [31:0] hw_cancel_pending_o [NUM_INSTRUMENTS],
    output logic [NUM_INSTRUMENTS-1:0] hw_loss_latched_o,
    output logic [NUM_INSTRUMENTS-1:0] hw_gap_o,
    output logic [NUM_INSTRUMENTS-1:0] hw_stale_o,
    output logic [NUM_INSTRUMENTS-1:0] hw_feed_fault_o,
    output logic [NUM_INSTRUMENTS-1:0] hw_fatal_o,
    output logic [31:0] risk_reject_cnt_o
);
    logic [255:0] candidate;
    logic candidate_valid, candidate_ready, tick_ready;
    assign s_axis_tick_tready = rst_n && tick_ready;

    strategy_core u_strategy (
        .clk, .rst_n,
        .s_axis_tick_tdata, .s_axis_tick_tvalid,
        .s_axis_tick_tready(tick_ready),
        .m_axis_order_tdata(candidate),
        .m_axis_order_tvalid(candidate_valid),
        .m_axis_order_tready(candidate_ready)
    );

    hard_risk_guard_v2 #(
        .NUM_INSTRUMENTS(NUM_INSTRUMENTS),
        .MAX_ORDER_QTY(MAX_ORDER_QTY),
        .MAX_NET_POS(MAX_NET_POS),
        .PRICE_COLLAR_TICKS(PRICE_COLLAR_TICKS),
        .MAX_ORDERS_PER_WINDOW(MAX_ORDERS_PER_WINDOW),
        .RATE_WINDOW_NS(RATE_WINDOW_NS),
        .LOSS_LIMIT_TICKS(LOSS_LIMIT_TICKS),
        .STALE_NS(STALE_NS)
    ) u_guard (
        .clk, .rst_n, .kill_switch_i, .now_ns_i, .clear_loss_i,
        .snoop_tick_tdata(s_axis_tick_tdata),
        .snoop_tick_fire(s_axis_tick_tvalid && s_axis_tick_tready),
        .s_axis_order_tdata(candidate),
        .s_axis_order_tvalid(candidate_valid),
        .s_axis_order_tready(candidate_ready),
        .m_axis_order_tdata, .m_axis_order_tvalid, .m_axis_order_tready,
        .m_axis_order_auto_o,
        .hw_net_pos_o, .hw_open_buy_o, .hw_open_sell_o, .hw_ref_mid_o,
        .hw_pnl_o, .hw_last_md_seq_o, .hw_last_md_ns_o,
        .hw_cancel_pending_o, .hw_loss_latched_o, .hw_gap_o,
        .hw_stale_o, .hw_feed_fault_o, .hw_fatal_o, .risk_reject_cnt_o
    );
endmodule
