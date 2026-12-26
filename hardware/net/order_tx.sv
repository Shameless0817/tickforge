// Ethernet II / IPv4 / UDP / big-endian frame sequence / little-endian OrderMsg.
// Compute UDP checksum during the five header transfers, not on the order path.
module order_tx
    import net_pkg::*;
#(
    parameter logic [47:0] SRC_MAC  = 48'h020000000001,
    parameter logic [47:0] DST_MAC  = 48'h020000000002,
    parameter logic [31:0] SRC_IP   = 32'hc0000201,
    parameter logic [31:0] DST_IP   = 32'hc0000202,
    parameter logic [15:0] SRC_PORT = 16'd19000,
    parameter logic [15:0] DST_PORT = 16'd19001
) (
    input  logic         clk, rst_n,
    input  logic [255:0] s_axis_order_tdata,
    input  logic         s_axis_order_tvalid,
    output logic         s_axis_order_tready,
    output logic [63:0]  m_axis_tdata,
    output logic [7:0]   m_axis_tkeep,
    output logic         m_axis_tlast, m_axis_tuser, m_axis_tvalid,
    input  logic         m_axis_tready,
    output logic [31:0]  frames_o
);
    localparam logic [159:0] IP0 = {16'h4500, 16'd68, 16'd0, 16'h4000,
                                     8'd64, 8'd17, 16'd0, SRC_IP, DST_IP};
    localparam logic [159:0] IP = IP0 | {80'd0, ip_checksum(IP0), 64'd0};
    localparam logic [319:0] HEADER = {DST_MAC, SRC_MAC, 16'h0800, IP, SRC_PORT, DST_PORT, 16'd48};
    // UDP length occurs in both the pseudo-header and UDP header.
    localparam logic [31:0] UDP_BASE = 32'd17 + 32'd48 + 32'd48 +
        32'(SRC_IP[31:16]) + 32'(SRC_IP[15:0]) + 32'(DST_IP[31:16]) + 32'(DST_IP[15:0]) +
        32'(SRC_PORT) + 32'(DST_PORT);

    logic [63:0] next_seq_q;
    logic [319:0] payload_q;
    logic [3:0] beat_q;
    logic [31:0] sum_q, sum_next;
    logic [15:0] checksum;
    logic [703:0] frame;
    always_comb begin
        sum_next = sum_q;
        if (beat_q < 5)
            for (int i = 0; i < 4; i++)
                sum_next += 32'(be16(payload_q[beat_q*64+i*16 +: 16]));
    end
    assign checksum = ~fold(sum_q);
    for (genvar i = 0; i < 40; i++) begin : g_header
        assign frame[i*8 +: 8] = HEADER[319-i*8 -: 8];
    end
    assign frame[335:320] = checksum == 0 ? 16'hffff : be16(checksum);
    assign frame[655:336] = payload_q;
    assign frame[703:656] = 0; // 82 bytes (>60): no Ethernet pad, zero unused lanes

    assign m_axis_tdata = frame[beat_q*64 +: 64];
    assign m_axis_tlast = beat_q == 10;
    assign m_axis_tkeep = m_axis_tlast ? 8'h03 : 8'hff;
    assign m_axis_tuser = 0;
    assign s_axis_order_tready = !m_axis_tvalid || (m_axis_tready && m_axis_tlast);
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            beat_q <= 0;
            m_axis_tvalid <= 0;
            next_seq_q <= 1;
            frames_o <= 0;
        end else begin
            if (m_axis_tvalid && m_axis_tready && m_axis_tlast)
                frames_o <= frames_o + 1'b1;
            if (s_axis_order_tready) begin
                beat_q <= 0;
                m_axis_tvalid <= s_axis_order_tvalid;
                if (s_axis_order_tvalid) begin
                    payload_q <= {s_axis_order_tdata, be64(next_seq_q)};
                    next_seq_q <= next_seq_q + 1'b1;
                    sum_q <= UDP_BASE;
                end
            end else if (m_axis_tready) begin
                beat_q <= beat_q + 1'b1;
                sum_q <= sum_next;
            end
        end
    end
endmodule
