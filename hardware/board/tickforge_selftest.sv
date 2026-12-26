// XRT user-managed CU. There are no DMA, external data or interrupt pins.
module tickforge_selftest (
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 ap_clk CLK",
       X_INTERFACE_PARAMETER = "ASSOCIATED_BUSIF s_axi_control, ASSOCIATED_RESET ap_rst_n" *)
    input  logic ap_clk,
    (* X_INTERFACE_INFO = "xilinx.com:signal:reset:1.0 ap_rst_n RST",
       X_INTERFACE_PARAMETER = "POLARITY ACTIVE_LOW" *)
    input  logic ap_rst_n,
    input  logic [15:0] s_axi_control_awaddr,
    input  logic s_axi_control_awvalid,
    output logic s_axi_control_awready,
    input  logic [31:0] s_axi_control_wdata,
    input  logic [3:0] s_axi_control_wstrb,
    input  logic s_axi_control_wvalid,
    output logic s_axi_control_wready,
    output logic [1:0] s_axi_control_bresp,
    output logic s_axi_control_bvalid,
    input  logic s_axi_control_bready,
    input  logic [15:0] s_axi_control_araddr,
    input  logic s_axi_control_arvalid,
    output logic s_axi_control_arready,
    output logic [31:0] s_axi_control_rdata,
    output logic [1:0] s_axi_control_rresp,
    output logic s_axi_control_rvalid,
    input  logic s_axi_control_rready,
    /* verilator lint_off UNUSEDSIGNAL */
    input  logic [2:0] s_axi_control_awprot, s_axi_control_arprot
    /* verilator lint_on UNUSEDSIGNAL */
);
    localparam logic [1:0] OK = 0, SLVERR = 2, DECERR = 3;
    logic have_aw, have_w, read_pending;
    logic [15:0] wa, ra;
    logic [31:0] wd, mask;
    logic [3:0] strobe;
    wire write = have_aw && have_w;
    logic [1:0] response, rd_response;
    logic [31:0] rd_value;
    assign s_axi_control_awready = ap_rst_n && !have_aw && !s_axi_control_bvalid;
    assign s_axi_control_wready = ap_rst_n && !have_w && !s_axi_control_bvalid;
    assign s_axi_control_arready = ap_rst_n && !read_pending && !s_axi_control_rvalid;
    for (genvar i = 0; i < 4; i++) begin : g_mask
        assign mask[8*i +: 8] = {8{strobe[i]}};
    end

    // Independent one-deep AW and W slots. Exactly one side effect per
    // matched pair. Both responses are registered and stable during stalls.
    always_ff @(posedge ap_clk) begin
        if (!ap_rst_n) begin
            have_aw <= 0;
            have_w <= 0;
            read_pending <= 0;
            s_axi_control_bvalid <= 0;
            s_axi_control_rvalid <= 0;
        end else begin
            if (s_axi_control_awvalid && s_axi_control_awready) begin
                wa <= s_axi_control_awaddr;
                have_aw <= 1;
            end
            if (s_axi_control_wvalid && s_axi_control_wready) begin
                wd <= s_axi_control_wdata;
                strobe <= s_axi_control_wstrb;
                have_w <= 1;
            end
            if (write) begin
                have_aw <= 0;
                have_w <= 0;
                s_axi_control_bresp <= response;
                s_axi_control_bvalid <= 1;
            end else if (s_axi_control_bready) s_axi_control_bvalid <= 0;
            read_pending <= s_axi_control_arready && s_axi_control_arvalid;
            if (s_axi_control_arready && s_axi_control_arvalid) ra <= s_axi_control_araddr;
            if (read_pending) begin
                s_axi_control_rdata <= rd_value;
                s_axi_control_rresp <= rd_response;
                s_axi_control_rvalid <= 1;
            end else if (s_axi_control_rready) s_axi_control_rvalid <= 0;
        end
    end

    logic [13:0][31:0] stage;
    logic [13:0][3:0] filled;
    logic [12:0] rows, reports;
    logic mode;
    logic [1:0] load_errors;
    logic [63:0] start_ns;
    logic [31:0] step_q16, iterations, want_crc, want_sum, want_beats;
    logic [10:0] cap_addr;
    logic [127:0] cap_data;
    logic [99:0][31:0] snapshot;
    logic busy, done, held, stopping;
    logic [31:0] flags, captured, passes, failures, first_bad, actual_crc, actual_sum;
    (* KEEP = "TRUE" *) logic [63:0] tf_clock_counter;
    logic [31:0] high_snapshot;
    always_ff @(posedge ap_clk) begin
        if (!ap_rst_n) tf_clock_counter <= 0;
        else tf_clock_counter <= tf_clock_counter + 1'b1;
        if (read_pending && ra == 16'h004c) high_snapshot <= tf_clock_counter[63:32];
    end

    wire stage_word = wa >= 16'h0080 && wa <= 16'h00b4;
    wire bad_row = !(&filled) || (rows != 0 && mode != stage[5][3]) ||
                   |(stage[4] & 32'hf800f800) || |stage[5][31:11] ||
                   (rows < 4 && (stage[4][8] || stage[4][24] || |stage[5][10:8]));
    always_comb begin
        response = OK;
        if (wa[1:0] != 0) response = DECERR;
        else if (wa == 16'h0010) begin
            if (strobe != 15 || !(wd == 1 || wd == 2 || wd == 4)) response = SLVERR;
            if (wd == 1 && (busy || done || |load_errors || rows < 5 || |filled ||
                           step_q16 == 0 || want_beats > 2048)) response = SLVERR;
        end else if (wa == 16'h00c0) begin
            if (strobe != 15 || !done || wd >= captured) response = SLVERR;
        end else if (wa == 16'h00b8) begin
            if (busy || done || strobe != 15 || wd != 1 || bad_row || rows == 4096) response = SLVERR;
        end else if (stage_word || (wa >= 16'h0018 && wa <= 16'h0030)) begin
            if (busy || done) response = SLVERR;
        end else response = DECERR;
    end
    wire commit = write && response == OK;
    wire command = commit && wa == 16'h0010;
    wire reset = !ap_rst_n || (command && wd == 4);
    wire push = commit && wa == 16'h00b8;
    function automatic logic [31:0] merge(input logic [31:0] old);
        return (old & ~mask) | (wd & mask);
    endfunction
    always_ff @(posedge ap_clk) begin
        if (reset) begin
            rows <= 0;
            reports <= 0;
            filled <= 0;
            mode <= 0;
            load_errors <= 0;
            start_ns <= 0;
            step_q16 <= 0;
            iterations <= 1;
            want_crc <= 0;
            want_sum <= 0;
            want_beats <= 0;
            cap_addr <= 0;
        end else if (commit) begin
            if (stage_word) begin
                stage[wa[5:2]] <= merge(stage[wa[5:2]]);
                filled[wa[5:2]] <= filled[wa[5:2]] | strobe;
            end
            case (wa)
                16'h0018: start_ns[31:0] <= merge(start_ns[31:0]);
                16'h001c: start_ns[63:32] <= merge(start_ns[63:32]);
                16'h0020: step_q16 <= merge(step_q16);
                16'h0024: iterations <= merge(iterations);
                16'h0028: want_crc <= merge(want_crc);
                16'h002c: want_sum <= merge(want_sum);
                16'h0030: want_beats <= merge(want_beats);
                16'h00b8: begin
                    filled <= 0;
                    rows <= rows + 1'b1;
                    mode <= stage[5][3];
                    if (stage[5][8]) reports <= reports + 1'b1;
                end
                16'h00c0: cap_addr <= wd[10:0];
                default: ;
            endcase
        end else if (write && wa == 16'h00b8 && !busy && !done) begin
            if (rows == 4096) load_errors[0] <= 1;
            else load_errors[1] <= 1;
        end
    end

    board_replay replay (
        .clk(ap_clk), .reset, .start(command && wd == 1), .stop(command && wd == 2), .push,
        .row_i({stage[5][10:9],stage[5][7:0],stage[4][26:16],stage[4][10:0],stage[3:0]}),
        .report_i(stage[13:6]), .has_report_i(stage[5][8]),
        .rows, .reports, .start_ns, .step_q16, .iterations,
        .want_crc, .want_sum, .want_beats, .cap_addr, .cap_data, .snapshot,
        .busy, .done, .held, .stopping, .flags, .captured, .passes, .failures, .first_bad,
        .actual_crc, .actual_sum
    );

    always_comb begin
        rd_value = 0;
        rd_response = OK;
        if (ra[1:0] != 0) rd_response = DECERR;
        else if (ra >= 16'h0100 && ra < 16'h0290) begin
            if (!done) rd_response = SLVERR;
            else rd_value = snapshot[7'((ra-16'h100) >> 2)];
        end else if (ra >= 16'h00c4 && ra <= 16'h00d0) begin
            if (!done || 32'(cap_addr) >= captured) rd_response = SLVERR;
            else rd_value = cap_data[(ra-16'h00c4)*8 +: 32];
        end else if (ra >= 16'h0060 && ra <= 16'h007c)
            rd_value = tf_board_config::SOURCE_HASH[ra[4:2]*32 +: 32];
        else if (ra >= 16'h0080 && ra <= 16'h00b4)
            rd_value = stage[ra[5:2]];
        else case (ra)
            16'h0000: rd_value = 32'h54465354;
            16'h0004: rd_value = 32'h00010000;
            16'h0008: rd_value = {28'd0, stopping, held, done, busy};
            16'h000c: rd_value = flags | 32'(load_errors);
            16'h0014: rd_value = 32'(rows);
            16'h0018: rd_value = start_ns[31:0];
            16'h001c: rd_value = start_ns[63:32];
            16'h0020: rd_value = step_q16;
            16'h0024: rd_value = iterations;
            16'h0028: rd_value = want_crc;
            16'h002c: rd_value = want_sum;
            16'h0030: rd_value = want_beats;
            16'h0034: rd_value = captured;
            16'h0038: rd_value = passes;
            16'h003c: rd_value = failures;
            16'h0040: rd_value = first_bad;
            16'h0044: rd_value = actual_crc;
            16'h0048: rd_value = actual_sum;
            16'h004c: rd_value = tf_clock_counter[31:0];
            16'h0050: rd_value = high_snapshot;
            16'h0054: rd_value = 32'(reports);
            16'h0058: rd_value = 4096;
            16'h005c: rd_value = 2048;
            16'h00c0: rd_value = 32'(cap_addr);
            default: rd_response = DECERR;
        endcase
    end
endmodule
