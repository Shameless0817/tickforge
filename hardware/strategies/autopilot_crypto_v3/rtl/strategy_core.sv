module strategy_core
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned BASE_QUOTE_QTY = 16,
    parameter int unsigned SOFT_POS_LIMIT = 16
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

    assign s_axis_tick_tready = !m_axis_order_tvalid || m_axis_order_tready;

    localparam int signed ROOM = $signed(SOFT_POS_LIMIT) - $signed(BASE_QUOTE_QTY);
    logic [31:0] last_bid;
    // The number of low-order ones encodes the saturating score (0 to 3).
    logic [2:0] score, next_score;
    logic bullish, bearish, active;
    logic signed [31:0] inventory;
    logic [31:0] bid, ask;
    logic snapshot, buy, sell, pending;

    assign bid = tick_bid_px(s_axis_tick_tdata);
    assign ask = tick_ask_px(s_axis_tick_tdata);
    assign snapshot = tick_msg_type(s_axis_tick_tdata) == MSG_BOOK_SNAPSHOT_L1
                      && bid != 0 && ask > bid;

    always_comb begin
        next_score = score;
        if (last_bid != 0 && bid > last_bid)
            next_score = {score[1:0], 1'b1};
        else if (bid < last_bid)
            next_score = {1'b0, score[2:1]};
    end

    // Stay flat until the first price change. From either saturated end,
    // two opposing moves flip the middle bit and reverse the target.
    assign bullish = next_score[1];
    assign bearish = !next_score[1] && (active || !next_score[0]);
    assign buy = bullish && inventory <= ROOM;
    assign sell = bearish && inventory >= -ROOM;

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            active <= 0;
            pending <= 0;
            last_bid <= 0;
            score <= 3'd1;
            inventory <= 0;
            m_axis_order_tvalid <= 0;
            m_axis_order_tdata <= 0;
        end else if (s_axis_tick_tready) begin
            m_axis_order_tvalid <= s_axis_tick_tvalid && snapshot && (buy || sell || pending);
            if (s_axis_tick_tvalid && snapshot) begin
                active <= bullish || bearish;
                pending <= buy || sell;
                last_bid <= bid;
                score <= next_score;
                m_axis_order_tdata <= pack_order(
                    tick_ts(s_axis_tick_tdata), tick_seq(s_axis_tick_tdata),
                    tick_symbol(s_axis_tick_tdata),
                    buy ? ACT_NEW_BID : sell ? ACT_NEW_ASK : ACT_CANCEL_ALL,
                    8'd0, buy ? ask : 0, sell ? bid : 0,
                    buy ? BASE_QUOTE_QTY : 0, sell ? BASE_QUOTE_QTY : 0);
            end else if (s_axis_tick_tvalid && tick_msg_type(s_axis_tick_tdata) == MSG_FILL_REPORT) begin
                if (tick_side(s_axis_tick_tdata) == SIDE_BID)
                    inventory <= inventory + $signed(tick_bid_qty(s_axis_tick_tdata));
                else
                    inventory <= inventory - $signed(tick_bid_qty(s_axis_tick_tdata));
            end
        end
    end
endmodule
