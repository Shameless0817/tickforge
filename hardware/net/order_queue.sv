// Post-guard elastic queue. The serializer grants one launch when idle or
// accepting its previous tlast. Until that grant the queue owns the order.
module order_queue
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned ADDR_BITS = 6,
    parameter bit TRACK_RESERVATIONS = 0,
    parameter int unsigned LANES = 1
) (
    input  logic         clk, rst_n, stop_i,
    input  logic [LANES-1:0] lane_stop_i,
    input  logic [255:0] order_i,
    input  logic         valid_i,
    output logic         ready_o,
    output logic [255:0] launch_data_o,
    output logic         launch_o,
    input  logic         launch_ready_i,
    // In reservation mode the invalidated head remains on launch_data_o
    // until the last leg's local ORDER_DONE has been snooped.
    output logic         retire_valid_o,
    input  logic         retire_ready_i,
    output logic         pressure_o,
    output logic [31:0]  high_water_o, no_action_o, throttled_o, voided_o
);
    localparam int unsigned DEPTH = 1 << ADDR_BITS;
    typedef logic [ADDR_BITS:0] count_t;
    logic [255:0] mem [0:DEPTH-1];
    logic [DEPTH-1:0] live_q;
    logic [LANES-1:0] owners [0:DEPTH-1], owner;
    logic stopped, stopped_while_held_q, block_bypass;
    logic [ADDR_BITS-1:0] rd_q, wr_q;
    count_t used_q, used_next;
    logic empty, full, no_action, void_input, void_head, offer, push, pop;
    logic pressure_check_q;
    assign empty = used_q == 0;
    assign full = used_q == count_t'(DEPTH);
    // Reserve one credit for the order already in the registered guard
    // and one for a cancel following an extended MAC stall (depth >= 4).
    // V1 connects this to its kill input. V2 uses it before admission only.
    assign pressure_o = used_q >= count_t'(DEPTH - 2);
    assign no_action = order_action(order_i) == ACT_NO_ACTION;
    for (genvar i = 0; i < LANES; i++) begin : g_owner
        assign owner[i] = order_symbol(order_i) == 16'(i+1);
    end
    assign stopped = stop_i || |(lane_stop_i & owner) || stopped_while_held_q;
    assign block_bypass = stopped && order_action(order_i) != ACT_CANCEL_ALL;
    // V1 has no open-lot state. V2 must enqueue even a stopped guard beat
    // as a tombstone; otherwise two simultaneous voids could lose a DONE.
    assign void_input = !TRACK_RESERVATIONS && valid_i && !no_action && block_bypass;
    assign void_head = !empty && (!live_q[rd_q] || stop_i || |(owners[rd_q] & lane_stop_i)) &&
                       order_action(mem[rd_q]) != ACT_CANCEL_ALL;
    assign offer = valid_i && !no_action && !void_input;
    assign launch_data_o = empty ? order_i : mem[rd_q];
    // A stop vetoes the launch in the same cycle. The reservation goes back one
    // cycle later, from the registered mark: a stop is derived from the guard's
    // own state, and returning it at once would loop through the arbiter and
    // back into the guard within one clock.
    wire dead_head = !empty && !live_q[rd_q] && order_action(mem[rd_q]) != ACT_CANCEL_ALL;
    assign retire_valid_o = TRACK_RESERVATIONS && dead_head;
    assign launch_o = launch_ready_i && (empty ? offer && !block_bypass : !void_head);
    assign pop = !empty && (void_head ? (!TRACK_RESERVATIONS || retire_ready_i) : launch_ready_i);
    // For the same reason a full tracked queue does not accept on the edge it pops.
    assign ready_o = !offer || !full || (!TRACK_RESERVATIONS && pop);
    assign push = offer && ready_o && !(empty && launch_o);
    assign used_next = used_q + count_t'(push) - count_t'(pop);

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            used_q <= 0;
            wr_q <= 0;
            rd_q <= 0;
            live_q <= 0;
            high_water_o <= 0;
            no_action_o <= 0;
            throttled_o <= 0;
            voided_o <= 0;
            pressure_check_q <= 0;
            stopped_while_held_q <= 0;
        end else begin
            stopped_while_held_q <= TRACK_RESERVATIONS && valid_i && !ready_o && stopped;
            used_q <= used_next;
            if (32'(used_next) > high_water_o) high_water_o <= 32'(used_next);
            if (push) begin
                mem[wr_q] <= order_i;
                owners[wr_q] <= owner;
                wr_q <= wr_q + 1'b1;
            end
            if (pop) rd_q <= rd_q + 1'b1;
            // A short halt must not release stale approved quotes on resume.
            // CANCEL_ALL stays deliverable irrespective of the validity mask.
            for (int i = 0; i < DEPTH; i++)
                if (stop_i || |(owners[i] & lane_stop_i)) live_q[i] <= 0;
            if (push) live_q[wr_q] <= !stopped;
            voided_o <= voided_o + 32'(void_input) + 32'(void_head && pop);
            // Only v1 can have a pressure-killed guard output.
            if (!valid_i || ready_o) pressure_check_q <= !TRACK_RESERVATIONS && pressure_o && !stop_i;
            if (valid_i && no_action) begin
                no_action_o <= no_action_o + 1'b1;
                if (pressure_check_q && order_i[120+RISK_BIT_KILL_SWITCH])
                    throttled_o <= throttled_o + 1'b1;
            end
        end
    end
endmodule
