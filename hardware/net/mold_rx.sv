// Unstoppable MAC ingress. Parse while receiving, write blocks speculatively
// and publish *one pointer* only after validating the entire datagram.
module mold_rx
    import net_pkg::*;
#(
    parameter logic [47:0] DST_MAC = 48'h01005e010203,
    parameter logic [31:0] DST_IP = 32'hef010203,
    parameter logic [15:0] DST_PORT = 16'd18000,
    parameter logic [79:0] SESSION = "TICKFORGE ",
    parameter int unsigned ADDR_BITS = 8,
    parameter bit MARKET_ONLY = 0
) (
    input  logic         clk, rst_n,
    input  logic         itch_i,
    input  logic [63:0]  cycle_i,
    input  logic [63:0]  s_axis_tdata,
    input  logic [7:0]   s_axis_tkeep,
    input  logic         s_axis_tlast, s_axis_tuser, s_axis_tvalid,
    output line_item_t   item_o,
    output logic         valid_o,
    input  logic         ready_i,
    output rx_stats_t    stats_o,
    output logic         warning_o
);
    localparam int unsigned DEPTH = 1 << ADDR_BITS;
    typedef logic [ADDR_BITS:0] ptr_t;
    typedef struct packed {
        logic        seen, bad, udp_checked;
        logic [15:0] ip_size;
        logic [63:0] seqno;
        kind_t       kind;
        logic [6:0]  blocks;
    } header_t;

    // Byte offsets here are for the untagged header. Strip exactly one
    // 802.1Q shim in the window mux; no bubbles or extra beats on the line.
    /* verilator lint_off UNUSEDSIGNAL */
    function automatic header_t inspect(input logic [511:0] b, input logic [31:0] ip_sum);
        header_t h;
        logic [15:0] udp_size, count;
        logic [79:0] session;
        h.seen = 1'b1;
        h.ip_size = be16(b[16*8 +: 16]);
        udp_size = be16(b[38*8 +: 16]);
        h.udp_checked = b[40*8 +: 16] != 0;
        session = {be64(b[42*8 +: 64]), be16(b[50*8 +: 16])};
        h.seqno = be64(b[52*8 +: 64]);
        count = be16(b[60*8 +: 16]);
        h.kind = count == 0 ? HEARTBEAT : count == 16'hffff ? END_SESSION : DATA;
        h.blocks = h.kind == DATA ? count[6:0] : 0;
        h.bad = b[14*8 +: 8] != 8'h45 || b[22*8 +: 8] == 0 ||
                (be16(b[20*8 +: 16]) & 16'hbfff) != 0 || fold(ip_sum) != 16'hffff ||
                h.ip_size < 48 || h.ip_size > 1500 || udp_size != h.ip_size - 16'd20 ||
                session != SESSION || h.seqno == 0 ||
                (h.kind == DATA && (count > 103 || h.seqno > 64'hffff_ffff_ffff_ffff - 64'(count)));
        return h;
    endfunction
    /* verilator lint_on UNUSEDSIGNAL */

    logic [10:0] pos_q, byte_count;
    logic vlan_q, fcs_q, keep_error_q, keep_error, header_now;
    logic [511:0] history_q, header_window;
    logic [31:0] ip_sum_q, pseudo_q;
    header_t hdr_q, hdr;
    assign byte_count = pos_q + 11'($countones(s_axis_tkeep));
    assign keep_error = !s_axis_tlast ? s_axis_tkeep != 8'hff :
                        s_axis_tkeep == 0 || (s_axis_tkeep & (s_axis_tkeep + 8'd1)) != 0;
    assign header_now = pos_q == (vlan_q ? 64 : 56);
    assign header_window = vlan_q ? {s_axis_tdata[31:0], history_q[511:128], history_q[95:0]}
                                  : {s_axis_tdata, history_q[511:64]};
    assign hdr = header_now ? inspect(header_window, ip_sum_q) : hdr_q;

    // Classify independently of integrity. Until all routing bytes have
    // actually arrived, even a runt with tuser asserted is NOT our feed.
    // The destination port is 32-bit aligned (Ethernet + IHL + source port).
    // Follow IHL for filtering, even though options fail validation below.
    logic route_q, route, addressed_q, addressed, tag;
    logic [4:0] port_word_q;
    logic [3:0] ihl;
    logic [15:0] port;
    assign tag = s_axis_tdata[47:32] == 16'h0081;
    assign ihl = pos_q == 8 ? s_axis_tdata[51:48] : s_axis_tdata[19:16];
    assign port = be16(port_word_q[0] ? s_axis_tdata[47:32] : s_axis_tdata[15:0]);
    always_comb begin
        route = route_q;
        case (pos_q)
            0:  route = &s_axis_tkeep[5:0] && be48(s_axis_tdata[47:0]) == DST_MAC;
            8:  route = route_q && &s_axis_tkeep[5:4] &&
                        (tag || (s_axis_tkeep[6] && be16(s_axis_tdata[47:32]) == 16'h0800));
            16: route = route_q && (vlan_q ?
                        (&s_axis_tkeep[2:0] && be16(s_axis_tdata[15:0]) == 16'h0800) :
                        (s_axis_tkeep[7] && s_axis_tdata[63:56] == 17));
            24: route = route_q && (vlan_q ?
                        (s_axis_tkeep[3] && s_axis_tdata[31:24] == 17) :
                        (&s_axis_tkeep[7:6] && be16(s_axis_tdata[63:48]) == DST_IP[31:16]));
            32: route = route_q && (vlan_q ?
                        (&s_axis_tkeep[5:2] && be32(s_axis_tdata[47:16]) == DST_IP) :
                        (&s_axis_tkeep[1:0] && be16(s_axis_tdata[15:0]) == DST_IP[15:0]));
            default: ;
        endcase
        addressed = addressed_q;
        if (pos_q >= 32 && pos_q[10:3] == {4'd0, port_word_q[4:1]})
            addressed = route && (port_word_q[0] ? &s_axis_tkeep[5:4] : &s_axis_tkeep[1:0]) &&
                        port == DST_PORT;
    end
    always_ff @(posedge clk) begin
        if (!rst_n || (s_axis_tvalid && s_axis_tlast)) begin
            route_q <= 0;
            addressed_q <= 0;
        end else if (s_axis_tvalid) begin
            route_q <= route;
            addressed_q <= addressed;
            if (pos_q == 8 || (vlan_q && pos_q == 16))
                port_word_q <= (pos_q == 8 ? 5'd4 : 5'd5) + (ihl < 5 ? 5'd5 : {1'b0, ihl});
        end
    end

    // Hide the IP adder tree under the Mold header. At position P, frame
    // byte zero is at byte 64-P of history. Reuse the two address sums.
    localparam int IP_AT_40 = 64 - 40 + 14;
    localparam int UDP_LEN_AT_48 = 64 - 48 + 38;
    logic [159:0] ip_bytes;
    logic [16:0] pair_q [0:4];
    logic [15:0] udp_len;
    assign ip_bytes = vlan_q ? history_q[(IP_AT_40+4)*8 +: 160] : history_q[IP_AT_40*8 +: 160];
    assign udp_len = be16(vlan_q ? history_q[(UDP_LEN_AT_48+4)*8 +: 16] :
                                   history_q[UDP_LEN_AT_48*8 +: 16]);
    always_ff @(posedge clk) begin
        if (s_axis_tvalid && pos_q == 40)
            for (int i = 0; i < 5; i++)
                pair_q[i] <= 17'(be16(ip_bytes[i*32 +: 16])) + 17'(be16(ip_bytes[i*32+16 +: 16]));
        if (s_axis_tvalid && pos_q == 48) begin
            ip_sum_q <= 32'(pair_q[0]) + 32'(pair_q[1]) + 32'(pair_q[2]) +
                        32'(pair_q[3]) + 32'(pair_q[4]);
            pseudo_q <= 32'd17 + 32'(udp_len) + 32'(pair_q[3]) + 32'(pair_q[4]);
        end
    end

    // UDP starts at byte 34 (tagged: 38). Mask unused lanes, including the
    // low byte of an odd trailing network word. IPv4 permits checksum zero.
    logic [31:0] udp_sum_q, udp_sum;
    always_comb begin
        logic [63:0] masked;
        masked = '0;
        for (int i = 0; i < 8; i++)
            if (s_axis_tkeep[i] && (pos_q > 32 || (pos_q == 32 && i >= (vlan_q ? 6 : 2))))
                masked[i*8 +: 8] = s_axis_tdata[i*8 +: 8];
        udp_sum = udp_sum_q;
        for (int i = 0; i < 4; i++)
            udp_sum += 32'(be16(masked[i*16 +: 16]));
    end

    // Read the length on its SECOND byte, including a lane-7 split. The
    // previous body can finish in this same beat. Even the shortest S/W
    // body (12 bytes) ends on a later beat; validate type after alignment.
    logic [10:0] boundary_q, prefix_at;
    logic [5:0] body_start_q, body_shift, body_len_q, check_len_q;
    logic [6:0] completed_q;
    logic [63:0] seq_q;
    logic in_body_q, bad_length_q, read_length, length_ok, complete;
    logic [15:0] length;
    body_t body;
    assign prefix_at = header_now ? (vlan_q ? 11'd66 : 11'd62) : boundary_q;
    assign read_length = hdr.seen && !bad_length_q && completed_q + 7'(complete) < hdr.blocks &&
                         pos_q[10:3] == prefix_at[10:3] + 8'(&prefix_at[2:0]);
    assign length = &prefix_at[2:0] ? {history_q[511:504], s_axis_tdata[7:0]} :
                    be16(16'(s_axis_tdata >> {prefix_at[2:0], 3'b000}));
    assign length_ok = itch_i ? length >= 12 && length <= 50 : length == 32;
    assign complete = in_body_q && boundary_q <= pos_q + 11'd8;
    assign body_shift = 6'd56 + body_start_q - pos_q[5:0];
    assign body = body_t'({s_axis_tdata, history_q[511:64]} >> {body_shift, 3'b000});

    // A speculative write cannot overwrite an unread word. If capacity is
    // exhausted at ANY block the entire frame rolls back, even if space
    // subsequently opens. Control packets reserve a single word too.
    typedef struct packed {
        logic        last;
        kind_t       kind;
        body_t       body;
    } word_t;
    word_t words [0:DEPTH-1];
    // The merge compares sequence numbers in the cycle they appear. Read them
    // into flip-flops; a block RAM output alone costs most of a nanosecond.
    (* ram_style = "distributed" *) logic [63:0] seqnos [0:DEPTH-1];
    logic [63:0] arrivals [0:DEPTH-1];
    ptr_t wr_q, rd_q, slot;
    logic [ADDR_BITS-1:0] frame_wr_q, frame_rd_q;
    logic overflow_q, reserve, full, overflow;
    assign slot = wr_q + ptr_t'(completed_q);
    assign reserve = complete || (header_now && s_axis_tlast && hdr.kind != DATA);
    assign full = slot == {~rd_q[ADDR_BITS], rd_q[ADDR_BITS-1:0]};
    assign overflow = overflow_q || (reserve && full);

    always_ff @(posedge clk) begin
        if (s_axis_tvalid) begin
            history_q <= {s_axis_tdata, history_q[511:64]};
            if (reserve && !overflow) begin
                words[slot[ADDR_BITS-1:0]] <= {s_axis_tlast, hdr.kind, body};
                seqnos[slot[ADDR_BITS-1:0]] <= complete ? seq_q : hdr.seqno;
            end
        end
        if (!rst_n || (s_axis_tvalid && s_axis_tlast)) begin
            pos_q        <= 0;
            vlan_q       <= 0;
            fcs_q        <= 0;
            keep_error_q <= 0;
            udp_sum_q    <= 0;
            hdr_q        <= '0;
            in_body_q    <= 0;
            completed_q  <= 0;
            bad_length_q <= 0;
            overflow_q   <= 0;
        end else if (s_axis_tvalid) begin
            if (pos_q < 1520) pos_q <= pos_q + 11'd8; // saturate through an arbitrary oversize frame
            if (pos_q == 8) vlan_q <= tag;
            fcs_q        <= fcs_q || s_axis_tuser;
            keep_error_q <= keep_error_q || keep_error;
            udp_sum_q    <= udp_sum;
            overflow_q   <= overflow;
            if (header_now) begin
                hdr_q      <= hdr;
                seq_q      <= hdr.seqno;
            end
            if (complete) begin
                in_body_q   <= 0;
                completed_q <= completed_q + 1'b1;
                seq_q       <= seq_q + 1'b1;
            end
            if (read_length) begin
                in_body_q    <= length_ok;
                bad_length_q <= !length_ok;
                body_start_q <= prefix_at[5:0] + 6'd2;
                body_len_q   <= length[5:0];
                boundary_q   <= prefix_at + 11'd2 + length[10:0];
            end
        end
    end

    typedef struct packed {
        logic        valid, fcs, bad, filtered, overflow, udp_checked;
        logic [31:0] checksum;
        logic [63:0] arrival;
        ptr_t        slots;
    } finish_t;
    finish_t finish_q;
    logic bad_final;
    assign bad_final = hdr.kind == DATA ?
        (!complete || completed_q + 7'd1 != hdr.blocks || boundary_q != byte_count || bad_length_q) :
        byte_count != (vlan_q ? 66 : 62);

    // Check fields one cycle after alignment. The last body is checked in
    // the commit cycle itself; previous errors persist across input bubbles.
    body_t aligned_q;
    logic check_q, field_error, prior_error_q;
    // In market-only mode both execution types are opaque 32-byte blocks:
    // consume their Mold sequence, but never interpret them as reports.
    wire private_block = MARKET_ONLY && !itch_i &&
                         (aligned_q[119:112] == 4 || aligned_q[119:112] == 6);
    assign field_error = check_q && !private_block && (bad_body(itch_i, aligned_q) ||
                         (itch_i && itch_length(aligned_q[7:0]) != 16'(check_len_q)));
    always_ff @(posedge clk) begin
        check_q <= rst_n && s_axis_tvalid && complete;
        if (s_axis_tvalid && complete) begin
            aligned_q <= body;
            check_len_q <= body_len_q;
        end
        if (!rst_n || finish_q.valid) prior_error_q <= 0;
        else if (field_error) prior_error_q <= 1;
    end

    always_ff @(posedge clk) begin
        finish_q.valid <= rst_n && s_axis_tvalid && s_axis_tlast;
        if (s_axis_tvalid && s_axis_tlast) begin
            finish_q.arrival     <= cycle_i;
            finish_q.fcs         <= fcs_q || s_axis_tuser;
            finish_q.bad         <= keep_error_q || keep_error || !hdr.seen || hdr.bad ||
                                    16'(byte_count) != hdr.ip_size + (vlan_q ? 16'd18 : 16'd14) ||
                                    bad_final;
            finish_q.filtered    <= !addressed;
            finish_q.overflow    <= overflow;
            finish_q.udp_checked <= hdr.udp_checked;
            finish_q.checksum    <= udp_sum + pseudo_q;
            finish_q.slots       <= hdr.kind == DATA ? ptr_t'(hdr.blocks) : ptr_t'(1);
        end
    end

    // One timestamp per packet, not per message. A new packet cannot reach
    // its first reservation during this one-cycle commit stage.
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            wr_q       <= 0;
            frame_wr_q <= 0;
            stats_o    <= '0;
            warning_o  <= 0;
        end else if (finish_q.valid) begin
            stats_o.received <= stats_o.received + 1'b1;
            if (finish_q.filtered) begin
                stats_o.filtered <= stats_o.filtered + 1'b1;
            end else if (finish_q.fcs) begin
                stats_o.fcs <= stats_o.fcs + 1'b1;
                warning_o <= 1;
            end else if (finish_q.bad || prior_error_q || field_error ||
                         (finish_q.udp_checked && fold(finish_q.checksum) != 16'hffff)) begin
                stats_o.malformed <= stats_o.malformed + 1'b1;
                warning_o <= 1;
            end else if (finish_q.overflow) begin
                stats_o.overflow <= stats_o.overflow + 1'b1;
                warning_o <= 1;
            end else begin
                stats_o.admitted <= stats_o.admitted + 1'b1;
                wr_q <= wr_q + finish_q.slots;
                arrivals[frame_wr_q] <= finish_q.arrival;
                frame_wr_q <= frame_wr_q + 1'b1;
            end
        end
    end

    // Registered FIFO head decouples the two memory reads from the merge.
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            rd_q       <= 0;
            frame_rd_q <= 0;
            valid_o    <= 0;
        end else if (!valid_o || ready_i) begin
            valid_o <= rd_q != wr_q;
            if (rd_q != wr_q) begin
                item_o.arrival <= arrivals[frame_rd_q];
                item_o.seqno   <= seqnos[rd_q[ADDR_BITS-1:0]];
                item_o.kind    <= words[rd_q[ADDR_BITS-1:0]].kind;
                item_o.body    <= words[rd_q[ADDR_BITS-1:0]].body;
                if (words[rd_q[ADDR_BITS-1:0]].last) frame_rd_q <= frame_rd_q + 1'b1;
                rd_q <= rd_q + 1'b1;
            end
        end
    end
endmodule
