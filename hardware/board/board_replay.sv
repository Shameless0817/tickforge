// All data remains inside the kernel. RAMs have independent synchronous
// write/read ports. Never reset the RAM contents: only published counts.
module board_replay
    import tf_board_config::*;
    import net_pkg::*;
(
    input  logic clk, reset, start, stop, push,
    input  logic [159:0] row_i,
    input  logic [255:0] report_i,
    input  logic has_report_i,
    input  logic [12:0] rows, reports,
    input  logic [63:0] start_ns,
    input  logic [31:0] step_q16, iterations, want_crc, want_sum, want_beats,
    input  logic [10:0] cap_addr,
    output logic [127:0] cap_data,
    output logic [99:0][31:0] snapshot,
    output logic busy, done, held, stopping,
    output logic [31:0] flags, captured, passes, failures, first_bad, actual_crc, actual_sum
);
    typedef enum logic [3:0] {IDLE, ARM, ISSUE, PIPE1, PIPE2, PIPE3, SEAL,
                              FETCH, LOAD, HASH, CHECK, FINISHED} phase_t;
    phase_t phase;
    assign busy = phase != IDLE && phase != FINISHED;
    assign done = phase == FINISHED;
    wire clear = reset || phase == ARM;

    // Rows 0..3 drive the registered DUT clock and ITCH select in reset.
    // Execution reports are compacted on upload with their earliest release
    // row. The execution head advances ONLY on acceptance, independently
    // of the fixed-rate RX row address.
    (* ram_style = "block" *) logic [159:0] stimulus [0:4095];
    (* ram_style = "block" *) logic [267:0] execution [0:4095];
    (* ram_style = "block" *) logic [127:0] capture [0:2047];
    logic [267:0] prefetched_q;
    // Fabric flip-flops, as at a real port: absorbed into the block RAM, its slow
    // output would sit in front of the network top's arbiter.
    (* keep = "true" *) logic [255:0] report_q;
    logic [12:0] offered_q;
    logic exec_valid;
    logic [11:0] issue_row, ram_row, port_row;
    logic [79:0] timer;
    logic [63:0] ram_time, port_time;
    logic [159:0] ram_q, port_q;
    logic ram_valid, active_q, wrap_q, net_ready;
    wire net_rst_n = active_q;
    assign held = !net_rst_n;
    wire exec_fire = exec_valid && net_ready;
    // Look ahead to the next RX row, so even VALID is a flop at the
    // boundary. The decision to replace a live offer requires a handshake.
    wire slot_free = !exec_valid || net_ready;
    wire due = ram_valid && ram_row >= 4 && offered_q < reports && prefetched_q[267:256] <= ram_row;
    wire promote = slot_free && due;
    wire [80:0] time_next = {1'b0, timer} + 81'(step_q16);
    wire last_issue = {1'b0, issue_row} + 13'd1 == rows;

    always_ff @(posedge clk) begin
        if (push) begin
            stimulus[rows[11:0]] <= row_i;
            if (has_report_i) execution[reports[11:0]] <= {rows[11:0], report_i};
        end
        if (phase == ARM || promote)
            prefetched_q <= execution[phase == ARM ? 12'd0 : offered_q[11:0]+12'd1];
        if (promote) report_q <= prefetched_q[255:0];
        if (phase == ISSUE) ram_q <= stimulus[issue_row];
        if (ram_valid) begin
            port_q <= ram_q;
            port_row <= ram_row;
            port_time <= ram_time;
        end else begin
            port_q[136] <= 0;
            port_q[147] <= 0;
            port_q[150] <= 0;
        end
        if (clear) begin
            offered_q <= 0;
            exec_valid <= 0;
            issue_row <= 0;
            timer <= {start_ns, 16'd0};
            wrap_q <= 0;
            ram_valid <= 0;
            active_q <= 0;
        end else begin
            if (!ram_valid || slot_free) exec_valid <= due;
            if (promote) offered_q <= offered_q + 1'b1;
            ram_valid <= phase == ISSUE;
            active_q <= ram_valid && ram_row >= 4;
            if (phase == ISSUE) begin
                ram_row <= issue_row;
                ram_time <= timer[79:16];
                issue_row <= issue_row + 1'b1;
                timer <= time_next[79:0];
                if (!last_issue && time_next[80]) wrap_q <= 1;
            end
        end
    end

    // Only registered stimulus, scheduled report and local time reach the
    // routed top. Its ordinary statistics terminate in a bank of flops.
    wire [1:0] rx_valid = {port_q[147], port_q[136]};
    wire [1:0] rx_last = {port_q[148], port_q[137]};
    wire [1:0] rx_user = {port_q[149], port_q[138]};
    wire tx_ready = port_q[150];
    logic [63:0] tx_data;
    logic [7:0] tx_keep;
    logic tx_valid, tx_last, tx_user;
    rx_stats_t a, b;
    logic [63:0] expected, missing;
    logic [31:0] accepted, duplicates, gaps, heartbeats, ends, after_end;
    logic [31:0] ignored, skipped, md_drop, exec_ignore, refused, pressure, coalesced;
    logic [31:0] hwm, noop, voided, local_done, frames, rejects;
    logic gap, ended, time_fault, strategy_fault, warn_a, warn_b;
    logic [4:0] book;
    logic [3:0] halted, loss, hw_gap, stale, fault, fatal;
    logic signed [31:0] pos [4];
    logic [31:0] buy [4], sell [4], mid [4], seqno [4], debt [4];
    logic signed [63:0] pnl [4];
    logic [63:0] md_time [4];
    logic [255:0] unused_snoop, unused_checked, unused_launch;
    logic [2:0] source_id;
    logic checked_valid, unused_ready, unused_auto, unused_launch_fire;
    logic unused_strategy_fire, unused_book_fault;
    logic [3:0] unused_invalidating;

    tickforge_net_top_v2 #(
        .NUM_INSTRUMENTS(NUM_INSTRUMENTS), .MAX_ORDER_QTY(MAX_ORDER_QTY),
        .MAX_NET_POS(MAX_NET_POS), .PRICE_COLLAR_TICKS(PRICE_COLLAR_TICKS),
        .MAX_ORDERS_PER_WINDOW(MAX_ORDERS_PER_WINDOW), .RATE_WINDOW_NS(RATE_WINDOW_NS),
        .LOSS_LIMIT_TICKS(LOSS_LIMIT_TICKS), .STALE_NS(STALE_NS)
    ) dut (
        .clk, .rst_n(net_rst_n), .kill_switch_i(port_q[151]), .itch_i(port_q[153]),
        .time_synced_i(port_q[152]), .now_ns_i(port_time), .clear_loss_i(port_q[157:154]),
        .s_axis_a_tdata(port_q[63:0]), .s_axis_b_tdata(port_q[127:64]),
        .s_axis_a_tkeep(port_q[135:128]), .s_axis_b_tkeep(port_q[146:139]),
        .s_axis_a_tvalid(rx_valid[0]), .s_axis_b_tvalid(rx_valid[1]),
        .s_axis_a_tlast(rx_last[0]), .s_axis_b_tlast(rx_last[1]),
        .s_axis_a_tuser(rx_user[0]), .s_axis_b_tuser(rx_user[1]),
        .s_axis_exec_tdata(report_q), .s_axis_exec_tvalid(exec_valid), .s_axis_exec_tready(net_ready),
        .m_axis_tx_tvalid(tx_valid), .m_axis_tx_tready(tx_ready), .m_axis_tx_tdata(tx_data),
        .m_axis_tx_tkeep(tx_keep), .m_axis_tx_tlast(tx_last), .m_axis_tx_tuser(tx_user),
        .rx_a_o(a), .rx_b_o(b), .line_a_warning_o(warn_a), .line_b_warning_o(warn_b),
        .gap_o(gap), .ended_o(ended), .time_fault_o(time_fault), .strategy_fault_o(strategy_fault),
        .expected_o(expected), .missing_o(missing), .accepted_o(accepted), .duplicates_o(duplicates),
        .gaps_o(gaps), .heartbeats_o(heartbeats), .ends_o(ends), .after_end_o(after_end),
        .ignored_o(ignored), .skipped_o(skipped), .md_dropped_o(md_drop), .exec_ignored_o(exec_ignore),
        .refused_o(refused), .pressure_refused_o(pressure), .coalesced_o(coalesced),
        .order_high_water_o(hwm), .no_action_o(noop), .voided_o(voided), .local_done_o(local_done),
        .tx_frames_o(frames), .book_errors_o(book), .trading_halted_o(halted),
        .hw_net_pos_o(pos), .hw_open_buy_o(buy), .hw_open_sell_o(sell), .hw_ref_mid_o(mid),
        .hw_last_md_seq_o(seqno), .hw_pnl_o(pnl), .hw_last_md_ns_o(md_time),
        .hw_cancel_pending_o(debt), .hw_loss_latched_o(loss), .hw_gap_o(hw_gap),
        .hw_stale_o(stale), .hw_feed_fault_o(fault), .hw_fatal_o(fatal), .risk_reject_cnt_o(rejects),
        .snoop_data_o(unused_snoop), .checked_data_o(unused_checked), .launch_data_o(unused_launch),
        .snoop_source_o(source_id), .checked_valid_o(checked_valid), .checked_ready_o(unused_ready),
        .checked_auto_o(unused_auto), .launch_o(unused_launch_fire),
        .audit_strategy_fire_o(unused_strategy_fire), .audit_book_fault_o(unused_book_fault),
        .audit_invalidating_o(unused_invalidating)
    );

    logic write_beat, bad_probe, incomplete, cap_overflow, undrained;
    // Demand a quiet suffix longer than the A/B hole timer. Otherwise a
    // row stream could end just after tlast, before its first order exists.
    logic [9:0] quiet_q;
    always_ff @(posedge clk) begin
        if (clear) quiet_q <= 0;
        else if (active_q) begin
            if (|rx_valid || exec_valid || tx_valid || !tx_ready || checked_valid ||
                |source_id || port_q[151] || !port_q[152] || |port_q[157:154])
                quiet_q <= 0;
            else if (quiet_q < 544) quiet_q <= quiet_q + 1'b1;
        end
    end
    logic [127:0] record;
    logic [223:0] latency;
    logic [287:0] exec_fold;
    logic [31:0] exec_count;
    board_monitor monitor (
        .clk, .clear, .active(active_q), .row(port_row), .mark(port_q[159:158]),
        .rx_valid, .rx_last, .rx_user,
        .tx_fire(tx_valid && tx_ready), .tx_last, .tx_user, .tx_keep, .tx_data,
        .exec_fire, .exec_data(report_q), .write_beat, .record, .latency,
        .exec_count, .exec_fold, .bad_probe, .incomplete
    );

    logic [13:0] index_q;
    wire [10:0] read_address = busy ? index_q[12:2] : cap_addr;
    always_ff @(posedge clk) begin
        cap_data <= capture[read_address];
        if (clear) begin
            captured <= 0;
            cap_overflow <= 0;
        end else if (write_beat) begin
            if (captured == 2048) cap_overflow <= 1;
            else begin
                capture[captured[10:0]] <= record;
                captured <= captured + 1'b1;
            end
        end
    end

    wire [31:0] run_errors = {22'd0, undrained, (captured != want_beats), 1'b0,
                              wrap_q, bad_probe, incomplete, (exec_count != 32'(reports)),
                              cap_overflow, 2'b00};
    // Sample post-last-edge registers at PIPE3: reset takes effect only
    // AFTER that edge. The monitor processes its last sample in parallel.
    always_ff @(posedge clk) begin
        if (phase == PIPE3) begin
            snapshot[0 +: 6] <= {a.overflow,a.malformed,a.fcs,a.filtered,a.admitted,a.received};
            snapshot[6 +: 6] <= {b.overflow,b.malformed,b.fcs,b.filtered,b.admitted,b.received};
            snapshot[12 +: 4] <= {missing, expected};
            snapshot[16 +: 6] <= {after_end, ends, heartbeats, gaps, duplicates, accepted};
            snapshot[22 +: 7] <= {coalesced, pressure, refused, exec_ignore, md_drop, skipped, ignored};
            snapshot[29 +: 9] <= {rejects,32'(warn_b),32'(warn_a),32'(book),frames,local_done,voided,noop,hwm};
            snapshot[38] <= {4'b0,fatal,fault,stale,hw_gap,loss,halted,strategy_fault,time_fault,ended,gap};
            for (int i = 0; i < 4; i++)
                snapshot[40+10*i +: 10] <= {debt[i],md_time[i],seqno[i],pnl[i],mid[i],sell[i],buy[i],pos[i]};
            undrained <= quiet_q < 544 || tx_valid || checked_valid || |source_id ||
                         |debt[0] || |debt[1] || |debt[2] || |debt[3];
        end
        if (phase == SEAL) begin
            snapshot[39] <= exec_count;
            snapshot[80 +: 7] <= latency;
            snapshot[87] <= captured;
            snapshot[88] <= 32'(reports);
            snapshot[89] <= 32'(rows);
            snapshot[90] <= run_errors;
            snapshot[91 +: 9] <= exec_fold;
        end
    end

    // Read back the capture RAM, not just the stream before its write port.
    // CRC-32/ISO-HDLC over little-endian records then snapshot; the second
    // accumulator also detects a uniform one-cycle translation of the run.
    function automatic logic [31:0] crc_byte(input logic [31:0] crc, input logic [7:0] octet);
        logic [31:0] v;
        v = crc ^ 32'(octet);
        for (int i = 0; i < 8; i++)
            v = (v >> 1) ^ (v[0] ? 32'hedb88320 : 0);
        return v;
    endfunction
    logic [31:0] crc_q, shift_q;
    logic [1:0] byte_q;
    logic final_state;
    wire mismatch = (~crc_q != want_crc) || (actual_sum != want_sum);
    always_ff @(posedge clk) begin
        if (reset) begin
            phase <= IDLE;
            flags <= 0;
            passes <= 0;
            failures <= 0;
            first_bad <= 0;
            stopping <= 0;
            actual_crc <= 0;
            actual_sum <= 0;
        end else begin
            if (stop && busy) stopping <= 1;
            case (phase)
                IDLE: if (start) phase <= ARM;
                ARM: begin
                    phase <= ISSUE;
                    actual_sum <= 0;
                    crc_q <= '1;
                end
                ISSUE: if (last_issue) phase <= PIPE1;
                PIPE1: phase <= PIPE2;
                PIPE2: phase <= PIPE3;
                PIPE3: phase <= SEAL;
                SEAL: begin
                    flags <= run_errors;
                    index_q <= 0;
                    final_state <= captured == 0;
                    phase <= FETCH;
                end
                FETCH: phase <= LOAD;
                LOAD: begin
                    shift_q <= final_state ? snapshot[index_q[6:0]] : cap_data[index_q[1:0]*32 +: 32];
                    if (!final_state && index_q[1:0] == 0)
                        actual_sum <= actual_sum + cap_data[31:0];
                    byte_q <= 0;
                    phase <= HASH;
                end
                HASH: begin
                    crc_q <= crc_byte(crc_q, shift_q[7:0]);
                    shift_q <= shift_q >> 8;
                    byte_q <= byte_q + 1'b1;
                    if (byte_q == 3) begin
                        phase <= final_state && index_q == 99 ? CHECK : FETCH;
                        if (!final_state && index_q + 14'd1 == 14'(captured << 2)) begin
                            final_state <= 1;
                            index_q <= 0;
                        end else index_q <= index_q + 1'b1;
                    end
                end
                CHECK: begin
                    actual_crc <= ~crc_q;
                    if (flags != 0 || mismatch || (iterations == 0 && passes == 32'hfffffffe)) begin
                        flags[7] <= mismatch;
                        flags[10] <= iterations == 0 && passes == 32'hfffffffe;
                        failures <= 1;
                        first_bad <= passes + 1'b1;
                        phase <= FINISHED; // freeze the first failure
                    end else begin
                        passes <= passes + 1'b1;
                        if (stop || stopping || passes + 1'b1 == iterations) phase <= FINISHED;
                        else phase <= ARM;
                    end
                end
                default: phase <= FINISHED;
            endcase
        end
    end
endmodule
