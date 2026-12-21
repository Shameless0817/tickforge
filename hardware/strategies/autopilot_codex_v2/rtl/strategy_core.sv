// One registered decision per accepted L1 update or trade.
module strategy_core
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned BASE_QUOTE_QTY = 8,
    parameter int unsigned BACKOFF_TICKS = 8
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

    logic [255:0] order_data;
    assign s_axis_tick_tready = !m_axis_order_tvalid || m_axis_order_tready;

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
    assign in_ts   = tick_ts(s_axis_tick_tdata);
    assign in_seq  = tick_seq(s_axis_tick_tdata);
    assign in_sym  = tick_symbol(s_axis_tick_tdata);
    assign in_type = tick_msg_type(s_axis_tick_tdata);
    assign in_side = tick_side(s_axis_tick_tdata);
    assign in_lvl  = tick_level(s_axis_tick_tdata);
    assign in_bpx  = tick_bid_px(s_axis_tick_tdata);
    assign in_apx  = tick_ask_px(s_axis_tick_tdata);
    assign in_bqty = tick_bid_qty(s_axis_tick_tdata);

    logic [31:0] bid_q, ask_q, bid, ask, quote_bid, quote_ask;
    logic signed [31:0] inventory_q;
    logic [31:0] bqty_q, aqty_q, bqty, aqty;
    logic initialized_q, snapshot, delta, update_book, emit_quote;

    assign snapshot = in_type == MSG_BOOK_SNAPSHOT_L1;
    assign delta = (in_type == MSG_BOOK_DELTA) && (in_lvl == 0);
    assign bid = (snapshot || (delta && in_side == SIDE_BID)) ? in_bpx : bid_q;
    assign ask = snapshot ? in_apx : ((delta && in_side != SIDE_BID) ? in_bpx : ask_q);
    assign bqty = (snapshot || (delta && in_side == SIDE_BID)) ? in_bqty : bqty_q;
    assign aqty = snapshot ? tick_ask_qty(s_axis_tick_tdata) :
                  ((delta && in_side != SIDE_BID) ? in_bqty : aqty_q);
    assign update_book = delta || (snapshot && bid != 0 && ask > bid);
    assign emit_quote = (snapshot || (initialized_q && (delta || in_type == MSG_TRADE)))
                        && bid != 0 && ask > bid;

    // Retreat on inventory risk or thin depth, saturating at wire limits.
    logic retreat_bid, retreat_ask;
    assign retreat_bid = inventory_q >= 2 || bqty <= (aqty >> 1);
    assign retreat_ask = inventory_q <= -2 || aqty <= (bqty >> 1);
    assign quote_bid = retreat_bid ?
                       (bid > BACKOFF_TICKS ? bid - BACKOFF_TICKS : 32'd1) : bid;
    assign quote_ask = retreat_ask ?
                       (ask > ~BACKOFF_TICKS ? 32'hffff_ffff : ask + BACKOFF_TICKS) : ask;

    // Share the size selector across both sides, parallel to price logic.
    logic [31:0] bid_size, ask_size, base_size;
    // Upper bits are all zero for 0..3 and all one for -4..-1.
    logic small_position;
    assign small_position = (|inventory_q[1:0]) &&
                            ((~|inventory_q[31:2]) || (&inventory_q[31:2]));
    assign base_size = small_position ? 32'd5 : BASE_QUOTE_QTY;
    assign bid_size = inventory_q > 0 ? 32'd1 : base_size;
    assign ask_size = inventory_q < 0 ? 32'd1 : base_size;

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            m_axis_order_tvalid <= 1'b0;
            m_axis_order_tdata <= '0;
        end else if (s_axis_tick_tready) begin
            m_axis_order_tvalid <= s_axis_tick_tvalid && emit_quote;
            if (s_axis_tick_tvalid && emit_quote) m_axis_order_tdata <= order_data;
        end
    end

    assign order_data = pack_order(
        in_ts, in_seq, in_sym, ACT_QUOTE_BOTH, 8'd0,
        quote_bid, quote_ask, bid_size, ask_size
    );

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            initialized_q <= 1'b0;
            bqty_q <= 0;
            aqty_q <= 0;
            bid_q <= 0;
            ask_q <= 0;
            inventory_q <= 0;
        end else if (s_axis_tick_tready && s_axis_tick_tvalid) begin
            if (update_book) begin
                bqty_q <= bqty;
                aqty_q <= aqty;
                bid_q <= bid;
                ask_q <= ask;
                if (snapshot) initialized_q <= 1'b1;
            end
            if (in_type == MSG_FILL_REPORT) begin
                inventory_q <= (in_side == SIDE_BID) ?
                    inventory_q + $signed(in_bqty) : inventory_q - $signed(in_bqty);
            end
        end
    end
endmodule
