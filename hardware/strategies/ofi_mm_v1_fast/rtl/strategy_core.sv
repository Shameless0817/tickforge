// TickForge Evolved Strategy #2: ofi_mm_v1_fast
// Fused single-cycle strategy core (+1 cycle frozen HardRiskGuard = 2 cycles total T2T, 0 jitter, II=1, 0 DSP!).
// Co-Design upgrades over ofi_mm_v0:
//   1. Pipeline compression: 3 cycles -> 1 cycle (2x faster hardware tick-to-trade: 8.0 ns @ U50, 3.1 ns @ UL3524)
//   2. Dual-trigger shift-only toxic sweep detector (4:1 L1 depth ratio OR |ofi_inst| >= 50 OR |ofi_ema| >= 55)
//   3. Post-sweep hardware cooldown (3 ticks) preventing premature re-entry into aftershock sweeps
//   4. On-chip volatility EMA adaptive spread widening + sharper shift-only inventory skew (zero DSP multipliers)
module strategy_core
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned OFI_SHIFT             = 4,
    parameter int unsigned MAX_SKEW_TICKS        = 3,
    parameter int unsigned INV_GAMMA_SHIFT       = 2,
    parameter int unsigned BASE_HALF_SPREAD      = 1,
    parameter int unsigned MIN_SPREAD_TICKS      = 1,
    parameter int unsigned BASE_QUOTE_QTY        = 4,
    parameter int unsigned INST_OFI_TOXIC_THRESH = 50,
    parameter int unsigned EMA_OFI_TOXIC_THRESH  = 55,
    parameter int unsigned BOOK_RATIO_SHIFT      = 2,
    parameter int unsigned COOLDOWN_TICKS        = 3,
    parameter int unsigned SOFT_POS_LIMIT        = 24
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

    logic pipe_en;
    assign pipe_en            = (~m_axis_order_tvalid) | m_axis_order_tready;
    assign s_axis_tick_tready = pipe_en;

    // On-chip 4-level LOB cache + compact regime state (all pure registers, 0 DSP)
    logic [31:0] lob_bid_px  [0:3];
    logic [31:0] lob_bid_qty [0:3];
    logic [31:0] lob_ask_px  [0:3];
    logic [31:0] lob_ask_qty [0:3];
    logic        book_valid_q;
    logic [31:0] prev_mid_q;
    logic [31:0] vol_ema_q;
    logic [3:0]  cooldown_q;
    logic signed [31:0] inventory_q;
    logic signed [31:0] ofi_ema_q;

    // Inbound decode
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

    // Fused single-cycle combinational datapath
    logic signed [31:0] delta_bid_c;
    logic signed [31:0] delta_ask_c;
    logic signed [31:0] ofi_inst_c;
    logic signed [31:0] ofi_ema_next_c;
    logic [31:0]        best_bid_c;
    logic [31:0]        best_ask_c;
    logic [31:0]        best_bqty_c;
    logic [31:0]        best_aqty_c;
    logic               next_book_valid_c;
    logic               eval_quote_c;

    logic [31:0]        mid_px_c;
    logic [31:0]        spread_c;
    logic [31:0]        mid_diff_c;
    logic [31:0]        vol_ema_next_c;
    logic signed [31:0] abs_inst_c;
    logic signed [31:0] abs_ema_c;
    logic               ratio_toxic_c;
    logic               raw_toxic_c;
    logic               in_cooldown_c;
    logic [3:0]         next_cooldown_c;

    logic signed [31:0] raw_alpha_c;
    logic signed [31:0] alpha_skew_c;
    logic signed [31:0] inv_skew_c;
    logic signed [31:0] fair_px_c;
    logic [31:0]        dyn_half_sp_c;
    logic signed [31:0] cand_bid_c;
    logic signed [31:0] cand_ask_c;
    logic signed [31:0] clamped_bid_c;
    logic signed [31:0] clamped_ask_c;
    logic               allow_bid_c;
    logic               allow_ask_c;

    logic               emit_order_c;
    logic [7:0]         out_act_c;
    logic [31:0]        out_bpx_c;
    logic [31:0]        out_apx_c;
    logic [31:0]        out_bqty_c;
    logic [31:0]        out_aqty_c;

    always_comb begin
        delta_bid_c       = 32'sd0;
        delta_ask_c       = 32'sd0;
        ofi_inst_c        = 32'sd0;
        ofi_ema_next_c    = ofi_ema_q;
        best_bid_c        = lob_bid_px[0];
        best_ask_c        = lob_ask_px[0];
        best_bqty_c       = lob_bid_qty[0];
        best_aqty_c       = lob_ask_qty[0];
        next_book_valid_c = book_valid_q;
        eval_quote_c      = 1'b0;

        if (in_type == MSG_BOOK_SNAPSHOT_L1) begin
            if ((in_bpx > 32'd0) && (in_apx > in_bpx)) begin
                best_bid_c        = in_bpx;
                best_ask_c        = in_apx;
                best_bqty_c       = in_bqty;
                best_aqty_c       = in_aqty;
                next_book_valid_c = 1'b1;
                eval_quote_c      = 1'b1;
                if (book_valid_q) begin
                    if (in_bpx > lob_bid_px[0]) begin
                        delta_bid_c = $signed(in_bqty);
                    end else if (in_bpx == lob_bid_px[0]) begin
                        delta_bid_c = $signed(in_bqty) - $signed(lob_bid_qty[0]);
                    end else begin
                        delta_bid_c = -$signed(lob_bid_qty[0]);
                    end

                    if (in_apx < lob_ask_px[0]) begin
                        delta_ask_c = $signed(in_aqty);
                    end else if (in_apx == lob_ask_px[0]) begin
                        delta_ask_c = $signed(in_aqty) - $signed(lob_ask_qty[0]);
                    end else begin
                        delta_ask_c = -$signed(lob_ask_qty[0]);
                    end

                    ofi_inst_c     = delta_bid_c - delta_ask_c;
                    // Fast EMA decay (1/4 per tick) so post-sweep recovery is snappy
                    ofi_ema_next_c = ofi_ema_q - (ofi_ema_q >>> 2) + ofi_inst_c;
                end else begin
                    ofi_ema_next_c = 32'sd0;
                end
            end
        end else if (in_type == MSG_BOOK_DELTA) begin
            if (in_lvl == 2'd0) begin
                if (in_side == SIDE_BID) begin
                    best_bid_c  = in_bpx;
                    best_bqty_c = in_bqty;
                    if (book_valid_q) begin
                        if (in_bpx > lob_bid_px[0]) begin
                            delta_bid_c = $signed(in_bqty);
                        end else if (in_bpx == lob_bid_px[0]) begin
                            delta_bid_c = $signed(in_bqty) - $signed(lob_bid_qty[0]);
                        end else begin
                            delta_bid_c = -$signed(lob_bid_qty[0]);
                        end
                        ofi_inst_c     = delta_bid_c;
                        ofi_ema_next_c = ofi_ema_q - (ofi_ema_q >>> 2) + ofi_inst_c;
                    end
                end else begin
                    best_ask_c  = in_bpx;
                    best_aqty_c = in_bqty;
                    if (book_valid_q) begin
                        if (in_bpx < lob_ask_px[0]) begin
                            delta_ask_c = $signed(in_bqty);
                        end else if (in_bpx == lob_ask_px[0]) begin
                            delta_ask_c = $signed(in_bqty) - $signed(lob_ask_qty[0]);
                        end else begin
                            delta_ask_c = -$signed(lob_ask_qty[0]);
                        end
                        ofi_inst_c     = -delta_ask_c;
                        ofi_ema_next_c = ofi_ema_q - (ofi_ema_q >>> 2) + ofi_inst_c;
                    end
                end
                if (next_book_valid_c && (best_bid_c > 32'd0) && (best_ask_c > best_bid_c)) begin
                    eval_quote_c = 1'b1;
                end
            end else if (book_valid_q) begin
                if (in_side == SIDE_BID) begin
                    ofi_inst_c = ($signed(in_bqty) - $signed(lob_bid_qty[in_lvl])) >>> 2;
                end else begin
                    ofi_inst_c = -($signed(in_bqty) - $signed(lob_ask_qty[in_lvl])) >>> 2;
                end
                ofi_ema_next_c = ofi_ema_q - (ofi_ema_q >>> 2) + ofi_inst_c;
            end
        end else if (in_type == MSG_TRADE) begin
            ofi_inst_c     = (in_side == SIDE_BID) ? $signed(in_bqty) : -$signed(in_bqty);
            ofi_ema_next_c = ofi_ema_q - (ofi_ema_q >>> 2) + ofi_inst_c;
            if (book_valid_q && (lob_bid_px[0] > 32'd0) && (lob_ask_px[0] > lob_bid_px[0])) begin
                eval_quote_c = 1'b1;
            end
        end

        // Mid, spread & hardware volatility tracker
        mid_px_c = (best_bid_c >> 1) + (best_ask_c >> 1) + {31'd0, best_bid_c[0] & best_ask_c[0]};
        spread_c = (best_ask_c > best_bid_c) ? (best_ask_c - best_bid_c) : 32'd0;
        if (book_valid_q && (prev_mid_q > 32'd0)) begin
            mid_diff_c     = (mid_px_c >= prev_mid_q) ? (mid_px_c - prev_mid_q) : (prev_mid_q - mid_px_c);
            vol_ema_next_c = vol_ema_q - (vol_ema_q >> 3) + (mid_diff_c << 2);
        end else begin
            mid_diff_c     = 32'd0;
            vol_ema_next_c = vol_ema_q;
        end

        // Dual-trigger shift-only toxic sweep detection + cooldown FSM
        abs_inst_c    = (ofi_inst_c < 32'sd0) ? -ofi_inst_c : ofi_inst_c;
        abs_ema_c     = (ofi_ema_next_c < 32'sd0) ? -ofi_ema_next_c : ofi_ema_next_c;
        ratio_toxic_c = ((best_bqty_c >= (best_aqty_c << BOOK_RATIO_SHIFT)) && (best_bqty_c >= 32'd30)) ||
                        ((best_aqty_c >= (best_bqty_c << BOOK_RATIO_SHIFT)) && (best_aqty_c >= 32'd30));
        raw_toxic_c   = ratio_toxic_c ||
                        (abs_inst_c >= $signed(INST_OFI_TOXIC_THRESH[31:0])) ||
                        (abs_ema_c  >= $signed(EMA_OFI_TOXIC_THRESH[31:0]));

        in_cooldown_c = (cooldown_q != 4'd0);
        if (raw_toxic_c) begin
            next_cooldown_c = COOLDOWN_TICKS[3:0];
        end else if (eval_quote_c && (cooldown_q != 4'd0)) begin
            next_cooldown_c = cooldown_q - 4'd1;
        end else begin
            next_cooldown_c = cooldown_q;
        end

        // Reservation price + shift-only Avellaneda-Stoikov inventory skew + volatility spread
        raw_alpha_c = ofi_ema_next_c >>> OFI_SHIFT;
        if (raw_alpha_c > $signed(MAX_SKEW_TICKS[31:0])) begin
            alpha_skew_c = $signed(MAX_SKEW_TICKS[31:0]);
        end else if (raw_alpha_c < -$signed(MAX_SKEW_TICKS[31:0])) begin
            alpha_skew_c = -$signed(MAX_SKEW_TICKS[31:0]);
        end else begin
            alpha_skew_c = raw_alpha_c;
        end

        inv_skew_c    = inventory_q >>> INV_GAMMA_SHIFT;
        fair_px_c     = $signed(mid_px_c) + alpha_skew_c - inv_skew_c;
        dyn_half_sp_c = BASE_HALF_SPREAD[31:0] + ((vol_ema_next_c >> 4) > 32'd2 ? 32'd2 : (vol_ema_next_c >> 4));

        cand_bid_c    = fair_px_c - $signed(dyn_half_sp_c);
        cand_ask_c    = fair_px_c + $signed(dyn_half_sp_c);
        clamped_bid_c = (cand_bid_c > $signed(best_bid_c)) ? $signed(best_bid_c) : cand_bid_c;
        clamped_ask_c = (cand_ask_c < $signed(best_ask_c)) ? $signed(best_ask_c) : cand_ask_c;
        if (clamped_bid_c < 32'sd1) begin
            clamped_bid_c = 32'sd1;
        end
        if (clamped_ask_c <= clamped_bid_c) begin
            clamped_ask_c = clamped_bid_c + 32'sd1;
        end

        allow_bid_c = (inventory_q + $signed(BASE_QUOTE_QTY[31:0])) <= $signed(SOFT_POS_LIMIT[31:0]);
        allow_ask_c = (inventory_q - $signed(BASE_QUOTE_QTY[31:0])) >= -$signed(SOFT_POS_LIMIT[31:0]);

        emit_order_c = 1'b0;
        out_act_c    = ACT_NO_ACTION;
        out_bpx_c    = 32'd0;
        out_apx_c    = 32'd0;
        out_bqty_c   = 32'd0;
        out_aqty_c   = 32'd0;

        if (eval_quote_c) begin
            if (raw_toxic_c || in_cooldown_c) begin
                emit_order_c = 1'b1;
                out_act_c    = ACT_CANCEL_ALL;
            end else if (spread_c >= MIN_SPREAD_TICKS[31:0]) begin
                if (allow_bid_c && allow_ask_c) begin
                    emit_order_c = 1'b1;
                    out_act_c    = ACT_QUOTE_BOTH;
                    out_bpx_c    = clamped_bid_c[31:0];
                    out_apx_c    = clamped_ask_c[31:0];
                    out_bqty_c   = BASE_QUOTE_QTY[31:0];
                    out_aqty_c   = BASE_QUOTE_QTY[31:0];
                end else if (allow_bid_c) begin
                    emit_order_c = 1'b1;
                    out_act_c    = ACT_NEW_BID;
                    out_bpx_c    = clamped_bid_c[31:0];
                    out_bqty_c   = BASE_QUOTE_QTY[31:0];
                end else if (allow_ask_c) begin
                    emit_order_c = 1'b1;
                    out_act_c    = ACT_NEW_ASK;
                    out_apx_c    = clamped_ask_c[31:0];
                    out_aqty_c   = BASE_QUOTE_QTY[31:0];
                end else begin
                    emit_order_c = 1'b1;
                    out_act_c    = ACT_CANCEL_ALL;
                end
            end
        end
    end

    // Single registered output stage (1 cycle in strategy_core + 1 cycle in hard_risk_guard = 2 cycles T2T!)
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            for (int i = 0; i < 4; i = i + 1) begin
                lob_bid_px[i]  <= 32'd0;
                lob_bid_qty[i] <= 32'd0;
                lob_ask_px[i]  <= 32'd0;
                lob_ask_qty[i] <= 32'd0;
            end
            book_valid_q        <= 1'b0;
            prev_mid_q          <= 32'd0;
            vol_ema_q           <= 32'd0;
            cooldown_q          <= 4'd0;
            inventory_q         <= 32'sd0;
            ofi_ema_q           <= 32'sd0;
            m_axis_order_tvalid <= 1'b0;
            m_axis_order_tdata  <= 256'd0;
        end else if (pipe_en) begin
            if (s_axis_tick_tvalid) begin
                if (in_type == MSG_BOOK_SNAPSHOT_L1) begin
                    if ((in_bpx > 32'd0) && (in_apx > in_bpx)) begin
                        lob_bid_px[0]  <= in_bpx;
                        lob_bid_qty[0] <= in_bqty;
                        lob_ask_px[0]  <= in_apx;
                        lob_ask_qty[0] <= in_aqty;
                        book_valid_q   <= 1'b1;
                        prev_mid_q     <= mid_px_c;
                        vol_ema_q      <= vol_ema_next_c;
                    end
                end else if (in_type == MSG_BOOK_DELTA) begin
                    if (in_side == SIDE_BID) begin
                        lob_bid_px[in_lvl]  <= in_bpx;
                        lob_bid_qty[in_lvl] <= in_bqty;
                    end else begin
                        lob_ask_px[in_lvl]  <= in_bpx;
                        lob_ask_qty[in_lvl] <= in_bqty;
                    end
                    if (in_lvl == 2'd0 && next_book_valid_c) begin
                        prev_mid_q <= mid_px_c;
                        vol_ema_q  <= vol_ema_next_c;
                    end
                end else if (in_type == MSG_FILL_REPORT) begin
                    if (in_side == SIDE_BID) begin
                        inventory_q <= inventory_q + $signed(in_bqty);
                    end else begin
                        inventory_q <= inventory_q - $signed(in_bqty);
                    end
                end

                ofi_ema_q  <= ofi_ema_next_c;
                cooldown_q <= next_cooldown_c;

                m_axis_order_tvalid <= emit_order_c;
                if (emit_order_c) begin
                    m_axis_order_tdata <= pack_order(
                        in_ts,
                        in_seq,
                        in_sym,
                        out_act_c,
                        8'd0,
                        out_bpx_c,
                        out_apx_c,
                        out_bqty_c,
                        out_aqty_c
                    );
                end
            end else begin
                m_axis_order_tvalid <= 1'b0;
            end
        end
    end

endmodule
