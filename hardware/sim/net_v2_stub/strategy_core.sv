// Simulation only. Snapshot parity chooses unequal legs. Reserved test
// prices deliberately violate ONE integration contract at a time.
module strategy_core
    import tickforge_wire_pkg::*;
(
    input logic clk, rst_n,
    input logic [255:0] s_axis_tick_tdata,
    input logic s_axis_tick_tvalid,
    output logic s_axis_tick_tready,
    output logic [255:0] m_axis_order_tdata,
    output logic m_axis_order_tvalid,
    input logic m_axis_order_tready
);
    logic [15:0] learned_lane;
    wire [31:0] px = tick_bid_px(s_axis_tick_tdata);
    wire [15:0] sym = tick_symbol(s_axis_tick_tdata);
    wire snapshot = tick_msg_type(s_axis_tick_tdata) == MSG_BOOK_SNAPSHOT_L1;
    wire cancel = px == 50004 || px == 50006;
    // Only the PnL saturation test relaxes the guard limits enough to
    // admit this quote. All the ordinary pressure bursts use 3/7 or 7/3.
    wire large_quote = px == 50005;
    wire collide = snapshot && px == 50002 && learned_lane != 0;
    wire slot = !m_axis_order_tvalid || m_axis_order_tready;
    assign s_axis_tick_tready = slot && !(snapshot && (px == 50003 || (px == 50007 && !s_axis_tick_tvalid)));
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            learned_lane <= 0;
            m_axis_order_tvalid <= 0;
            m_axis_order_tdata <= 0;
        end else if (slot) begin
            if (s_axis_tick_tvalid && s_axis_tick_tready) learned_lane <= sym;
            // On collision even the other primed cores respond. Each uses
            // its OWN symbol, isolating the multi-valid detector.
            m_axis_order_tvalid <= collide || (s_axis_tick_tvalid && s_axis_tick_tready && snapshot);
            m_axis_order_tdata <= pack_order(
                tick_ts(s_axis_tick_tdata), tick_seq(s_axis_tick_tdata),
                collide ? learned_lane : (px == 50001 || px == 50006) ? 16'd0 : sym,
                cancel ? ACT_CANCEL_ALL : ACT_QUOTE_BOTH, 0,
                px, tick_ask_px(s_axis_tick_tdata),
                cancel ? 0 : large_quote ? 2000000000 : px[0] ? 7 : 3,
                cancel ? 0 : large_quote ? 2000000000 : px[0] ? 3 : 7);
        end
    end
endmodule
