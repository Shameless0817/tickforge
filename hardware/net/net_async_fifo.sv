// Optional CDC for a *stallable* stream. Common asynchronous flush, local
// synchronous release. Depth 2**ADDR_BITS (ADDR_BITS >= 2). See NET_DATAPATH
// for required Gray bus constraints; this is not in the single-clock top.
module net_async_fifo #(
    parameter int unsigned WIDTH = 64,
    parameter int unsigned ADDR_BITS = 4
) (
    input  logic             arst_n,
    input  logic             wr_clk,
    input  logic [WIDTH-1:0] s_data,
    input  logic             s_valid,
    output logic             s_ready,
    input  logic             rd_clk,
    output logic [WIDTH-1:0] m_data,
    output logic             m_valid,
    input  logic             m_ready
);
    typedef logic [ADDR_BITS:0] ptr_t;
    logic [WIDTH-1:0] mem [0:(1 << ADDR_BITS)-1];
    (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO" *) logic wr_release, wr_rst_n;
    (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO" *) logic rd_release, rd_rst_n;
    always_ff @(posedge wr_clk or negedge arst_n)
        if (!arst_n) {wr_rst_n, wr_release} <= 0;
        else {wr_rst_n, wr_release} <= {wr_release, 1'b1};
    always_ff @(posedge rd_clk or negedge arst_n)
        if (!arst_n) {rd_rst_n, rd_release} <= 0;
        else {rd_rst_n, rd_release} <= {rd_release, 1'b1};

    ptr_t wbin_q, wgray_q, rbin_q, rgray_q;
    (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO" *) ptr_t rgray_meta, rgray_sync;
    (* ASYNC_REG = "TRUE", SHREG_EXTRACT = "NO" *) ptr_t wgray_meta, wgray_sync;
    always_ff @(posedge wr_clk or negedge wr_rst_n) begin
        if (!wr_rst_n) begin
            rgray_meta <= 0;
            rgray_sync <= 0;
        end else begin
            rgray_meta <= rgray_q;
            rgray_sync <= rgray_meta;
        end
    end
    always_ff @(posedge rd_clk or negedge rd_rst_n) begin
        if (!rd_rst_n) begin
            wgray_meta <= 0;
            wgray_sync <= 0;
        end else begin
            wgray_meta <= wgray_q;
            wgray_sync <= wgray_meta;
        end
    end

    logic full_q, empty_q, empty_next;
    ptr_t wbin_next, wgray_next, rbin_next, rgray_next;
    // Mask both ports even before the first local clock at power-up. The
    // pointer machines are held in reset with full/empty asserted locally.
    assign s_ready = wr_rst_n && !full_q;
    assign m_valid = rd_rst_n && !empty_q;
    assign wbin_next = wbin_q + ptr_t'(s_valid && !full_q);
    assign rbin_next = rbin_q + ptr_t'(m_ready && !empty_q);
    assign wgray_next = wbin_next ^ (wbin_next >> 1);
    assign rgray_next = rbin_next ^ (rbin_next >> 1);
    assign empty_next = rgray_next == wgray_sync;
    always_ff @(posedge wr_clk or negedge wr_rst_n) begin
        if (!wr_rst_n) begin
            wbin_q <= 0;
            wgray_q <= 0;
            full_q <= 1; // hold off writers until the first released clock
        end else begin
            wbin_q <= wbin_next;
            wgray_q <= wgray_next;
            // One lap ahead in binary inverts the upper TWO Gray bits.
            full_q <= wgray_next == {~rgray_sync[ADDR_BITS:ADDR_BITS-1], rgray_sync[ADDR_BITS-2:0]};
        end
    end
    always_ff @(posedge rd_clk or negedge rd_rst_n) begin
        if (!rd_rst_n) begin
            rbin_q <= 0;
            rgray_q <= 0;
            empty_q <= 1;
        end else begin
            rbin_q <= rbin_next;
            rgray_q <= rgray_next;
            empty_q <= empty_next;
        end
    end

    // Independent RAM ports. A stalled read keeps the slot owned by the
    // reader; prefetch its successor only on an actual transfer.
    always_ff @(posedge wr_clk)
        if (s_valid && !full_q) mem[wbin_q[ADDR_BITS-1:0]] <= s_data;
    always_ff @(posedge rd_clk)
        if (!empty_next) m_data <= mem[rbin_next[ADDR_BITS-1:0]];
endmodule
