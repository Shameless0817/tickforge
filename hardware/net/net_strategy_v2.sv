// One unchanged fixed-latency, II=1 core per lane. A single snoop can
// generate at most one candidate per edge. Nothing on TX gates a snoop.
module net_strategy_v2
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned LANES = 4
) (
    input  logic clk, rst_n,
    input  logic [255:0] tick_i,
    input  logic tick_fire_i,
    input  logic pressure_i, slot_free_i, auto_due_i,
    output logic [255:0] candidate_o,
    output logic valid_o,
    input  logic ready_i,
    output logic [31:0] refused_o, pressure_refused_o, coalesced_o,
    output logic fault_o
);
    typedef logic [LANES-1:0] mask_t;
    localparam int IW = LANES == 1 ? 1 : $clog2(LANES);
    mask_t valid, accepted, mismatch;
    logic [255:0] orders [LANES], incoming;
    for (genvar i = 0; i < LANES; i++) begin : g_core
        localparam logic [15:0] LANE = 16'(i+1);
        wire select_tick = tick_fire_i && tick_symbol(tick_i) == LANE;
        logic core_ready;
        strategy_core core (
            .clk, .rst_n, .s_axis_tick_tdata(tick_i), .s_axis_tick_tvalid(select_tick),
            .s_axis_tick_tready(core_ready), .m_axis_order_tdata(orders[i]),
            .m_axis_order_tvalid(valid[i]), .m_axis_order_tready(1'b1)
        );
        assign accepted[i] = !select_tick || core_ready;
        assign mismatch[i] = valid[i] && order_symbol(orders[i]) != LANE;
    end
    always_comb begin
        incoming = 0;
        for (int i = 0; i < LANES; i++)
            if (valid[i]) incoming |= orders[i];
    end
    wire conflict = |(valid & (valid - 1'b1)) || |mismatch || !(&accepted);
    wire have = |valid && !conflict;
    wire cancel = have && order_action(incoming) == ACT_CANCEL_ALL;

    // One queued discretionary CANCEL_ALL per lane. No active order can
    // intervene between two same-lane requests while this FIFO is occupied.
    // Coalesce only those idempotent repeats, NEVER the guard's auto debt.
    logic [255:0] cancels [LANES];
    logic [IW-1:0] rd_q, wr_q;
    mask_t queued_q, dequeue;
    wire waiting = |queued_q;
    wire push = cancel && !(|(valid & queued_q));
    wire pop = waiting && ready_i;
    for (genvar i = 0; i < LANES; i++) begin : g_pop
        assign dequeue[i] = pop && order_symbol(cancels[rd_q]) == 16'(i+1);
    end

    // The locked guard accepts a noncancel iff its register is free and
    // no auto is due. Offer such candidates only on a guaranteed grant.
    // Refuse excess demand BEFORE reservation; do not pulse the kill pin.
    wire active_offer = have && !cancel && !waiting && !pressure_i && slot_free_i && !auto_due_i;
    assign valid_o = waiting || active_offer;
    assign candidate_o = waiting ? cancels[rd_q] : incoming;

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            queued_q <= 0;
            rd_q <= 0;
            wr_q <= 0;
            refused_o <= 0;
            pressure_refused_o <= 0;
            coalesced_o <= 0;
            fault_o <= 0;
        end else begin
            if (conflict || (active_offer && !ready_i)) fault_o <= 1;
            queued_q <= (queued_q & ~dequeue) | (push ? valid : '0);
            if (pop) rd_q <= rd_q == IW'(LANES-1) ? 0 : rd_q + 1'b1;
            if (push) begin
                cancels[wr_q] <= incoming;
                wr_q <= wr_q == IW'(LANES-1) ? 0 : wr_q + 1'b1;
            end else if (cancel) coalesced_o <= coalesced_o + 1'b1;
            if (have && !cancel && !active_offer) begin
                refused_o <= refused_o + 1'b1;
                if (pressure_i) pressure_refused_o <= pressure_refused_o + 1'b1;
            end
        end
    end
endmodule
