// One registered AXI order stage. Independent snoop, clock and PnL paths run
// even when the exchange stalls. See docs/RISK_GUARD_V2.md for edge semantics.
module hard_risk_guard_v2
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned NUM_INSTRUMENTS = 4,
    // Packed to permit exact -G overrides. Lane zero is the least significant slice.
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

    input  logic [255:0] snoop_tick_tdata,
    input  logic         snoop_tick_fire,
    input  logic [255:0] s_axis_order_tdata,
    input  logic         s_axis_order_tvalid,
    output logic         s_axis_order_tready,
    output logic [255:0] m_axis_order_tdata,
    output logic         m_axis_order_tvalid,
    input  logic         m_axis_order_tready,
    output logic         m_axis_order_auto_o,

    // Lane i is *only* symbol i+1, including for non-power-of-two sizes.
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
    typedef logic [NUM_INSTRUMENTS-1:0] lanes_t;
    typedef logic signed [33:0] lots_t;

    initial begin
        if (NUM_INSTRUMENTS == 0 || NUM_INSTRUMENTS > 65535)
            $fatal(1, "Invalid number of instruments");
    end

    wire [63:0] sn_ts   = tick_ts(snoop_tick_tdata);
    wire [31:0] sn_seq  = tick_seq(snoop_tick_tdata);
    wire [15:0] sn_sym  = tick_symbol(snoop_tick_tdata);
    wire [7:0]  sn_type = tick_msg_type(snoop_tick_tdata);
    wire [1:0]  sn_side = tick_side(snoop_tick_tdata);
    wire [31:0] sn_px   = tick_bid_px(snoop_tick_tdata);
    wire [31:0] sn_ask  = tick_ask_px(snoop_tick_tdata);
    wire [31:0] sn_qty  = tick_bid_qty(snoop_tick_tdata);
    wire snapshot = sn_type == MSG_BOOK_SNAPSHOT_L1;
    wire delta    = sn_type == MSG_BOOK_DELTA;
    wire top_delta = delta && tick_level(snoop_tick_tdata) == 0;
    wire market   = snapshot || delta || sn_type == MSG_TRADE;
    wire execution = sn_type == MSG_FILL_REPORT || sn_type == MSG_ORDER_DONE;
    wire side_ok  = sn_side == SIDE_BID || sn_side == SIDE_ASK;

    wire [63:0] ts   = order_ts(s_axis_order_tdata);
    wire [15:0] sym  = order_symbol(s_axis_order_tdata);
    wire [7:0]  act  = order_action(s_axis_order_tdata);
    wire [31:0] bpx  = order_bid_px(s_axis_order_tdata);
    wire [31:0] apx  = order_ask_px(s_axis_order_tdata);
    wire [31:0] bqty = order_bid_qty(s_axis_order_tdata);
    wire [31:0] aqty = order_ask_qty(s_axis_order_tdata);
    wire buy  = act == ACT_NEW_BID || act == ACT_QUOTE_BOTH;
    wire sell = act == ACT_NEW_ASK || act == ACT_QUOTE_BOTH;
    wire active = buy || sell;

    // Strategy timestamps are opaque payload. Compare against the highest
    // guard time sampled on ANY clock (including stalls and idle cycles).
    // A PTP backstep cannot grant credit, even in a previously idle lane.
    logic [63:0] time_high_q;
    wire rollback = now_ns_i < time_high_q;
    always_ff @(posedge clk) begin
        if (!rst_n) time_high_q <= 0;
        else if (!rollback) time_high_q <= now_ns_i;
    end

    // Cancellation debt is counted, not a pulse or a single sticky bit:
    // re-arming during a long stall cannot erase a previous incident.
    lanes_t pending, rr_mask_q, eligible, grant;
    logic [15:0] cancel_symbol;
    logic killed_q;
    wire slot_free = !m_axis_order_tvalid || m_axis_order_tready;
    // Give competing strategy cancels at least every other free slot.
    wire strategy_cancel = s_axis_order_tvalid && act == ACT_CANCEL_ALL;
    wire inject = (|pending) && !(m_axis_order_auto_o && strategy_cancel);
    wire issue = slot_free && inject;
    assign s_axis_order_tready = rst_n && slot_free && !inject;
    wire take = s_axis_order_tvalid && s_axis_order_tready;
    assign eligible = (|(pending & rr_mask_q)) ? pending & rr_mask_q : pending;
    assign grant = eligible & (~eligible + 1'b1);  // lowest eligible one-hot
    always_comb begin
        cancel_symbol = 0;
        for (int j = 0; j < NUM_INSTRUMENTS; j++)
            if (grant[j]) cancel_symbol = 16'(j + 1);
    end

    // A single snooped beat contributes either net * d(mid), or
    // signed_fill_qty * (mid - fill_px) - fee. Share four 17x17 DSP products
    // across all symbols. Only the valid/tag pipeline needs a reset.
    lanes_t pnl_event, pnl_tag_q [0:4];
    logic [4:0] mark_q;
    logic [31:0] px_l [NUM_INSTRUMENTS], px_r [NUM_INSTRUMENTS];
    logic signed [32:0] lots [NUM_INSTRUMENTS];
    logic [31:0] left_q, right_q;
    logic signed [32:0] lots_q, x_q, y_q;
    logic signed [31:0] fee_q [0:2];
    logic [31:0] ll_q;
    logic signed [32:0] lh_q, hl_q;
    logic signed [33:0] hh_q, cross_q;
    logic signed [65:0] outer_q, change_q;
    always_ff @(posedge clk) begin
        // E: capture mark or fill operands. At most one full-ID match.
        for (int j = 0; j < NUM_INSTRUMENTS; j++) begin
            if (sn_sym == 16'(j + 1)) begin
                left_q  <= px_l[j];
                right_q <= px_r[j];
                lots_q  <= lots[j];
            end
        end
        fee_q[0] <= tick_fill_fee(snoop_tick_tdata);
        fee_q[1] <= fee_q[0];
        fee_q[2] <= fee_q[1];
        // E+1 .. E+4: x,y = signed high * 2^16 + unsigned low.
        x_q <= $signed({1'b0, left_q}) - $signed({1'b0, right_q});
        y_q <= lots_q;
        ll_q <= x_q[15:0] * y_q[15:0];
        lh_q <= $signed({1'b0, x_q[15:0]}) * $signed(y_q[32:16]);
        hl_q <= $signed(x_q[32:16]) * $signed({1'b0, y_q[15:0]});
        hh_q <= $signed(x_q[32:16]) * $signed(y_q[32:16]);
        // E+3: subtract the sign-extended fee in parallel with the cross
        // terms. No 32-bit negation of INT_MIN and no intermediate clamp.
        outer_q <= $signed({hh_q, ll_q}) - 66'(fee_q[2]);
        cross_q <= lh_q + hl_q;
        change_q <= outer_q + $signed({{16{cross_q[33]}}, cross_q, 16'b0});
        mark_q <= {mark_q[3:0], market};
        if (!rst_n) begin
            for (int k = 0; k <= 4; k++) pnl_tag_q[k] <= '0;
        end else begin
            pnl_tag_q[0] <= pnl_event;
            for (int k = 1; k <= 4; k++) pnl_tag_q[k] <= pnl_tag_q[k-1];
        end
    end

    lanes_t selected;
    logic [7:0] lane_flags [NUM_INSTRUMENTS];
    for (genvar i = 0; i < NUM_INSTRUMENTS; i++) begin : bank
        localparam logic [15:0] SYMBOL = 16'(i + 1);
        localparam lots_t CAP = $signed({2'b00, MAX_NET_POS[i]});
        localparam logic signed [63:0] LOSS = $signed(LOSS_LIMIT_TICKS[i]);
        initial begin
            if (MAX_NET_POS[i] == 0 || MAX_NET_POS[i][31] || MAX_ORDER_QTY[i] == 0 ||
                MAX_ORDERS_PER_WINDOW[i] == 0 || RATE_WINDOW_NS[i] == 0 ||
                LOSS <= 0 || STALE_NS[i] == 0)
                $fatal(1, "Invalid v2 risk limits for symbol %0d", SYMBOL);
        end
        assign selected[i] = sym == SYMBOL;
        wire snoop = snoop_tick_fire && sn_sym == SYMBOL;

        // Serial arithmetic: only forward distances 1..2^31-1 advance.
        // A hole (including on a snapshot) poisons the book. Advance the
        // watermark, but wait for a subsequent contiguous, valid snapshot.
        logic seen_q, book_q;
        logic [31:0] bid_q, ask_q, low_q, high_q;
        logic [64:0] stale_at_q;
        wire [31:0] step = sn_seq - hw_last_md_seq_o[i];
        wire new_md = snoop && market && (!seen_q || (step != 0 && !step[31]));
        wire [31:0] bid = snapshot || (top_delta && sn_side == SIDE_BID) ? sn_px : bid_q;
        wire [31:0] ask = snapshot ? sn_ask :
                           (top_delta && sn_side == SIDE_ASK ? sn_px : ask_q);
        wire [31:0] mid = 32'(({1'b0, bid} + {1'b0, ask}) >> 1);
        wire [32:0] lower = {1'b0, mid} - {1'b0, PRICE_COLLAR_TICKS[i]};
        wire [32:0] upper = {1'b0, mid} + {1'b0, PRICE_COLLAR_TICKS[i]};
        wire bad_md = (seen_q && step != 1) || sn_ts > now_ns_i ||
                      (book_q && sn_ts < hw_last_md_ns_o[i]) || sn_px == 0 ||
                      (!snapshot && !side_ok) || (sn_type == MSG_TRADE && sn_qty == 0) ||
                      ((snapshot || (top_delta && book_q)) && ask <= bid);
        wire good_md = new_md && !bad_md && (snapshot || (book_q && !hw_gap_o[i]));
        wire mark = good_md && (snapshot || top_delta);
        assign hw_stale_o[i] = !book_q || now_ns_i < hw_last_md_ns_o[i] ||
                               {1'b0, now_ns_i} >= stale_at_q;

        always_ff @(posedge clk) begin
            if (!rst_n) begin
                seen_q <= 0;
                book_q <= 0;
                bid_q <= 0;
                ask_q <= 0;
                low_q <= 0;
                high_q <= 0;
                stale_at_q <= 0;
                hw_last_md_seq_o[i] <= 0;
                hw_last_md_ns_o[i] <= 0;
                hw_ref_mid_o[i] <= 0;
                hw_gap_o[i] <= 0;
            end else if (new_md) begin
                seen_q <= 1;
                hw_last_md_seq_o[i] <= sn_seq;
                if (bad_md) hw_gap_o[i] <= 1;
                else if (snapshot) hw_gap_o[i] <= 0;
                if (good_md) begin
                    hw_last_md_ns_o[i] <= sn_ts;
                    stale_at_q <= {1'b0, sn_ts} + {1'b0, STALE_NS[i]};
                end
                if (mark) begin
                    book_q <= 1;
                    bid_q <= bid;
                    ask_q <= ask;
                    hw_ref_mid_o[i] <= mid;
                    // Cache price bands so the order path is compare-only.
                    low_q <= lower[32] ? '0 : lower[31:0];
                    high_q <= upper[32] ? '1 : upper[31:0];
                end
            end
        end

        // Fills and DONE share a separate serial space. Retire old lots
        // before adding any concurrent reservation. Neither a strategy nor
        // an injected CANCEL_ALL (nor replacement) releases risk credit.
        logic exec_seen_q;
        logic [31:0] exec_seq_q;
        wire [31:0] exec_step = sn_seq - exec_seq_q;
        wire report = snoop && execution && side_ok && sn_qty != 0 &&
                      (!exec_seen_q || (exec_step != 0 && !exec_step[31]));
        wire fill = report && sn_type == MSG_FILL_REPORT;
        wire retire_buy = report && sn_side == SIDE_BID;
        wire retire_sell = report && sn_side == SIDE_ASK;
        wire [31:0] old_buy = hw_open_buy_o[i];
        wire [31:0] old_sell = hw_open_sell_o[i];
        wire [31:0] left_buy = !retire_buy ? old_buy : (old_buy > sn_qty ? old_buy - sn_qty : 0);
        wire [31:0] left_sell = !retire_sell ? old_sell : (old_sell > sn_qty ? old_sell - sn_qty : 0);
        wire signed [31:0] net = hw_net_pos_o[i];
        wire signed [33:0] net_next = sn_side == SIDE_BID ?
            lots_t'(net) + lots_t'(sn_qty) : lots_t'(net) - lots_t'(sn_qty);
        wire net_overflow = fill && net_next[33:31] != {3{net_next[31]}};
        wire reserve = take && selected[i] && active && lane_flags[i] == 0;

        logic win_q;
        logic [64:0] end_q;
        logic [31:0] count_q;
        wire expired = !win_q || {1'b0, now_ns_i} >= end_q;
        always_ff @(posedge clk) begin
            if (!rst_n) begin
                exec_seen_q <= 0;
                exec_seq_q <= 0;
                hw_net_pos_o[i] <= 0;
                hw_open_buy_o[i] <= 0;
                hw_open_sell_o[i] <= 0;
                win_q <= 0;
                end_q <= 0;
                count_q <= 0;
            end else begin
                if (report) begin
                    exec_seen_q <= 1;
                    exec_seq_q <= sn_seq;
                end
                if (fill) begin
                    hw_net_pos_o[i] <= net_overflow ?
                        (net_next[33] ? 32'sh80000000 : 32'sh7fffffff) : net_next[31:0];
                end
                // Even for net = INT_MIN the admitted total is at most
                // MAX_NET_POS + 2^31 <= UINT_MAX. Retirement only reduces it.
                hw_open_buy_o[i] <= reserve && buy ? left_buy + bqty : left_buy;
                hw_open_sell_o[i] <= reserve && sell ? left_sell + aqty : left_sell;
                if (reserve) begin
                    if (expired) begin
                        win_q <= 1;
                        end_q <= {1'b0, now_ns_i} + {1'b0, RATE_WINDOW_NS[i]};
                        count_q <= 1;
                    end else count_q <= count_q + 1;
                end
            end
        end

        // E+5 saturating PnL accumulator; E+6 separate threshold register.
        // Before the first mark use a zero mid (cash only), no loss test.
        assign pnl_event[i] = mark || fill;
        assign px_l[i] = market ? mid : (sn_side == SIDE_BID ? hw_ref_mid_o[i] : sn_px);
        assign px_r[i] = market ? hw_ref_mid_o[i] : (sn_side == SIDE_BID ? sn_px : hw_ref_mid_o[i]);
        assign lots[i] = market ? $signed({net[31], net}) : $signed({1'b0, sn_qty});
        logic marked_q;
        wire signed [65:0] pnl_next = 66'(hw_pnl_o[i]) + change_q;
        wire pnl_overflow = pnl_tag_q[4][i] && pnl_next[65:63] != {3{pnl_next[63]}};
        always_ff @(posedge clk) begin
            if (!rst_n) begin
                hw_pnl_o[i] <= 0;
                marked_q <= 0;
                hw_loss_latched_o[i] <= 0;
            end else begin
                if (pnl_tag_q[4][i]) begin
                    hw_pnl_o[i] <= pnl_overflow ?
                        (pnl_next[65] ? 64'sh8000000000000000 : 64'sh7fffffffffffffff) :
                        pnl_next[63:0];
                    if (mark_q[4]) marked_q <= 1;
                end
                if (marked_q && hw_pnl_o[i] <= -LOSS) hw_loss_latched_o[i] <= 1;
                else if (clear_loss_i[i]) hw_loss_latched_o[i] <= 0;
            end
        end

        // Report a new incident even if the previous cancel is still due.
        // The initial "not seeded" inhibit is not itself a cancel event.
        logic feed_prev_q, loss_prev_q;
        wire alarm = hw_gap_o[i] || (book_q && hw_stale_o[i]) || hw_fatal_o[i];
        assign hw_feed_fault_o[i] = hw_stale_o[i] || hw_gap_o[i] || hw_fatal_o[i];
        wire request = (kill_switch_i && !killed_q) || (alarm && !feed_prev_q) ||
                       (hw_loss_latched_o[i] && !loss_prev_q);
        wire dequeue = issue && grant[i];
        assign pending[i] = hw_cancel_pending_o[i] != 0;
        always_ff @(posedge clk) begin
            if (!rst_n) begin
                hw_fatal_o[i] <= 0;
                feed_prev_q <= 0;
                loss_prev_q <= 0;
                hw_cancel_pending_o[i] <= 0;
            end else begin
                feed_prev_q <= alarm;
                loss_prev_q <= hw_loss_latched_o[i];
                if (net_overflow || pnl_overflow) hw_fatal_o[i] <= 1;
                if (request && !dequeue) begin
                    if (&hw_cancel_pending_o[i]) hw_fatal_o[i] <= 1;
                    else hw_cancel_pending_o[i] <= hw_cancel_pending_o[i] + 1;
                end else if (dequeue && !request) begin
                    hw_cancel_pending_o[i] <= hw_cancel_pending_o[i] - 1;
                end
            end
        end

        // Parallel 34-bit sums: open + new versus cap -/+ net. Use the
        // pre-edge reservation (no speculative credit for a DONE). An
        // unreserved fill additionally inhibits its own side on this edge.
        wire buy_full = (lots_t'(old_buy) + lots_t'(bqty) > CAP - lots_t'(net)) ||
                        (fill && retire_buy && sn_qty > old_buy);
        wire sell_full = (lots_t'(old_sell) + lots_t'(aqty) > CAP + lots_t'(net)) ||
                         (fill && retire_sell && sn_qty > old_sell);
        logic oversized;
        if (MAX_ORDER_QTY[i] == 32'hffffffff) begin : full_qty_range
            assign oversized = 0;
        end else begin : cap_qty
            assign oversized = (buy && bqty > MAX_ORDER_QTY[i]) || (sell && aqty > MAX_ORDER_QTY[i]);
        end
        always_comb begin
            lane_flags[i] = 0;
            lane_flags[i][RISK_BIT_KILL_SWITCH] = kill_switch_i;
            lane_flags[i][RISK_BIT_MAX_QTY] = oversized || (buy && bqty == 0) || (sell && aqty == 0);
            lane_flags[i][RISK_BIT_MAX_POS] = (buy && buy_full) || (sell && sell_full);
            lane_flags[i][RISK_BIT_PRICE_COLLAR] =
                (buy && (bpx == 0 || (book_q && (bpx < low_q || bpx > high_q)))) ||
                (sell && (apx == 0 || (book_q && (apx < low_q || apx > high_q))));
            lane_flags[i][RISK_BIT_RATE_LIMIT] = rollback || (!expired && count_q >= MAX_ORDERS_PER_WINDOW[i]);
            lane_flags[i][RISK_BIT_SELF_CROSS] = act == ACT_QUOTE_BOTH && bpx >= apx;
            lane_flags[i][RISK_BIT_LOSS_LIMIT] = hw_loss_latched_o[i];
            lane_flags[i][RISK_BIT_FEED_FAULT] = hw_feed_fault_o[i];
        end
    end

    logic [7:0] flags;
    always_comb begin
        flags = 0;
        if (act != ACT_CANCEL_ALL) begin
            if (!(|selected) || (!active && act != ACT_NO_ACTION))
                flags[RISK_BIT_FEED_FAULT] = 1;
            else if (active)
                for (int j = 0; j < NUM_INSTRUMENTS; j++)
                    if (selected[j]) flags = lane_flags[j];
        end
    end

    // Only dequeue into a free output register. Once valid, every bit
    // (including the synthetic qualifier) is immutable until transfer.
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            killed_q <= 0;
            rr_mask_q <= '1;
            m_axis_order_tdata <= 0;
            m_axis_order_tvalid <= 0;
            m_axis_order_auto_o <= 0;
            risk_reject_cnt_o <= 0;
        end else begin
            killed_q <= kill_switch_i;
            if (slot_free) begin
                m_axis_order_tvalid <= inject || s_axis_order_tvalid;
                m_axis_order_auto_o <= inject;
                if (inject) begin
                    rr_mask_q <= ~(grant | (grant - 1'b1));
                    m_axis_order_tdata <= pack_order(now_ns_i, 0, cancel_symbol,
                                                    ACT_CANCEL_ALL, 0, 0, 0, 0, 0);
                end else if (s_axis_order_tvalid) begin
                    m_axis_order_tdata <= pack_order(ts, order_seq(s_axis_order_tdata), sym,
                        flags != 0 ? ACT_NO_ACTION : act, flags, bpx, apx,
                        flags != 0 ? 0 : bqty, flags != 0 ? 0 : aqty);
                    if (flags != 0 && !(&risk_reject_cnt_o))
                        risk_reject_cnt_o <= risk_reject_cnt_o + 1;
                end else m_axis_order_tdata <= 0;
            end
        end
    end
endmodule
