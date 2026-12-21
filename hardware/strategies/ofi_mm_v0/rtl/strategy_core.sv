// TickForge Seed Strategy #1: ofi_mm_v0
// Multi-level 4-depth LOB cache + Order Flow Imbalance (OFI) EMA + Avellaneda-Stoikov inventory skew
// + Toxic-flow CANCEL_ALL guard.
// Synthesizable SystemVerilog-2012, deterministic 3-cycle pipeline (+1 cycle HardRiskGuard = 4 cycles T2T, 0 jitter, II=1).
module strategy_core
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned OFI_SHIFT         = 4,
    parameter int unsigned MAX_SKEW_TICKS    = 4,
    parameter int unsigned INV_GAMMA_NUM     = 1,
    parameter int unsigned INV_GAMMA_SHIFT   = 4,
    parameter int unsigned HALF_SPREAD_TICKS = 1,
    parameter int unsigned MIN_SPREAD_TICKS  = 1,
    parameter int unsigned BASE_QUOTE_QTY    = 5,
    parameter int unsigned TOXIC_OFI_THRESH  = 65,
    parameter int unsigned SOFT_POS_LIMIT    = 80
) (
    input  logic         clk,
    input  logic         rst_n,

    input  logic [255:0] s_axis_tick_tdata,
    input  logic         s_axis_tick_tvalid,
    output logic         s_axis_tick_tready,

    output logic [255:0] m_axis_order_tdata,
    output logic         m_axis_order_tvalid,
    input  logic         m_axis_order_tready
);

    // Backpressure-safe pipeline enable (II=1 when downstream ready)
    logic pipe_en;
    assign pipe_en            = (~m_axis_order_tvalid) | m_axis_order_tready;
    assign s_axis_tick_tready = pipe_en;

    // -------------------------------------------------------------------------
    // Stage 0 -> Stage 1: On-chip 4-Level LOB Cache + OFI EMA + Inventory State
    // -------------------------------------------------------------------------
    logic [31:0] lob_bid_px  [0:3];
    logic [31:0] lob_bid_qty [0:3];
    logic [31:0] lob_ask_px  [0:3];
    logic [31:0] lob_ask_qty [0:3];
    logic        book_valid_q;
    logic signed [31:0] inventory_q;
    logic signed [31:0] ofi_ema_q;

    // Decode incoming 256-bit TickMsg
    logic [63:0] in_ts;
    logic [31:0] in_seq;
    logic [15:0] in_sym;
    logic [7:0]  in_type;
    logic [1:0]  in_side;
    logic [1:0]  in_lvl;
    logic [31:0] in_bpx;
    logic [31:0] in_apx;
    logic [31:0] in_bqty;
    logic [31:0] in_aqty;

    assign in_ts   = tick_ts(s_axis_tick_tdata);
    assign in_seq  = tick_seq(s_axis_tick_tdata);
    assign in_sym  = tick_symbol(s_axis_tick_tdata);
    assign in_type = tick_msg_type(s_axis_tick_tdata);
    assign in_side = tick_side(s_axis_tick_tdata);
    assign in_lvl  = tick_level(s_axis_tick_tdata);
    assign in_bpx  = tick_bid_px(s_axis_tick_tdata);
    assign in_apx  = tick_ask_px(s_axis_tick_tdata);
    assign in_bqty = tick_bid_qty(s_axis_tick_tdata);
    assign in_aqty = tick_ask_qty(s_axis_tick_tdata);

    // Combinational Cont-Kukanov-Stoikov OFI calculation on incoming tick
    logic signed [31:0] delta_bid_c;
    logic signed [31:0] delta_ask_c;
    logic signed [31:0] ofi_inst_c;
    logic signed [31:0] ofi_ema_next_c;
    logic [31:0]        next_best_bid_c;
    logic [31:0]        next_best_ask_c;
    logic               next_book_valid_c;
    logic               eval_quote_c;

    always_comb begin
        delta_bid_c       = 32'sd0;
        delta_ask_c       = 32'sd0;
        ofi_inst_c        = 32'sd0;
        ofi_ema_next_c    = ofi_ema_q;
        next_best_bid_c   = lob_bid_px[0];
        next_best_ask_c   = lob_ask_px[0];
        next_book_valid_c = book_valid_q;
        eval_quote_c      = 1'b0;

        if (in_type == MSG_BOOK_SNAPSHOT_L1) begin
            if ((in_bpx > 32'd0) && (in_apx > in_bpx)) begin
                next_best_bid_c   = in_bpx;
                next_best_ask_c   = in_apx;
                next_book_valid_c = 1'b1;
                eval_quote_c      = 1'b1;
                if (book_valid_q) begin
                    // Bid contribution to OFI
                    if (in_bpx > lob_bid_px[0]) begin
                        delta_bid_c = $signed(in_bqty);
                    end else if (in_bpx == lob_bid_px[0]) begin
                        delta_bid_c = $signed(in_bqty) - $signed(lob_bid_qty[0]);
                    end else begin
                        delta_bid_c = -$signed(lob_bid_qty[0]);
                    end
                    // Ask contribution to OFI
                    if (in_apx < lob_ask_px[0]) begin
                        delta_ask_c = $signed(in_aqty);
                    end else if (in_apx == lob_ask_px[0]) begin
                        delta_ask_c = $signed(in_aqty) - $signed(lob_ask_qty[0]);
                    end else begin
                        delta_ask_c = -$signed(lob_ask_qty[0]);
                    end
                    ofi_inst_c     = delta_bid_c - delta_ask_c;
                    ofi_ema_next_c = ofi_ema_q - (ofi_ema_q >>> 3) + ofi_inst_c;
                end else begin
                    ofi_ema_next_c = 32'sd0;
                end
            end
        end else if (in_type == MSG_BOOK_DELTA) begin
            if (in_lvl == 2'd0) begin
                if (in_side == SIDE_BID) begin
                    next_best_bid_c = in_bpx;
                    if (book_valid_q) begin
                        if (in_bpx > lob_bid_px[0]) begin
                            delta_bid_c = $signed(in_bqty);
                        end else if (in_bpx == lob_bid_px[0]) begin
                            delta_bid_c = $signed(in_bqty) - $signed(lob_bid_qty[0]);
                        end else begin
                            delta_bid_c = -$signed(lob_bid_qty[0]);
                        end
                        ofi_inst_c     = delta_bid_c;
                        ofi_ema_next_c = ofi_ema_q - (ofi_ema_q >>> 3) + ofi_inst_c;
                    end
                end else begin
                    next_best_ask_c = in_bpx;
                    if (book_valid_q) begin
                        if (in_bpx < lob_ask_px[0]) begin
                            delta_ask_c = $signed(in_bqty);
                        end else if (in_bpx == lob_ask_px[0]) begin
                            delta_ask_c = $signed(in_bqty) - $signed(lob_ask_qty[0]);
                        end else begin
                            delta_ask_c = -$signed(lob_ask_qty[0]);
                        end
                        ofi_inst_c     = -delta_ask_c;
                        ofi_ema_next_c = ofi_ema_q - (ofi_ema_q >>> 3) + ofi_inst_c;
                    end
                end
                if (next_book_valid_c && (next_best_bid_c > 32'd0) && (next_best_ask_c > next_best_bid_c)) begin
                    eval_quote_c = 1'b1;
                end
            end else if (book_valid_q) begin
                // Deeper level (L2..L4) delta folds gently (1/4 weight) into OFI signal
                if (in_side == SIDE_BID) begin
                    ofi_inst_c = ($signed(in_bqty) - $signed(lob_bid_qty[in_lvl])) >>> 2;
                end else begin
                    ofi_inst_c = -($signed(in_bqty) - $signed(lob_ask_qty[in_lvl])) >>> 2;
                end
                ofi_ema_next_c = ofi_ema_q - (ofi_ema_q >>> 3) + ofi_inst_c;
            end
        end else if (in_type == MSG_TRADE) begin
            // Aggressive trade imbalance: buyer-initiated (+qty) vs seller-initiated (-qty)
            ofi_inst_c     = (in_side == SIDE_BID) ? $signed(in_bqty) : -$signed(in_bqty);
            ofi_ema_next_c = ofi_ema_q - (ofi_ema_q >>> 3) + ofi_inst_c;
            if (book_valid_q && (lob_bid_px[0] > 32'd0) && (lob_ask_px[0] > lob_bid_px[0])) begin
                eval_quote_c = 1'b1;
            end
        end
    end

    // Stage 1 pipeline registers
    logic               s1_valid_q;
    logic [63:0]        s1_ts_q;
    logic [31:0]        s1_seq_q;
    logic [15:0]        s1_sym_q;
    logic [31:0]        s1_best_bid_q;
    logic [31:0]        s1_best_ask_q;
    logic signed [31:0] s1_ofi_ema_q;
    logic signed [31:0] s1_inv_q;

    // Stage 2 combinational pricing & skew calculation
    logic [31:0]        s2_mid_px_c;
    logic [31:0]        s2_spread_c;
    logic signed [31:0] s2_abs_ofi_c;
    logic               s2_toxic_c;
    logic signed [31:0] s2_raw_alpha_c;
    logic signed [31:0] s2_alpha_skew_c;
    logic signed [31:0] s2_inv_skew_c;
    logic signed [31:0] s2_fair_px_c;
    logic signed [31:0] max_skew_s;
    logic signed [31:0] toxic_thresh_s;

    assign max_skew_s     = $signed(MAX_SKEW_TICKS[31:0]);
    assign toxic_thresh_s = $signed(TOXIC_OFI_THRESH[31:0]);

    assign s2_mid_px_c  = (s1_best_bid_q >> 1) + (s1_best_ask_q >> 1) + {31'd0, s1_best_bid_q[0] & s1_best_ask_q[0]};
    assign s2_spread_c  = s1_best_ask_q - s1_best_bid_q;
    assign s2_abs_ofi_c = (s1_ofi_ema_q < 32'sd0) ? -s1_ofi_ema_q : s1_ofi_ema_q;
    assign s2_toxic_c   = (s2_abs_ofi_c >= toxic_thresh_s);

    assign s2_raw_alpha_c = s1_ofi_ema_q >>> OFI_SHIFT;
    always_comb begin
        if (s2_raw_alpha_c > max_skew_s) begin
            s2_alpha_skew_c = max_skew_s;
        end else if (s2_raw_alpha_c < -max_skew_s) begin
            s2_alpha_skew_c = -max_skew_s;
        end else begin
            s2_alpha_skew_c = s2_raw_alpha_c;
        end
    end

    assign s2_inv_skew_c = (s1_inv_q * $signed(INV_GAMMA_NUM[31:0])) >>> INV_GAMMA_SHIFT;
    assign s2_fair_px_c  = $signed(s2_mid_px_c) + s2_alpha_skew_c - s2_inv_skew_c;

    // Stage 2 pipeline registers
    logic               s2_valid_q;
    logic [63:0]        s2_ts_q;
    logic [31:0]        s2_seq_q;
    logic [15:0]        s2_sym_q;
    logic [31:0]        s2_best_bid_q;
    logic [31:0]        s2_best_ask_q;
    logic [31:0]        s2_spread_q;
    logic               s2_toxic_q;
    logic signed [31:0] s2_fair_px_q;
    logic signed [31:0] s2_inv_q;

    // Stage 3 combinational quote clamping & order decision
    logic signed [31:0] cand_bid_s;
    logic signed [31:0] cand_ask_s;
    logic signed [31:0] clamped_bid_s;
    logic signed [31:0] clamped_ask_s;
    logic               allow_bid_c;
    logic               allow_ask_c;
    logic [7:0]         out_act_c;
    logic [31:0]        out_bpx_c;
    logic [31:0]        out_apx_c;
    logic [31:0]        out_bqty_c;
    logic [31:0]        out_aqty_c;
    logic               emit_order_c;

    always_comb begin
        cand_bid_s    = s2_fair_px_q - $signed(HALF_SPREAD_TICKS[31:0]);
        cand_ask_s    = s2_fair_px_q + $signed(HALF_SPREAD_TICKS[31:0]);
        clamped_bid_s = (cand_bid_s > $signed(s2_best_bid_q)) ? $signed(s2_best_bid_q) : cand_bid_s;
        clamped_ask_s = (cand_ask_s < $signed(s2_best_ask_q)) ? $signed(s2_best_ask_q) : cand_ask_s;
        if (clamped_bid_s < 32'sd1) begin
            clamped_bid_s = 32'sd1;
        end
        if (clamped_ask_s <= clamped_bid_s) begin
            clamped_ask_s = clamped_bid_s + 32'sd1;
        end

        allow_bid_c = (s2_inv_q + $signed(BASE_QUOTE_QTY[31:0])) <= $signed(SOFT_POS_LIMIT[31:0]);
        allow_ask_c = (s2_inv_q - $signed(BASE_QUOTE_QTY[31:0])) >= -$signed(SOFT_POS_LIMIT[31:0]);

        emit_order_c = 1'b0;
        out_act_c    = ACT_NO_ACTION;
        out_bpx_c    = 32'd0;
        out_apx_c    = 32'd0;
        out_bqty_c   = 32'd0;
        out_aqty_c   = 32'd0;

        if (s2_valid_q) begin
            if (s2_toxic_q) begin
                emit_order_c = 1'b1;
                out_act_c    = ACT_CANCEL_ALL;
            end else if (s2_spread_q >= MIN_SPREAD_TICKS[31:0]) begin
                if (allow_bid_c && allow_ask_c) begin
                    emit_order_c = 1'b1;
                    out_act_c    = ACT_QUOTE_BOTH;
                    out_bpx_c    = clamped_bid_s[31:0];
                    out_apx_c    = clamped_ask_s[31:0];
                    out_bqty_c   = BASE_QUOTE_QTY[31:0];
                    out_aqty_c   = BASE_QUOTE_QTY[31:0];
                end else if (allow_bid_c) begin
                    emit_order_c = 1'b1;
                    out_act_c    = ACT_NEW_BID;
                    out_bpx_c    = clamped_bid_s[31:0];
                    out_bqty_c   = BASE_QUOTE_QTY[31:0];
                end else if (allow_ask_c) begin
                    emit_order_c = 1'b1;
                    out_act_c    = ACT_NEW_ASK;
                    out_apx_c    = clamped_ask_s[31:0];
                    out_aqty_c   = BASE_QUOTE_QTY[31:0];
                end else begin
                    emit_order_c = 1'b1;
                    out_act_c    = ACT_CANCEL_ALL;
                end
            end
        end
    end

    // Sequential pipeline update
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            for (int i = 0; i < 4; i = i + 1) begin
                lob_bid_px[i]  <= 32'd0;
                lob_bid_qty[i] <= 32'd0;
                lob_ask_px[i]  <= 32'd0;
                lob_ask_qty[i] <= 32'd0;
            end
            book_valid_q        <= 1'b0;
            inventory_q         <= 32'sd0;
            ofi_ema_q           <= 32'sd0;
            s1_valid_q          <= 1'b0;
            s1_ts_q             <= 64'd0;
            s1_seq_q            <= 32'd0;
            s1_sym_q            <= 16'd0;
            s1_best_bid_q       <= 32'd0;
            s1_best_ask_q       <= 32'd0;
            s1_ofi_ema_q        <= 32'sd0;
            s1_inv_q            <= 32'sd0;
            s2_valid_q          <= 1'b0;
            s2_ts_q             <= 64'd0;
            s2_seq_q            <= 32'd0;
            s2_sym_q            <= 16'd0;
            s2_best_bid_q       <= 32'd0;
            s2_best_ask_q       <= 32'd0;
            s2_spread_q         <= 32'd0;
            s2_toxic_q          <= 1'b0;
            s2_fair_px_q        <= 32'sd0;
            s2_inv_q            <= 32'sd0;
            m_axis_order_tvalid <= 1'b0;
            m_axis_order_tdata  <= 256'd0;
        end else if (pipe_en) begin
            // ---- Stage 1 update ----
            if (s_axis_tick_tvalid) begin
                if (in_type == MSG_BOOK_SNAPSHOT_L1) begin
                    if ((in_bpx > 32'd0) && (in_apx > in_bpx)) begin
                        lob_bid_px[0]  <= in_bpx;
                        lob_bid_qty[0] <= in_bqty;
                        lob_ask_px[0]  <= in_apx;
                        lob_ask_qty[0] <= in_aqty;
                        book_valid_q   <= 1'b1;
                    end
                end else if (in_type == MSG_BOOK_DELTA) begin
                    if (in_side == SIDE_BID) begin
                        lob_bid_px[in_lvl]  <= in_bpx;
                        lob_bid_qty[in_lvl] <= in_bqty;
                    end else begin
                        lob_ask_px[in_lvl]  <= in_bpx;
                        lob_ask_qty[in_lvl] <= in_bqty;
                    end
                end else if (in_type == MSG_FILL_REPORT) begin
                    if (in_side == SIDE_BID) begin
                        inventory_q <= inventory_q + $signed(in_bqty);
                    end else begin
                        inventory_q <= inventory_q - $signed(in_bqty);
                    end
                end

                ofi_ema_q     <= ofi_ema_next_c;
                s1_valid_q    <= eval_quote_c;
                s1_ts_q       <= in_ts;
                s1_seq_q      <= in_seq;
                s1_sym_q      <= in_sym;
                s1_best_bid_q <= next_best_bid_c;
                s1_best_ask_q <= next_best_ask_c;
                s1_ofi_ema_q  <= ofi_ema_next_c;
                s1_inv_q      <= inventory_q;
            end else begin
                s1_valid_q <= 1'b0;
            end

            // ---- Stage 2 update ----
            s2_valid_q    <= s1_valid_q;
            s2_ts_q       <= s1_ts_q;
            s2_seq_q      <= s1_seq_q;
            s2_sym_q      <= s1_sym_q;
            s2_best_bid_q <= s1_best_bid_q;
            s2_best_ask_q <= s1_best_ask_q;
            s2_spread_q   <= s2_spread_c;
            s2_toxic_q    <= s2_toxic_c;
            s2_fair_px_q  <= s2_fair_px_c;
            s2_inv_q      <= s1_inv_q;

            // ---- Stage 3 update (output AXI-Stream) ----
            m_axis_order_tvalid <= emit_order_c;
            if (emit_order_c) begin
                m_axis_order_tdata <= pack_order(
                    s2_ts_q,
                    s2_seq_q,
                    s2_sym_q,
                    out_act_c,
                    8'd0,
                    out_bpx_c,
                    out_apx_c,
                    out_bqty_c,
                    out_aqty_c
                );
            end
        end
    end

endmodule
