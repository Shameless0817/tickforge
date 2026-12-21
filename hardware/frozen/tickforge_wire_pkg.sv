// TickForge Frozen 256-bit Wire Protocol Package (SHA-256 Locked)
// Little-endian 4 x 64-bit layout matching tickforge/protocol/wire.py bit-for-bit.
package tickforge_wire_pkg;
    /* verilator lint_off UNUSEDPARAM */
    /* verilator lint_off UNUSEDSIGNAL */

    // TickMsg.msg_type values
    localparam logic [7:0] MSG_NOP              = 8'd0;
    localparam logic [7:0] MSG_BOOK_SNAPSHOT_L1 = 8'd1;
    localparam logic [7:0] MSG_BOOK_DELTA       = 8'd2;
    localparam logic [7:0] MSG_TRADE            = 8'd3;
    localparam logic [7:0] MSG_FILL_REPORT      = 8'd4;

    // Side encoding
    localparam logic [1:0] SIDE_BID = 2'd0;
    localparam logic [1:0] SIDE_ASK = 2'd1;

    // OrderMsg.action values
    localparam logic [7:0] ACT_NO_ACTION  = 8'd0;
    localparam logic [7:0] ACT_NEW_BID    = 8'd1;
    localparam logic [7:0] ACT_NEW_ASK    = 8'd2;
    localparam logic [7:0] ACT_CANCEL_ALL = 8'd3;
    localparam logic [7:0] ACT_QUOTE_BOTH = 8'd4;

    // HardRiskGuard risk_flags bit positions
    localparam int unsigned RISK_BIT_KILL_SWITCH  = 0;
    localparam int unsigned RISK_BIT_MAX_QTY      = 1;
    localparam int unsigned RISK_BIT_MAX_POS      = 2;
    localparam int unsigned RISK_BIT_PRICE_COLLAR = 3;
    localparam int unsigned RISK_BIT_RATE_LIMIT   = 4;
    localparam int unsigned RISK_BIT_SELF_CROSS   = 5;

    // ---- TickMsg field extractors (256-bit little-endian) ----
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

    function automatic logic [31:0] tick_bid_qty(input logic [255:0] w);
        return w[223:192];
    endfunction

    function automatic logic [31:0] tick_ask_qty(input logic [255:0] w);
        return w[255:224];
    endfunction

    // ---- OrderMsg packer & field extractors (256-bit little-endian) ----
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
        logic [255:0] out_w;
        out_w[63:0]    = ts_ns;
        out_w[95:64]   = seq_num;
        out_w[111:96]  = symbol_id;
        out_w[119:112] = action;
        out_w[127:120] = risk_flags;
        out_w[159:128] = bid_px;
        out_w[191:160] = ask_px;
        out_w[223:192] = bid_qty;
        out_w[255:224] = ask_qty;
        return out_w;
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
