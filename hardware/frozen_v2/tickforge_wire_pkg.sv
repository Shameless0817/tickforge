// TickForge v2. Compile instead of the v1 package, never alongside it.
// Identical 256-bit little-endian layout; matching codec: tickforge/protocol/wire.py.
package tickforge_wire_pkg;
    /* verilator lint_off UNUSEDPARAM */
    /* verilator lint_off UNUSEDSIGNAL */

    localparam logic [7:0] MSG_NOP              = 8'd0;
    localparam logic [7:0] MSG_BOOK_SNAPSHOT_L1 = 8'd1;
    localparam logic [7:0] MSG_BOOK_DELTA       = 8'd2;
    localparam logic [7:0] MSG_TRADE            = 8'd3;
    localparam logic [7:0] MSG_FILL_REPORT      = 8'd4;
    // Execution stream: bid_qty lots on side are confirmed no longer live.
    localparam logic [7:0] MSG_ORDER_DONE       = 8'd6;

    localparam logic [1:0] SIDE_BID = 2'd0;
    localparam logic [1:0] SIDE_ASK = 2'd1;

    localparam logic [7:0] ACT_NO_ACTION  = 8'd0;
    localparam logic [7:0] ACT_NEW_BID    = 8'd1;
    localparam logic [7:0] ACT_NEW_ASK    = 8'd2;
    localparam logic [7:0] ACT_CANCEL_ALL = 8'd3;
    localparam logic [7:0] ACT_QUOTE_BOTH = 8'd4;

    localparam int unsigned RISK_BIT_KILL_SWITCH  = 0;
    localparam int unsigned RISK_BIT_MAX_QTY      = 1;
    localparam int unsigned RISK_BIT_MAX_POS      = 2;
    localparam int unsigned RISK_BIT_PRICE_COLLAR = 3;
    localparam int unsigned RISK_BIT_RATE_LIMIT   = 4;
    localparam int unsigned RISK_BIT_SELF_CROSS   = 5;
    localparam int unsigned RISK_BIT_LOSS_LIMIT   = 6;
    localparam int unsigned RISK_BIT_FEED_FAULT   = 7;

    function automatic logic [63:0] tick_ts(input logic [255:0] w);
        return w[63:0];
    endfunction

    function automatic logic [31:0] tick_seq(input logic [255:0] w);
        return w[95:64];
    endfunction

    function automatic logic [15:0] tick_symbol(input logic [255:0] w);
        return w[111:96];
    endfunction

    function automatic logic [7:0] tick_msg_type(input logic [255:0] w);
        return w[119:112];
    endfunction

    function automatic logic [1:0] tick_side(input logic [255:0] w);
        return w[121:120];
    endfunction

    function automatic logic [1:0] tick_level(input logic [255:0] w);
        return w[123:122];
    endfunction

    function automatic logic [3:0] tick_venue(input logic [255:0] w);
        return w[127:124];
    endfunction

    function automatic logic [31:0] tick_bid_px(input logic [255:0] w);
        return w[159:128];
    endfunction

    function automatic logic [31:0] tick_ask_px(input logic [255:0] w);
        return w[191:160];
    endfunction

    // Only on FILL_REPORT: signed total cost in whole tick-lots, not per lot.
    // The gateway rounds toward +infinity (negative means a rebate).
    function automatic logic signed [31:0] tick_fill_fee(input logic [255:0] w);
        return tick_msg_type(w) == MSG_FILL_REPORT ? $signed(w[191:160]) : 32'sd0;
    endfunction

    function automatic logic [31:0] tick_bid_qty(input logic [255:0] w);
        return w[223:192];
    endfunction

    function automatic logic [31:0] tick_ask_qty(input logic [255:0] w);
        return w[255:224];
    endfunction

    function automatic logic [255:0] pack_order(
        input logic [63:0] ts_ns,
        input logic [31:0] seq_num,
        input logic [15:0] symbol_id,
        input logic [7:0]  action,
        input logic [7:0]  risk_flags,
        input logic [31:0] bid_px,
        input logic [31:0] ask_px,
        input logic [31:0] bid_qty,
        input logic [31:0] ask_qty
    );
        return {ask_qty, bid_qty, ask_px, bid_px, risk_flags, action, symbol_id, seq_num, ts_ns};
    endfunction

    function automatic logic [63:0] order_ts(input logic [255:0] w);
        return w[63:0];
    endfunction

    function automatic logic [31:0] order_seq(input logic [255:0] w);
        return w[95:64];
    endfunction

    function automatic logic [15:0] order_symbol(input logic [255:0] w);
        return w[111:96];
    endfunction

    function automatic logic [7:0] order_action(input logic [255:0] w);
        return w[119:112];
    endfunction

    function automatic logic [7:0] order_risk_flags(input logic [255:0] w);
        return w[127:120];
    endfunction

    function automatic logic [31:0] order_bid_px(input logic [255:0] w);
        return w[159:128];
    endfunction

    function automatic logic [31:0] order_ask_px(input logic [255:0] w);
        return w[191:160];
    endfunction

    function automatic logic [31:0] order_bid_qty(input logic [255:0] w);
        return w[223:192];
    endfunction

    function automatic logic [31:0] order_ask_qty(input logic [255:0] w);
        return w[255:224];
    endfunction

    /* verilator lint_on UNUSEDSIGNAL */
    /* verilator lint_on UNUSEDPARAM */
endpackage
