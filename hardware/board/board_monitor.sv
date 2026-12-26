// Observe both sides on the SAME DUT edge. The stamp travels with the
// samples; neither the RAM prefetch nor the logging pipeline is timed.
module board_monitor (
    input logic clk, clear, active,
    input logic [11:0] row,
    input logic [1:0] mark, rx_valid, rx_last, rx_user,
    input logic tx_fire, tx_last, tx_user,
    input logic [7:0] tx_keep,
    input logic [63:0] tx_data,
    input logic exec_fire,
    input logic [255:0] exec_data,
    output logic write_beat,
    output logic [127:0] record,
    output logic [223:0] latency,
    output logic [31:0] exec_count,
    output logic [287:0] exec_fold,
    output logic bad_probe, incomplete
);
    logic sample_q, tx_q, report_q;
    logic [11:0] stamp_q;
    logic [1:0] mark_q, valid_q, last_q, error_q;
    logic [255:0] report_data_q;
    logic [73:0] beat_q;
    always_ff @(posedge clk) begin
        sample_q <= active && !clear;
        stamp_q <= row;
        mark_q <= mark;
        valid_q <= rx_valid;
        last_q <= rx_last;
        error_q <= rx_user;
        tx_q <= tx_fire;
        beat_q <= {tx_user, tx_last, tx_keep, tx_data};
        report_q <= exec_fire;
        report_data_q <= exec_data;
    end
    assign write_beat = sample_q && tx_q;
    assign record = {22'd0, beat_q, 20'd0, stamp_q};

    logic [1:0] in_rx;
    logic in_tx, waiting, line_b, have_last;
    logic [11:0] first_rx, last_rx;
    logic [31:0] count, min_f, max_f, sum_f, min_l, max_l, sum_l;
    wire [31:0] from_first = 32'(stamp_q) - 32'(first_rx);
    wire [31:0] from_last = 32'(stamp_q) - 32'(last_rx);
    assign latency = {sum_l,max_l,min_l,sum_f,max_f,min_f,count};
    assign incomplete = (|in_rx) || in_tx || waiting;
    wire [287:0] report_words = {20'd0, stamp_q, report_data_q};
    always_ff @(posedge clk) begin
        if (clear) begin
            in_rx <= 0;
            in_tx <= 0;
            waiting <= 0;
            have_last <= 0;
            bad_probe <= 0;
            count <= 0;
            min_f <= 0;
            max_f <= 0;
            sum_f <= 0;
            min_l <= 0;
            max_l <= 0;
            sum_l <= 0;
            exec_count <= 0;
            exec_fold <= 0;
        end else if (sample_q) begin
            if (report_q) begin
                exec_count <= exec_count + 1'b1;
                for (int i = 0; i < 9; i++)
                    exec_fold[i*32 +: 32] <= {exec_fold[i*32 +: 31], exec_fold[i*32+31]} ^
                                             report_words[i*32 +: 32];
            end
            for (int i = 0; i < 2; i++) begin
                if (valid_q[i]) in_rx[i] <= !last_q[i];
                if (mark_q[i]) begin
                    if (waiting || in_tx || tx_q || in_rx[i] || !valid_q[i] || &mark_q)
                        bad_probe <= 1;
                    first_rx <= stamp_q;
                    line_b <= i == 1;
                    waiting <= 1;
                    have_last <= 0;
                end
                if (valid_q[i] && (mark_q[i] || (waiting && !have_last && line_b == i[0]))) begin
                    if (error_q[i]) bad_probe <= 1;
                    if (last_q[i]) begin
                        have_last <= 1;
                        last_rx <= stamp_q;
                    end
                end
            end
            if (tx_q) begin
                in_tx <= !beat_q[72];
                if (!in_tx && waiting) begin
                    if (!have_last) bad_probe <= 1;
                    waiting <= 0;
                    count <= count + 1'b1;
                    if (count == 0 || from_first < min_f) min_f <= from_first;
                    if (from_first > max_f) max_f <= from_first;
                    sum_f <= sum_f + from_first;
                    if (count == 0 || from_last < min_l) min_l <= from_last;
                    if (from_last > max_l) max_l <= from_last;
                    sum_l <= sum_l + from_last;
                end
            end
        end
    end
endmodule
