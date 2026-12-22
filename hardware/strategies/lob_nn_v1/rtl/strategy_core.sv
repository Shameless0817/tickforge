// TickForge Strategy #4: lob_nn_v1
// Inline Quantized Shift-Add Neural Network LOB Predictor (6 Features -> 8 ReLU -> 3 Logits)
// Synthesizable SystemVerilog-2012, 3 cleanly balanced registered pipeline stages
// (+1 cycle frozen HardRiskGuard = 4 cycles total T2T, 0 jitter, II=1, 0 DSP, 300+ MHz Post-PnR target).
module strategy_core
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned BASE_QUOTE_QTY      = 6,
    parameter int unsigned BACKOFF_TICKS       = 8,
    parameter int unsigned TOXIC_NEURON_THRESH = 24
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

    // Clamping & ReLU helpers (pure LUT logic, zero DSP)
    function automatic logic signed [11:0] clamp12(input logic signed [31:0] x, input logic signed [31:0] lo, input logic signed [31:0] hi);
        if (x < lo) return lo[11:0];
        else if (x > hi) return hi[11:0];
        else return x[11:0];
    endfunction

    function automatic logic signed [15:0] relu16(input logic signed [15:0] x);
        return x[15] ? 16'sd0 : x;
    endfunction

    function automatic logic signed [11:0] abs12(input logic signed [11:0] x);
        return x[11] ? -x : x;
    endfunction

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

    // On-chip L1 book + inventory state
    logic [31:0] bid_px_q, ask_px_q, bid_qty_q, ask_qty_q, prev_mid_q;
    logic        book_valid_q;
    logic signed [31:0] inventory_q;

    // -------------------------------------------------------------------------
    // Stage 0 -> Stage 1: Fast LOB Update + 6-Feature Extraction (1 cycle)
    // -------------------------------------------------------------------------
    logic [31:0] next_bpx_c, next_apx_c, next_bqty_c, next_aqty_c, mid_px_c, spread_c;
    logic        next_valid_c, eval_c;
    logic signed [31:0] delta_bid_c, delta_ask_c, ofi_inst_c, mom_c, trade_imp_c;
    logic signed [11:0] f0_c, f1_c, f2_c, f3_c, f4_c, f5_c;

    always_comb begin
        next_bpx_c   = bid_px_q;
        next_apx_c   = ask_px_q;
        next_bqty_c  = bid_qty_q;
        next_aqty_c  = ask_qty_q;
        next_valid_c = book_valid_q;
        eval_c       = 1'b0;
        delta_bid_c  = 32'sd0;
        delta_ask_c  = 32'sd0;
        ofi_inst_c   = 32'sd0;
        trade_imp_c  = 32'sd0;

        if (in_type == MSG_BOOK_SNAPSHOT_L1 && in_bpx > 32'd0 && in_apx > in_bpx) begin
            next_bpx_c   = in_bpx;
            next_apx_c   = in_apx;
            next_bqty_c  = in_bqty;
            next_aqty_c  = in_aqty;
            next_valid_c = 1'b1;
            eval_c       = 1'b1;
            if (book_valid_q) begin
                delta_bid_c = (in_bpx > bid_px_q) ? $signed(in_bqty) :
                              (in_bpx == bid_px_q) ? ($signed(in_bqty) - $signed(bid_qty_q)) :
                              -$signed(bid_qty_q);
                delta_ask_c = (in_apx < ask_px_q) ? $signed(in_aqty) :
                              (in_apx == ask_px_q) ? ($signed(in_aqty) - $signed(ask_qty_q)) :
                              -$signed(ask_qty_q);
                ofi_inst_c  = delta_bid_c - delta_ask_c;
            end
        end else if (in_type == MSG_BOOK_DELTA && in_lvl == 2'd0) begin
            if (in_side == SIDE_BID) begin
                next_bpx_c  = in_bpx;
                next_bqty_c = in_bqty;
                if (book_valid_q) begin
                    ofi_inst_c = (in_bpx > bid_px_q) ? $signed(in_bqty) :
                                 (in_bpx == bid_px_q) ? ($signed(in_bqty) - $signed(bid_qty_q)) :
                                 -$signed(bid_qty_q);
                end
            end else begin
                next_apx_c  = in_bpx;
                next_aqty_c = in_bqty;
                if (book_valid_q) begin
                    delta_ask_c = (in_bpx < ask_px_q) ? $signed(in_bqty) :
                                  (in_bpx == ask_px_q) ? ($signed(in_bqty) - $signed(ask_qty_q)) :
                                  -$signed(ask_qty_q);
                    ofi_inst_c  = -delta_ask_c;
                end
            end
            if (next_valid_c && next_bpx_c > 32'd0 && next_apx_c > next_bpx_c) begin
                eval_c = 1'b1;
            end
        end else if (in_type == MSG_TRADE) begin
            trade_imp_c = (in_side == SIDE_BID) ? $signed(in_bqty) : -$signed(in_bqty);
            ofi_inst_c  = trade_imp_c;
            if (book_valid_q && bid_px_q > 32'd0 && ask_px_q > bid_px_q) begin
                eval_c = 1'b1;
            end
        end

        mid_px_c = (next_bpx_c >> 1) + (next_apx_c >> 1) + {31'd0, next_bpx_c[0] & next_apx_c[0]};
        spread_c = (next_apx_c > next_bpx_c) ? (next_apx_c - next_bpx_c) : 32'd0;
        mom_c    = (book_valid_q && prev_mid_q > 32'd0) ? ($signed(mid_px_c) - $signed(prev_mid_q)) : 32'sd0;

        // 6 signed INT8-range normalized features [-64..63]
        f0_c = clamp12(($signed(next_bqty_c) - $signed(next_aqty_c)) >>> 2, -32'sd64, 32'sd63);
        f1_c = clamp12(ofi_inst_c >>> 2, -32'sd64, 32'sd63);
        f2_c = clamp12(mom_c <<< 3, -32'sd64, 32'sd63);
        f3_c = clamp12($signed(spread_c <<< 2), 32'sd0, 32'sd63);
        f4_c = clamp12(trade_imp_c >>> 1, -32'sd64, 32'sd63);
        f5_c = clamp12(inventory_q <<< 1, -32'sd64, 32'sd63);
    end

    // Stage 1 pipeline registers
    logic               s1_valid_q;
    logic [63:0]        s1_ts_q;
    logic [31:0]        s1_seq_q;
    logic [15:0]        s1_sym_q;
    logic [31:0]        s1_bpx_q, s1_apx_q;
    logic signed [31:0] s1_inv_q;
    logic signed [11:0] s1_f0_q, s1_f1_q, s1_f2_q, s1_f3_q, s1_f4_q, s1_f5_q;

    // -------------------------------------------------------------------------
    // Stage 1 -> Stage 2: Layer 1 Fully-Unrolled Shift-Add MLP (6 -> 8 ReLU)
    // All weights in {-2, -1, 0, +1, +2}: zero DSPs, shallow LUT adder trees
    // -------------------------------------------------------------------------
    logic signed [15:0] e0, e1, e2, e3, e4, e5;
    logic signed [15:0] a0, a1, a2;
    logic signed [15:0] h0_c, h1_c, h2_c, h3_c, h4_c, h5_c, h6_c, h7_c;

    assign e0 = {{4{s1_f0_q[11]}}, s1_f0_q};
    assign e1 = {{4{s1_f1_q[11]}}, s1_f1_q};
    assign e2 = {{4{s1_f2_q[11]}}, s1_f2_q};
    assign e3 = {{4{s1_f3_q[11]}}, s1_f3_q};
    assign e4 = {{4{s1_f4_q[11]}}, s1_f4_q};
    assign e5 = {{4{s1_f5_q[11]}}, s1_f5_q};
    assign a0 = {4'd0, abs12(s1_f0_q)};
    assign a1 = {4'd0, abs12(s1_f1_q)};
    assign a2 = {4'd0, abs12(s1_f2_q)};

    assign h0_c = relu16((e0 <<< 1) + (e1 <<< 1) + e4 - 16'sd16);  // Upward OFI surge
    assign h1_c = relu16(-(e0 <<< 1) - (e1 <<< 1) - e4 - 16'sd16); // Downward OFI surge
    assign h2_c = relu16((e0 <<< 1) + e2 + e4 - 16'sd8);           // Bullish momentum + book
    assign h3_c = relu16(-(e0 <<< 1) - e2 - e4 - 16'sd8);          // Bearish momentum + book
    assign h4_c = relu16((e5 <<< 1) + e1 - 16'sd4);                // Long inventory pressure
    assign h5_c = relu16(-(e5 <<< 1) - e1 - 16'sd4);               // Short inventory pressure
    assign h6_c = relu16(e3 - a1 + 16'sd12);                       // Calm spread-harvest regime
    assign h7_c = relu16((a0 <<< 1) + (a1 <<< 1) + a2 - 16'sd48);  // Toxic volatility / sweep

    // Stage 2 pipeline registers
    logic               s2_valid_q;
    logic [63:0]        s2_ts_q;
    logic [31:0]        s2_seq_q;
    logic [15:0]        s2_sym_q;
    logic [31:0]        s2_bpx_q, s2_apx_q;
    logic signed [31:0] s2_inv_q;
    logic signed [15:0] s2_h0_q, s2_h1_q, s2_h2_q, s2_h3_q, s2_h4_q, s2_h5_q, s2_h6_q, s2_h7_q;

    // -------------------------------------------------------------------------
    // Stage 2 -> Stage 3: Layer 2 (8 -> 3 Logits) + Asymmetric Policy Head
    // -------------------------------------------------------------------------
    logic signed [17:0] logit_up_c, logit_dn_c, logit_fl_c;
    logic               toxic_fire_c, pred_up_c, pred_dn_c;
    logic               retreat_bid_c, retreat_ask_c;
    logic [31:0]        q_bid_px_c, q_ask_px_c, q_bid_qty_c, q_ask_qty_c;
    logic [7:0]         out_act_c;

    always_comb begin
        logit_up_c = {{2{s2_h0_q[15]}}, s2_h0_q} * 18'sd2
                   + {{2{s2_h2_q[15]}}, s2_h2_q} * 18'sd2
                   - {{2{s2_h4_q[15]}}, s2_h4_q}
                   + {{2{s2_h5_q[15]}}, s2_h5_q};
        logit_dn_c = {{2{s2_h1_q[15]}}, s2_h1_q} * 18'sd2
                   + {{2{s2_h3_q[15]}}, s2_h3_q} * 18'sd2
                   + {{2{s2_h4_q[15]}}, s2_h4_q}
                   - {{2{s2_h5_q[15]}}, s2_h5_q};
        logit_fl_c = {{2{s2_h6_q[15]}}, s2_h6_q} * 18'sd2
                   - {{2{s2_h7_q[15]}}, s2_h7_q} * 18'sd2
                   + 18'sd16;

        toxic_fire_c = (s2_h7_q >= $signed(TOXIC_NEURON_THRESH[15:0]));
        pred_up_c    = (logit_up_c > logit_fl_c) && (logit_up_c >= logit_dn_c);
        pred_dn_c    = (logit_dn_c > logit_fl_c) && (logit_dn_c > logit_up_c);

        // Directional neural retreat + inventory risk guard
        retreat_bid_c = toxic_fire_c || pred_dn_c || (s2_inv_q >= 32'sd2);
        retreat_ask_c = toxic_fire_c || pred_up_c || (s2_inv_q <= -32'sd2);

        q_bid_px_c  = retreat_bid_c
                    ? ((s2_bpx_q > BACKOFF_TICKS[31:0]) ? (s2_bpx_q - BACKOFF_TICKS[31:0]) : 32'd1)
                    : s2_bpx_q;
        q_ask_px_c  = retreat_ask_c
                    ? ((s2_apx_q > (32'hFFFF_FFFF - BACKOFF_TICKS[31:0])) ? 32'hFFFF_FFFF : (s2_apx_q + BACKOFF_TICKS[31:0]))
                    : s2_apx_q;

        q_bid_qty_c = (s2_inv_q > 32'sd0 || retreat_bid_c) ? 32'd1 : BASE_QUOTE_QTY[31:0];
        q_ask_qty_c = (s2_inv_q < 32'sd0 || retreat_ask_c) ? 32'd1 : BASE_QUOTE_QTY[31:0];

        out_act_c   = toxic_fire_c ? ACT_CANCEL_ALL : ACT_QUOTE_BOTH;
    end

    // Sequential pipeline update
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            bid_px_q            <= 32'd0;
            ask_px_q            <= 32'd0;
            bid_qty_q           <= 32'd0;
            ask_qty_q           <= 32'd0;
            prev_mid_q          <= 32'd0;
            book_valid_q        <= 1'b0;
            inventory_q         <= 32'sd0;
            s1_valid_q          <= 1'b0;
            s1_ts_q             <= 64'd0;
            s1_seq_q            <= 32'd0;
            s1_sym_q            <= 16'd0;
            s1_bpx_q            <= 32'd0;
            s1_apx_q            <= 32'd0;
            s1_inv_q            <= 32'sd0;
            s1_f0_q <= 12'sd0; s1_f1_q <= 12'sd0; s1_f2_q <= 12'sd0;
            s1_f3_q <= 12'sd0; s1_f4_q <= 12'sd0; s1_f5_q <= 12'sd0;
            s2_valid_q          <= 1'b0;
            s2_ts_q             <= 64'd0;
            s2_seq_q            <= 32'd0;
            s2_sym_q            <= 16'd0;
            s2_bpx_q            <= 32'd0;
            s2_apx_q            <= 32'd0;
            s2_inv_q            <= 32'sd0;
            s2_h0_q <= 16'sd0; s2_h1_q <= 16'sd0; s2_h2_q <= 16'sd0; s2_h3_q <= 16'sd0;
            s2_h4_q <= 16'sd0; s2_h5_q <= 16'sd0; s2_h6_q <= 16'sd0; s2_h7_q <= 16'sd0;
            m_axis_order_tvalid <= 1'b0;
            m_axis_order_tdata  <= 256'd0;
        end else if (pipe_en) begin
            // Stage 1
            if (s_axis_tick_tvalid) begin
                if (in_type == MSG_BOOK_SNAPSHOT_L1 && in_bpx > 32'd0 && in_apx > in_bpx) begin
                    bid_px_q     <= in_bpx;
                    ask_px_q     <= in_apx;
                    bid_qty_q    <= in_bqty;
                    ask_qty_q    <= in_aqty;
                    prev_mid_q   <= mid_px_c;
                    book_valid_q <= 1'b1;
                end else if (in_type == MSG_BOOK_DELTA && in_lvl == 2'd0) begin
                    if (in_side == SIDE_BID) begin
                        bid_px_q  <= in_bpx;
                        bid_qty_q <= in_bqty;
                    end else begin
                        ask_px_q  <= in_bpx;
                        ask_qty_q <= in_bqty;
                    end
                    if (next_valid_c) prev_mid_q <= mid_px_c;
                end else if (in_type == MSG_FILL_REPORT) begin
                    if (in_side == SIDE_BID) inventory_q <= inventory_q + $signed(in_bqty);
                    else inventory_q <= inventory_q - $signed(in_bqty);
                end

                s1_valid_q <= eval_c;
                s1_ts_q    <= in_ts;
                s1_seq_q   <= in_seq;
                s1_sym_q   <= in_sym;
                s1_bpx_q   <= next_bpx_c;
                s1_apx_q   <= next_apx_c;
                s1_inv_q   <= inventory_q;
                s1_f0_q    <= f0_c;
                s1_f1_q    <= f1_c;
                s1_f2_q    <= f2_c;
                s1_f3_q    <= f3_c;
                s1_f4_q    <= f4_c;
                s1_f5_q    <= f5_c;
            end else begin
                s1_valid_q <= 1'b0;
            end

            // Stage 2 (Layer 1 ReLU activations)
            s2_valid_q <= s1_valid_q;
            s2_ts_q    <= s1_ts_q;
            s2_seq_q   <= s1_seq_q;
            s2_sym_q   <= s1_sym_q;
            s2_bpx_q   <= s1_bpx_q;
            s2_apx_q   <= s1_apx_q;
            s2_inv_q   <= s1_inv_q;
            s2_h0_q <= h0_c; s2_h1_q <= h1_c; s2_h2_q <= h2_c; s2_h3_q <= h3_c;
            s2_h4_q <= h4_c; s2_h5_q <= h5_c; s2_h6_q <= h6_c; s2_h7_q <= h7_c;

            // Stage 3 (Layer 2 Logits + Order output)
            m_axis_order_tvalid <= s2_valid_q;
            if (s2_valid_q) begin
                if (out_act_c == ACT_CANCEL_ALL) begin
                    m_axis_order_tdata <= pack_order(
                        s2_ts_q, s2_seq_q, s2_sym_q, ACT_CANCEL_ALL, 8'd0,
                        32'd0, 32'd0, 32'd0, 32'd0
                    );
                end else begin
                    m_axis_order_tdata <= pack_order(
                        s2_ts_q, s2_seq_q, s2_sym_q, ACT_QUOTE_BOTH, 8'd0,
                        q_bid_px_c, q_ask_px_c, q_bid_qty_c, q_ask_qty_c
                    );
                end
            end
        end
    end

endmodule
