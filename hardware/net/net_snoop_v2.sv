// One unstallable guard snoop per clock. Rotate among trusted executions,
// voided reservations and market data. Market invalidations use market slots.
module net_snoop_v2
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned LANES = 4,
    parameter logic [LANES-1:0][15:0] VENUE_IDS = (16*LANES)'({16'd99,16'd77,16'd42,16'd11})
) (
    input  logic clk, rst_n, itch_i, time_fault_i, book_fault_i,
    input  logic [63:0] now_ns_i,
    input  logic gap_event_i,
    input  logic [LANES-1:0] halted_i,
    input  logic [31:0] mid_i [LANES], last_md_i [LANES],

    input  logic [255:0] md_i,
    input  logic md_valid_i, md_partial_i, // book snapshot without two valid sides
    output logic md_ready_o,
    input  logic [255:0] exec_i,
    input  logic exec_valid_i,
    output logic exec_ready_o,
    input  logic [255:0] retire_i,
    input  logic retire_valid_i,
    output logic retire_ready_o,

    output logic [LANES-1:0] invalidating_o,
    output logic [255:0] snoop_o,
    output logic [2:0] source_o,
    output logic strategy_fire_o,
    output logic [31:0] md_dropped_o, exec_ignored_o, local_done_o
);
    localparam logic [2:0] IDLE=0, EXTERNAL=1, LOCAL=2, MARKET=3, INVALIDATE=4;
    typedef logic [LANES-1:0] mask_t;
    typedef logic [15:0] symbol_t;
    typedef logic [31:0] serial_t;
    serial_t last_host [LANES], last_exec [LANES];
    mask_t seen_host, pending, previous_halt, missed_while_unlocked;
    logic previous_book_fault;

    function automatic symbol_t map_symbol(input symbol_t venue);
        symbol_t lane;
        lane = 0;
        for (int i = 0; i < LANES; i++)
            if (venue == VENUE_IDS[i]) lane = symbol_t'(i+1);
        return lane;
    endfunction

    // A Mold hole could concern any instrument. Poison every lane, even if
    // the only evidence was a heartbeat and there is no following packet.
    // The queue receives halt and book fault directly from the book. Don't
    // replicate those paths via invalidating_o: export only transient holes
    // and outstanding notifications. The snoop still sees ALL causes now.
    assign invalidating_o = pending | {LANES{gap_event_i}} |
                            (time_fault_i ? '0 : missed_while_unlocked);
    wire [LANES-1:0] notifications = invalidating_o | (halted_i & ~previous_halt) |
                                     {LANES{book_fault_i && !previous_book_fault}};
    // Repeated alarms may coalesce, but cannot starve the upper lanes.
    mask_t poison, eligible_alarm, alarm_mask_q;
    assign eligible_alarm = |(notifications & alarm_mask_q) ?
                            notifications & alarm_mask_q : notifications;
    assign poison = eligible_alarm & (~eligible_alarm + 1'b1);

    wire [15:0] md_lane = map_symbol(tick_symbol(md_i));
    wire [15:0] host_lane = map_symbol(tick_symbol(exec_i));
    wire [7:0] md_type = tick_msg_type(md_i);
    wire [7:0] host_type = tick_msg_type(exec_i);
    wire is_market = md_type == MSG_BOOK_SNAPSHOT_L1 || md_type == MSG_BOOK_DELTA || md_type == MSG_TRADE;
    wire valid_host = (host_type == MSG_FILL_REPORT || host_type == MSG_ORDER_DONE) &&
                      tick_side(exec_i) <= SIDE_ASK && tick_bid_qty(exec_i) != 0;
    wire partial_book = itch_i && md_partial_i;
    logic host_new, market_enabled;
    symbol_t poison_lane;
    always_comb begin
        host_new = 0;
        market_enabled = 0;
        poison_lane = 0;
        for (int i = 0; i < LANES; i++) begin
            serial_t step;
            step = tick_seq(exec_i) - last_host[i];
            if (host_lane == symbol_t'(i+1))
                host_new = !seen_host[i] || (step != 0 && !step[31]);
            // Don't create a spurious gap while the first ITCH side builds.
            // Losing a side of an established book *must* invalidate it.
            if (md_lane == symbol_t'(i+1))
                market_enabled = !halted_i[i] && !(partial_book && mid_i[i] == 0);
            if (poison[i]) poison_lane = symbol_t'(i+1);
        end
    end

    // The jumping data block (if any) is not its own recovery snapshot.
    wire eligible_md = market_enabled && is_market && !gap_event_i && !book_fault_i && !time_fault_i;
    wire want_md = |notifications || (md_valid_i && eligible_md);
    logic [2:0] first_q, grant;
    always_comb begin
        grant = IDLE;
        case (first_q)
            EXTERNAL: begin
                if (exec_valid_i) grant = EXTERNAL;
                else if (retire_valid_i) grant = LOCAL;
                else if (want_md) grant = MARKET;
            end
            LOCAL: begin
                if (retire_valid_i) grant = LOCAL;
                else if (want_md) grant = MARKET;
                else if (exec_valid_i) grant = EXTERNAL;
            end
            default: begin
                if (want_md) grant = MARKET;
                else if (exec_valid_i) grant = EXTERNAL;
                else if (retire_valid_i) grant = LOCAL;
            end
        endcase
    end
    assign exec_ready_o = rst_n && grant == EXTERNAL;
    assign md_ready_o = rst_n && (!eligible_md || (grant == MARKET && !(|notifications)));

    // A two-sided quote needs two distinct retirements. Keep the queue
    // head until BOTH have fired. ask_qty is an opaque local audit tag.
    logic second_leg_q;
    wire both = order_action(retire_i) == ACT_QUOTE_BOTH;
    wire ask = order_action(retire_i) == ACT_NEW_ASK || second_leg_q;
    assign retire_ready_o = rst_n && grant == LOCAL && (!both || second_leg_q);
    // Next serial for every requester, worked out beside the arbitration. The grant
    // then only selects one: adding after it was the slowest path into the guard.
    symbol_t lane, retire_lane;
    serial_t next_md [LANES], next_exec [LANES];
    serial_t md_serial, poison_serial, host_serial, retire_serial;
    assign retire_lane = order_symbol(retire_i);
    always_comb begin
        md_serial = 0;
        poison_serial = 0;
        host_serial = 0;
        retire_serial = 0;
        for (int i = 0; i < LANES; i++) begin
            next_md[i] = last_md_i[i] + 1'b1;
            next_exec[i] = last_exec[i] + 1'b1;
            if (md_lane == symbol_t'(i+1)) md_serial |= next_md[i];
            if (poison[i]) poison_serial |= next_md[i];
            if (host_lane == symbol_t'(i+1)) host_serial |= next_exec[i];
            if (retire_lane == symbol_t'(i+1)) retire_serial |= next_exec[i];
        end
    end
    always_comb begin
        lane = 0;
        source_o = IDLE;
        snoop_o = '0;
        case (grant)
            EXTERNAL: if (valid_host && host_new) begin
                source_o = EXTERNAL;
                snoop_o = exec_i; // preserve signed total fee in ask_px
                snoop_o[95:64] = host_serial;
                lane = host_lane;
            end
            LOCAL: begin
                source_o = LOCAL;
                lane = retire_lane;
                snoop_o[63:0] = order_ts(retire_i);
                snoop_o[95:64] = retire_serial;
                snoop_o[119:112] = MSG_ORDER_DONE;
                snoop_o[121:120] = ask ? SIDE_ASK : SIDE_BID;
                snoop_o[159:128] = ask ? order_ask_px(retire_i) : order_bid_px(retire_i);
                snoop_o[223:192] = ask ? order_ask_qty(retire_i) : order_bid_qty(retire_i);
                snoop_o[255:224] = order_seq(retire_i);
            end
            MARKET: if (|notifications) begin
                // The locked guard has no gap pin. Its documented invalid
                // zero-price delta sets gap even on a never-seeded lane.
                source_o = INVALIDATE;
                lane = poison_lane;
                snoop_o[119:112] = MSG_BOOK_DELTA;
                snoop_o[63:0] = now_ns_i;
                snoop_o[95:64] = poison_serial;
            end else begin
                source_o = MARKET;
                lane = md_lane;
                snoop_o = md_i;
                snoop_o[95:64] = md_serial;
            end
            default: ;
        endcase
        snoop_o[111:96] = lane;
    end
    assign strategy_fire_o = (source_o == MARKET && !partial_book) ||
                             (source_o == EXTERNAL && host_type == MSG_FILL_REPORT);

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            first_q <= EXTERNAL;
            pending <= 0;
            alarm_mask_q <= '1;
            missed_while_unlocked <= 0;
            previous_book_fault <= 0;
            previous_halt <= '1;
            second_leg_q <= 0;
            seen_host <= 0;
            for (int i = 0; i < LANES; i++) last_exec[i] <= 0;
            md_dropped_o <= 0;
            exec_ignored_o <= 0;
            local_done_o <= 0;
        end else begin
            previous_book_fault <= book_fault_i;
            previous_halt <= halted_i;
            pending <= notifications & ~(grant == MARKET ? poison : '0);
            if (!(|notifications)) alarm_mask_q <= '1;
            else if (grant == MARKET) alarm_mask_q <= ~(poison | (poison - 1'b1));
            if (md_valid_i && md_ready_o && !eligible_md) md_dropped_o <= md_dropped_o + 1'b1;
            case (grant)
                EXTERNAL: begin
                    first_q <= LOCAL;
                    if (source_o == IDLE) exec_ignored_o <= exec_ignored_o + 1'b1;
                end
                LOCAL: begin
                    first_q <= MARKET;
                    second_leg_q <= both && !second_leg_q;
                    local_done_o <= local_done_o + 1'b1;
                end
                MARKET: first_q <= EXTERNAL;
                default: ;
            endcase
            for (int i = 0; i < LANES; i++) begin
                // A short clock outage may fit inside STALE_NS. Do not let
                // a later trade/delta refresh a book whose updates we lost.
                if (!time_fault_i) missed_while_unlocked[i] <= 0;
                else if (md_valid_i && is_market && md_lane == symbol_t'(i+1) && mid_i[i] != 0)
                    missed_while_unlocked[i] <= 1;
                if (lane == symbol_t'(i+1) && source_o == EXTERNAL) begin
                    seen_host[i] <= 1;
                    last_host[i] <= tick_seq(exec_i);
                end
                if (lane == symbol_t'(i+1) && (source_o == EXTERNAL || source_o == LOCAL))
                    last_exec[i] <= next_exec[i];
            end
        end
    end
endmodule
