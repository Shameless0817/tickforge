// The two RX FIFOs are the reorder storage. No extra stage on the normal
// path: compare the sequence and original last-beat timestamp in parallel.
module line_merge
    import net_pkg::*;
#(
    parameter logic [63:0] FIRST_SEQ = 64'd1,
    parameter int unsigned GAP_WAIT_CYCLES = 512
) (
    input  logic         clk, rst_n,
    input  line_item_t   a_i, b_i,
    input  logic         a_valid_i, b_valid_i,
    output logic         a_ready_o, b_ready_o,
    output body_t        body_o,
    output logic [31:0]  seq_o,
    output logic         tainted_o, valid_o,
    input  logic         ready_i,
    output logic [63:0]  expected_o, missing_o,
    output logic [31:0]  accepted_o, duplicates_o, gaps_o, heartbeats_o, ends_o, after_end_o,
    output logic         gap_o, ended_o, fault_o,
    output logic         new_gap_o  // high for the one cycle in which gaps_o has just grown
);
    logic [63:0] jump_q;
    logic a_beyond, b_beyond;
    logic [63:0] next_a, next_b;
    kind_t kind;
    localparam int WAIT_BITS = GAP_WAIT_CYCLES == 0 ? 1 : $clog2(GAP_WAIT_CYCLES + 1);
    logic [WAIT_BITS-1:0] waited_q;
    logic choose_a, advance, take, stale, ahead;
    logic a_ahead, b_ahead, recover_a, recover_b, expired, hold_gap;
    assign a_beyond = a_i.seqno > expected_o;
    assign b_beyond = b_i.seqno > expected_o;
    assign a_ahead = a_valid_i && a_beyond;
    assign b_ahead = b_valid_i && b_beyond;
    assign recover_a = a_valid_i && a_i.seqno == expected_o && a_i.kind != HEARTBEAT;
    assign recover_b = b_valid_i && b_i.seqno == expected_o && b_i.kind != HEARTBEAT;
    assign expired = waited_q == WAIT_BITS'(GAP_WAIT_CYCLES);

    always_comb begin
        choose_a = a_valid_i && (!b_valid_i || a_i.arrival <= b_i.arrival);
        hold_gap = 0;
        if (!ended_o && a_ahead && b_ahead) begin
            // Neither monotonically ordered line can still supply the hole.
            if (a_i.seqno != b_i.seqno) choose_a = a_i.seqno < b_i.seqno;
        end else if (!ended_o && (a_ahead || b_ahead)) begin
            // A missing item visible on the deadline wins. Until then, pop
            // older duplicates/heartbeats on the other line to expose it.
            if (!expired || recover_a || recover_b) begin
                choose_a = b_ahead;
                hold_gap = !(a_valid_i && b_valid_i);
            end else begin
                choose_a = a_ahead;
            end
        end
    end

    assign kind = choose_a ? a_i.kind : b_i.kind;
    assign advance = !valid_o || ready_i;
    assign take = advance && (a_valid_i || b_valid_i) && !hold_gap;
    assign a_ready_o = take && choose_a;
    assign b_ready_o = take && !choose_a;
    // Compare both lines in parallel with the arrival times and select one-bit
    // results. Plain unsigned order, not a signed half-range rule.
    assign stale = choose_a ? a_i.seqno < expected_o : b_i.seqno < expected_o;
    assign ahead = choose_a ? a_beyond : b_beyond;
    assign next_a = a_i.seqno + 64'(a_i.kind == DATA);
    assign next_b = b_i.seqno + 64'(b_i.kind == DATA);

    // Age the hole, not a particular packet. Duplicates never restart the
    // deadline. A blocked output still ages it, but cannot be overwritten.
    always_ff @(posedge clk) begin
        if (!rst_n || ended_o || !(a_ahead || b_ahead) ||
            (take && !stale && (ahead || kind != HEARTBEAT)))
            waited_q <= 0;
        else if (!expired)
            waited_q <= waited_q + 1'b1;
    end

    // The size of a gap is telemetry, added one cycle after the gap is declared.
    // The flag itself is not: the v2 arbiter cancels every lane on it. A register here
    // replaces a 32-bit compare of two counts at the head of the path into the guard.
    always_ff @(posedge clk) begin
        jump_q <= (choose_a ? a_i.seqno : b_i.seqno) - expected_o;
        new_gap_o <= rst_n && take && !ended_o && ahead;
        if (!rst_n) missing_o <= 0;
        else if (new_gap_o) missing_o <= missing_o + jump_q;
    end

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            expected_o   <= FIRST_SEQ;
            accepted_o   <= 0;
            duplicates_o <= 0;
            gaps_o       <= 0;
            heartbeats_o <= 0;
            ends_o       <= 0;
            after_end_o  <= 0;
            gap_o        <= 0;
            ended_o      <= 0;
            fault_o      <= 0;
            valid_o      <= 0;
        end else if (advance) begin
            valid_o <= 0;
            if (take) begin
                // Control packets advertise the NEXT sequence, consuming none.
                if (kind == HEARTBEAT) heartbeats_o <= heartbeats_o + 1'b1;
                if (kind == END_SESSION) ends_o <= ends_o + 1'b1;
                if (stale) begin
                    if (kind == DATA) duplicates_o <= duplicates_o + 1'b1;
                end else if (ended_o) begin
                    if (kind == DATA) begin
                        after_end_o <= after_end_o + 1'b1;
                        fault_o <= 1;
                    end
                end else begin
                    if (ahead) begin
                        gap_o <= 1;
                        fault_o <= 1;
                        gaps_o <= gaps_o + 1'b1;
                    end
                    expected_o <= choose_a ? next_a : next_b;
                    if (kind == END_SESSION) ended_o <= 1;
                    if (kind == DATA) begin
                        accepted_o <= accepted_o + 1'b1;
                        valid_o <= 1;
                        seq_o <= choose_a ? a_i.seqno[31:0] : b_i.seqno[31:0];
                        body_o <= choose_a ? a_i.body : b_i.body;
                        tainted_o <= gap_o || ahead;
                    end
                end
            end
        end
    end
endmodule
