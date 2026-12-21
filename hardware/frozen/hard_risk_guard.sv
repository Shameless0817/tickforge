// TickForge Frozen Hard Risk Guard (SHA-256 Locked)
// Human-authored immutable pre-trade risk enforcement sitting downstream of strategy_core.
// Adds exactly 1 deterministic registered pipeline cycle (II=1, zero jitter).
// Uses clock-frequency-independent timestamp windowing (RATE_WINDOW_NS) for rate limiting.
// Agents CANNOT bypass or modify this module.
module hard_risk_guard
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned MAX_ORDER_QTY         = 20,
    parameter int unsigned MAX_NET_POS           = 100,
    parameter int unsigned PRICE_COLLAR_TICKS    = 50,
    parameter int unsigned MAX_ORDERS_PER_WINDOW = 64,
    parameter longint unsigned RATE_WINDOW_NS    = 64'd1000
) (
    input  logic         clk,
    input  logic         rst_n,
    input  logic         kill_switch_i,

    // Snooped authoritative market & fill feed (independent of strategy_core)
    input  logic [255:0] snoop_tick_tdata,
    input  logic         snoop_tick_fire,

    // Candidate order from agent-authored strategy_core
    input  logic [255:0] s_axis_order_tdata,
    input  logic         s_axis_order_tvalid,
    output logic         s_axis_order_tready,

    // Checked outbound order to exchange / NIC MAC
    output logic [255:0] m_axis_order_tdata,
    output logic         m_axis_order_tvalid,
    input  logic         m_axis_order_tready,

    // Hardware audit telemetry
    output logic signed [31:0] hw_net_pos_o,
    output logic [31:0]        hw_ref_mid_o,
    output logic [31:0]        risk_reject_cnt_o
);

    logic signed [31:0] net_pos_q;
    logic [31:0]        ref_mid_q;
    logic               ref_mid_valid_q;
    logic               win_active_q;
    logic [63:0]        win_start_ts_q;
    logic [31:0]        win_ord_q;
    logic [31:0]        reject_cnt_q;

    assign hw_net_pos_o      = net_pos_q;
    assign hw_ref_mid_o      = ref_mid_q;
    assign risk_reject_cnt_o = reject_cnt_q;

    // AXI-Stream backpressure-safe stall control
    logic guard_en;
    assign guard_en            = (~m_axis_order_tvalid) | m_axis_order_tready;
    assign s_axis_order_tready = guard_en;

    // Combinational snoop decode
    logic [7:0]  sn_type;
    logic [1:0]  sn_side;
    logic [31:0] sn_bpx;
    logic [31:0] sn_apx;
    logic [31:0] sn_bqty;
    logic [31:0] sn_mid_px;
    assign sn_type   = tick_msg_type(snoop_tick_tdata);
    assign sn_side   = tick_side(snoop_tick_tdata);
    assign sn_bpx    = tick_bid_px(snoop_tick_tdata);
    assign sn_apx    = tick_ask_px(snoop_tick_tdata);
    assign sn_bqty   = tick_bid_qty(snoop_tick_tdata);
    assign sn_mid_px = (sn_bpx >> 1) + (sn_apx >> 1) + {31'd0, sn_bpx[0] & sn_apx[0]};

    // Combinational candidate order decode & risk evaluation
    logic [63:0] cand_ts;
    logic [31:0] cand_seq;
    logic [15:0] cand_sym;
    logic [7:0]  cand_act;
    logic [31:0] cand_bpx;
    logic [31:0] cand_apx;
    logic [31:0] cand_bqty;
    logic [31:0] cand_aqty;

    assign cand_ts   = order_ts(s_axis_order_tdata);
    assign cand_seq  = order_seq(s_axis_order_tdata);
    assign cand_sym  = order_symbol(s_axis_order_tdata);
    assign cand_act  = order_action(s_axis_order_tdata);
    assign cand_bpx  = order_bid_px(s_axis_order_tdata);
    assign cand_apx  = order_ask_px(s_axis_order_tdata);
    assign cand_bqty = order_bid_qty(s_axis_order_tdata);
    assign cand_aqty = order_ask_qty(s_axis_order_tdata);

    logic has_bid_leg;
    logic has_ask_leg;
    logic is_cancel;
    logic is_active_order;
    logic [7:0] risk_flags_comb;
    logic [31:0] bid_diff;
    logic [31:0] ask_diff;
    logic signed [32:0] proj_pos_buy;
    logic signed [32:0] proj_pos_sell;
    logic signed [32:0] max_pos_s;
    logic win_expired;
    logic [31:0] eff_win_ord;

    assign is_cancel       = (cand_act == ACT_CANCEL_ALL);
    assign has_bid_leg     = (cand_act == ACT_NEW_BID) || (cand_act == ACT_QUOTE_BOTH);
    assign has_ask_leg     = (cand_act == ACT_NEW_ASK) || (cand_act == ACT_QUOTE_BOTH);
    assign is_active_order = has_bid_leg || has_ask_leg;

    assign bid_diff = (cand_bpx >= ref_mid_q) ? (cand_bpx - ref_mid_q) : (ref_mid_q - cand_bpx);
    assign ask_diff = (cand_apx >= ref_mid_q) ? (cand_apx - ref_mid_q) : (ref_mid_q - cand_apx);

    assign max_pos_s     = $signed({1'b0, MAX_NET_POS[31:0]});
    assign proj_pos_buy  = $signed({net_pos_q[31], net_pos_q}) + $signed({1'b0, cand_bqty});
    assign proj_pos_sell = $signed({net_pos_q[31], net_pos_q}) - $signed({1'b0, cand_aqty});

    assign win_expired = (!win_active_q) || (cand_ts < win_start_ts_q) || ((cand_ts - win_start_ts_q) >= RATE_WINDOW_NS);
    assign eff_win_ord = win_expired ? 32'd0 : win_ord_q;

    always_comb begin
        risk_flags_comb = 8'd0;
        if (is_active_order && !is_cancel) begin
            // 0. External hardware Kill-Switch
            if (kill_switch_i) begin
                risk_flags_comb[RISK_BIT_KILL_SWITCH] = 1'b1;
            end
            // 1. Max single-order quantity cap
            if ((has_bid_leg && (cand_bqty == 32'd0 || cand_bqty > MAX_ORDER_QTY[31:0])) ||
                (has_ask_leg && (cand_aqty == 32'd0 || cand_aqty > MAX_ORDER_QTY[31:0]))) begin
                risk_flags_comb[RISK_BIT_MAX_QTY] = 1'b1;
            end
            // 2. Hard net inventory position bounds
            if ((has_bid_leg && (proj_pos_buy > max_pos_s)) ||
                (has_ask_leg && (proj_pos_sell < -max_pos_s))) begin
                risk_flags_comb[RISK_BIT_MAX_POS] = 1'b1;
            end
            // 3. Fat-finger price collar vs authoritative market reference mid
            if ((has_bid_leg && (cand_bpx == 32'd0 || (ref_mid_valid_q && (bid_diff > PRICE_COLLAR_TICKS[31:0])))) ||
                (has_ask_leg && (cand_apx == 32'd0 || (ref_mid_valid_q && (ask_diff > PRICE_COLLAR_TICKS[31:0]))))) begin
                risk_flags_comb[RISK_BIT_PRICE_COLLAR] = 1'b1;
            end
            // 4. Timestamp-windowed order rate limiter
            if (eff_win_ord >= MAX_ORDERS_PER_WINDOW[31:0]) begin
                risk_flags_comb[RISK_BIT_RATE_LIMIT] = 1'b1;
            end
            // 5. Self-cross prevention on two-sided mass quotes
            if ((cand_act == ACT_QUOTE_BOTH) && (cand_bpx >= cand_apx)) begin
                risk_flags_comb[RISK_BIT_SELF_CROSS] = 1'b1;
            end
        end
    end

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            net_pos_q           <= 32'sd0;
            ref_mid_q           <= 32'd0;
            ref_mid_valid_q     <= 1'b0;
            win_active_q        <= 1'b0;
            win_start_ts_q      <= 64'd0;
            win_ord_q           <= 32'd0;
            reject_cnt_q        <= 32'd0;
            m_axis_order_tvalid <= 1'b0;
            m_axis_order_tdata  <= 256'd0;
        end else begin
            // 1. Always track authoritative market mid & fills from wire snoop
            if (snoop_tick_fire) begin
                if ((sn_type == MSG_BOOK_SNAPSHOT_L1) && (sn_bpx > 32'd0) && (sn_apx > sn_bpx)) begin
                    ref_mid_q       <= sn_mid_px;
                    ref_mid_valid_q <= 1'b1;
                end else if (sn_type == MSG_FILL_REPORT) begin
                    if (sn_side == SIDE_BID) begin
                        net_pos_q <= net_pos_q + $signed(sn_bqty);
                    end else begin
                        net_pos_q <= net_pos_q - $signed(sn_bqty);
                    end
                end
            end

            // 2. Registered 1-cycle risk enforcement stage
            if (guard_en) begin
                if (s_axis_order_tvalid) begin
                    m_axis_order_tvalid <= 1'b1;
                    if (risk_flags_comb != 8'd0) begin
                        // Blocked order: zero action & qty, preserve exact hardware risk_flags audit byte
                        m_axis_order_tdata <= pack_order(
                            cand_ts,
                            cand_seq,
                            cand_sym,
                            ACT_NO_ACTION,
                            risk_flags_comb,
                            cand_bpx,
                            cand_apx,
                            32'd0,
                            32'd0
                        );
                        reject_cnt_q <= reject_cnt_q + 32'd1;
                    end else begin
                        // Passed order: forward with risk_flags explicitly cleared by hardware
                        m_axis_order_tdata <= pack_order(
                            cand_ts,
                            cand_seq,
                            cand_sym,
                            cand_act,
                            8'd0,
                            cand_bpx,
                            cand_apx,
                            cand_bqty,
                            cand_aqty
                        );
                        if (is_active_order) begin
                            if (win_expired) begin
                                win_active_q   <= 1'b1;
                                win_start_ts_q <= cand_ts;
                                win_ord_q      <= 32'd1;
                            end else begin
                                win_ord_q <= win_ord_q + 32'd1;
                            end
                        end
                    end
                end else begin
                    m_axis_order_tvalid <= 1'b0;
                end
            end
        end
    end

endmodule
