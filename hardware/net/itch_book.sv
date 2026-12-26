// Bounded, exact TotalView-ITCH 5.0 book for the subscribed stock locates.
// The orders are the source of truth: deleting the best price cannot expose
// a discarded level. No hashing, evictions, cent rounding or saturation.
module itch_book
    import net_pkg::*;
    import tickforge_wire_pkg::*;
#(
    parameter logic [15:0] LOCATE_0 = 16'd11,
    parameter logic [15:0] LOCATE_1 = 16'd42,
    parameter int unsigned ORDER_BITS = 4,
    parameter int unsigned NUM_LOCATES = 2,
    parameter logic [NUM_LOCATES-1:0][15:0] LOCATES = (16*NUM_LOCATES)'({LOCATE_1, LOCATE_0})
) (
    input  logic         clk, rst_n,
    input  body_t        body_i,
    input  logic [31:0]  seq_i,
    input  logic         tainted_i, valid_i,
    output logic         ready_o,
    output logic [255:0] tick_o,
    output logic         partial_o, // tick_o is a snapshot without two valid sides
    output logic         valid_o,
    input  logic         ready_i,
    output logic [4:0]   errors_o,
    output logic [NUM_LOCATES-1:0] halted_o,
    output logic [31:0]  ignored_o, skipped_o
);
    localparam int unsigned N = 1 << ORDER_BITS;
    typedef struct packed {
        logic [63:0] order_ref;
        logic [15:0] locate;
        logic        ask;
        logic [31:0] px, qty;
    } order_t;
    typedef struct packed {
        logic        valid, snapshot, trade, ask;
        logic        action, resume_trading;
        logic [15:0] locate;
        logic [47:0] ts;
        logic [31:0] seqno, px, qty;
    } event_t;
    typedef struct packed {
        logic [31:0] px;
        logic [31+ORDER_BITS:0] qty;
    } level_t;
    typedef struct packed {
        level_t bid, ask;
    } bbo_t;

    // Alternate CAM lookup and commit. In particular, a dependent E after
    // U always sees the new reference, even if TX stops between the two.
    order_t orders [0:N-1];
    logic [N-1:0] live_q, match_q, match, collision, free_slot, target;
    logic collision_q, pending_q, subscribed;
    logic [31:0] seq_q;
    itch_t incoming, cmd_q;
    assign incoming = unpack_itch(body_i);
    always_comb begin
        subscribed = 0;
        for (int i = 0; i < NUM_LOCATES; i++) subscribed |= incoming.locate == LOCATES[i];
    end
    assign ready_o = !pending_q;
    for (genvar i = 0; i < N; i++) begin : g_cam
        assign match[i] = live_q[i] && orders[i].order_ref == incoming.order_ref;
        assign collision[i] = live_q[i] && orders[i].order_ref == incoming.new_ref;
    end
    assign free_slot = ~live_q & (live_q + 1'b1);

    order_t prior, updated;
    event_t result;
    logic [2:0] issue_error;
    logic advance, sum_error;
    always_comb begin
        prior = '0;
        for (int i = 0; i < N; i++)
            if (match_q[i]) prior |= orders[i];
        updated = prior;
        target = match_q;
        issue_error = '0;
        result = '0;
        result.locate = cmd_q.locate;
        result.ts = cmd_q.ts;
        result.seqno = seq_q;
        result.qty = cmd_q.qty;
        result.action = cmd_q.op == "H";
        result.resume_trading = cmd_q.resume_trading;
        result.snapshot = cmd_q.op != "P" && !result.action;
        if (cmd_q.op == "A" || cmd_q.op == "F") begin
            issue_error[0] = |match_q;
            issue_error[1] = &live_q;
            target = free_slot;
            updated = {cmd_q.order_ref, cmd_q.locate, cmd_q.ask, cmd_q.px, cmd_q.qty};
        end else if (result.action) begin
            target = '0; // carry H through the tree in order, without a book write
        end else if (cmd_q.op == "P") begin
            // Non-cross trade, no displayed order reference to look up.
            target = '0;
            result.trade = 1;
            result.ask = cmd_q.ask;
            result.px = cmd_q.px;
        end else begin
            issue_error[0] = !(|match_q) || prior.locate != cmd_q.locate;
            case (cmd_q.op)
                "U": begin
                    issue_error[0] |= collision_q;
                    updated.order_ref = cmd_q.new_ref;
                    updated.qty = cmd_q.qty;
                    updated.px = cmd_q.px;
                end
                "D": updated.qty = 0;
                "E", "C", "X": begin
                    issue_error[2] = !issue_error[0] && cmd_q.qty > prior.qty;
                    updated.qty = prior.qty - cmd_q.qty;
                    result.trade = cmd_q.printable;
                    result.ask = !prior.ask;
                    result.px = cmd_q.op == "C" ? cmd_q.px : prior.px;
                end
                default: issue_error[0] = 1;
            endcase
        end
        result.valid = pending_q && !cmd_q.bad && !cmd_q.skip &&
                       issue_error == 0 && errors_o == 0 && !sum_error;
    end

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            live_q <= 0;
            pending_q <= 0;
            errors_o <= 0;
            ignored_o <= 0;
            skipped_o <= 0;
        end else begin
            if (valid_i && ready_o) begin
                if (tainted_i || incoming.bad) begin
                    errors_o[4] <= 1;
                end else if (incoming.skip || !subscribed) begin
                    ignored_o <= ignored_o + 1'b1;
                    if (incoming.skip) skipped_o <= skipped_o + 1'b1;
                end else if (errors_o == 0) begin
                    cmd_q <= incoming;
                    seq_q <= seq_i;
                    match_q <= match;
                    collision_q <= |collision;
                    pending_q <= 1;
                end
            end
            if (advance && pending_q) begin
                pending_q <= 0;
                errors_o[2:0] <= errors_o[2:0] | issue_error;
                for (int i = 0; i < N; i++) begin
                    if (result.valid && target[i]) begin
                        live_q[i] <= updated.qty != 0;
                        orders[i] <= updated;
                    end
                end
            end
            if (sum_error) errors_o[3] <= 1;
        end
    end

    // Each node is the exact best price AND the total shares at that price
    // over its subtree. Zero means no quote. Carry all possible quantity bits.
    function automatic level_t combine(input level_t a, b, input logic ask);
        if (a.px == b.px) return {a.px, a.qty + b.qty};
        if (a.px == 0) return b;
        if (b.px == 0) return a;
        return (ask ? a.px < b.px : a.px > b.px) ? a : b;
    endfunction

    event_t events [0:ORDER_BITS];
    bbo_t tree [0:ORDER_BITS][0:N-1];
    for (genvar i = 0; i < N; i++) begin : g_leaf
        level_t leaf;
        assign leaf = {orders[i].px, {ORDER_BITS{1'b0}}, orders[i].qty};
        wire present = live_q[i] && orders[i].locate == events[0].locate;
        assign tree[0][i].bid = present && !orders[i].ask ? leaf : '0;
        assign tree[0][i].ask = present &&  orders[i].ask ? leaf : '0;
    end
    for (genvar d = 1; d <= ORDER_BITS; d++) begin : g_depth
        for (genvar i = 0; i < (N >> d); i++) begin : g_node
            always_ff @(posedge clk) begin
                if (advance) begin
                    tree[d][i].bid <= combine(tree[d-1][2*i].bid, tree[d-1][2*i+1].bid, 0);
                    tree[d][i].ask <= combine(tree[d-1][2*i].ask, tree[d-1][2*i+1].ask, 1);
                end
            end
        end
    end

    event_t last;
    bbo_t best;
    logic trade_sent_q, show_trade;
    assign last = events[ORDER_BITS];
    assign best = tree[ORDER_BITS][0];
    assign sum_error = last.valid && last.snapshot &&
                       (|best.bid.qty[31+ORDER_BITS:32] || |best.ask.qty[31+ORDER_BITS:32]);
    // A late arithmetic fault masks this event and everything behind it.
    // Earlier, already-validated events may drain on a CAM/input fault.
    assign valid_o = last.valid && !last.action && !sum_error && !errors_o[3];
    assign show_trade = last.trade && !trade_sent_q;
    assign advance = !valid_o || (ready_i && !(show_trade && last.snapshot));
    assign partial_o = !show_trade && (best.bid.px == 0 || best.ask.px <= best.bid.px);
    assign tick_o = show_trade ?
        {32'd0, last.qty, 32'd0, last.px, 7'h18, last.ask, MSG_TRADE,
         last.locate, last.seqno, 16'd0, last.ts} :
        {best.ask.qty[31:0], best.bid.qty[31:0], best.ask.px, best.bid.px,
         8'h30, MSG_BOOK_SNAPSHOT_L1, last.locate, last.seqno, 16'd0, last.ts};

    // Nasdaq §1.2.2: absent from the opening spin means halted. Apply H
    // in order with the snapshots, so a later T cannot enable an earlier
    // halted tick that is still in the tree. Only an explicit T reopens.
    always_ff @(posedge clk) begin
        if (!rst_n) halted_o <= '1;
        else if (last.valid && last.action && !errors_o[3]) begin
            for (int i = 0; i < NUM_LOCATES; i++)
                if (last.locate == LOCATES[i]) halted_o[i] <= !last.resume_trading;
        end
    end

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            trade_sent_q <= 0;
            for (int d = 0; d <= ORDER_BITS; d++) events[d] <= '0;
        end else if (advance) begin
            trade_sent_q <= 0;
            events[0] <= result;
            for (int d = 1; d <= ORDER_BITS; d++) events[d] <= events[d-1];
        end else if (valid_o && ready_i) begin
            trade_sent_q <= 1; // hold the tree for the snapshot following E/printable C
        end
    end
endmodule
