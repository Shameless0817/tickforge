// Lane zero is the first byte on the MAC. Network integers are big endian;
// the private TickMsg and OrderMsg bodies retain their little-endian layout.
package net_pkg;
    typedef logic [399:0] body_t;  // longest TotalView-ITCH 5.0 block: I (50)
    typedef enum logic [1:0] {DATA, HEARTBEAT, END_SESSION} kind_t;
    typedef struct packed {
        logic [63:0] arrival;
        logic [63:0] seqno;
        kind_t       kind;
        body_t       body;
    } line_item_t;

    typedef struct packed {
        logic [31:0] received;
        logic [31:0] admitted;
        logic [31:0] filtered;
        logic [31:0] fcs;
        logic [31:0] malformed;
        logic [31:0] overflow;
    } rx_stats_t;

    function automatic logic [15:0] be16(input logic [15:0] x);
        return {x[7:0], x[15:8]};
    endfunction

    function automatic logic [31:0] be32(input logic [31:0] x);
        return {be16(x[15:0]), be16(x[31:16])};
    endfunction

    function automatic logic [47:0] be48(input logic [47:0] x);
        return {be32(x[31:0]), be16(x[47:32])};
    endfunction

    function automatic logic [63:0] be64(input logic [63:0] x);
        return {be32(x[31:0]), be32(x[63:32])};
    endfunction

    // End-around carry, also used with the UDP pseudo-header.
    function automatic logic [15:0] fold(input logic [31:0] x);
        logic [16:0] sum;
        sum = {1'b0, x[31:16]} + {1'b0, x[15:0]};
        return sum[15:0] + 16'(sum[16]);
    endfunction

    function automatic logic [15:0] ip_checksum(input logic [159:0] ip);
        logic [31:0] sum;
        sum = 0;
        for (int i = 0; i < 10; i++)
            sum += 32'(ip[i*16 +: 16]);
        return ~fold(sum);
    endfunction

    // Nasdaq TotalView-ITCH 5.0 §§1.1–1.8, excluding the Mold length.
    function automatic logic [15:0] itch_length(input logic [7:0] op);
        case (op)
            "S", "W":      return 12;
            "D", "B":      return 19;
            "Y", "N":      return 20;
            "h":           return 21;
            "X":           return 23;
            "H":           return 25;
            "L":           return 26;
            "K":           return 28;
            "E":           return 31;
            "V", "J", "U": return 35;
            "A", "C":      return 36;
            "R":           return 39;
            "F", "Q":      return 40;
            "P":           return 44;
            "O":           return 48;
            "I":           return 50;
            default:       return 0;
        endcase
    endfunction

    typedef struct packed {
        logic [7:0]  op;
        logic [15:0] locate;
        logic [47:0] ts;
        logic [63:0] order_ref;
        logic [63:0] new_ref;
        logic [31:0] qty;
        logic [31:0] px;
        logic        ask;
        logic        printable;
        logic        skip, resume_trading;
        logic        bad;
    } itch_t;

    // Tracking number, stock text, attribution and match number are not keys.
    /* verilator lint_off UNUSEDSIGNAL */
    function automatic itch_t unpack_itch(input body_t b);
        itch_t f;
        f = '0;
        f.op = b[7:0];
        f.locate = be16(b[1*8 +: 16]);
        f.ts = be48(b[5*8 +: 48]);
        f.order_ref = be64(b[11*8 +: 64]);
        f.bad = f.ts >= 48'd86400000000000; // ns since midnight
        case (f.op)
            "S", "V", "W", "K": f.skip = 1; // market-wide; locate zero is legal
            "R", "Y", "L", "J", "h", "Q", "B", "I", "N", "O": f.skip = 1;
            "H": f.resume_trading = b[19*8 +: 8] == "T";
            "A", "F", "P": begin
                f.ask = b[19*8 +: 8] == "S";
                f.qty = be32(b[20*8 +: 32]);
                f.px = be32(b[32*8 +: 32]);
                f.bad |= (!f.ask && b[19*8 +: 8] != "B") || f.qty == 0 || f.px == 0;
            end
            "E", "C", "X": begin
                f.qty = be32(b[19*8 +: 32]);
                f.bad |= f.qty == 0;
                f.printable = f.op == "E";
                if (f.op == "C") begin
                    f.printable = b[31*8 +: 8] == "Y";
                    f.px = be32(b[32*8 +: 32]);
                    f.bad |= (!f.printable && b[31*8 +: 8] != "N") || f.px == 0;
                end
            end
            "D": ;
            "U": begin
                f.new_ref = be64(b[19*8 +: 64]);
                f.qty = be32(b[27*8 +: 32]);
                f.px = be32(b[31*8 +: 32]);
                f.bad |= f.qty == 0 || f.px == 0;
            end
            default: f.bad = 1'b1;
        endcase
        if (!f.skip && f.locate == 0) f.bad = 1;
        if (f.px > 32'd2000000000) f.bad = 1; // Price(4) limit: $200,000
        return f;
    endfunction

    function automatic logic bad_body(input logic itch, input body_t b);
        itch_t f;
        f = unpack_itch(b);
        if (itch) return f.bad;
        if (b[121:120] > 1) return 1'b1;
        case (b[119:112])
            tickforge_wire_pkg::MSG_NOP, tickforge_wire_pkg::MSG_BOOK_DELTA: return 1'b0;
            tickforge_wire_pkg::MSG_BOOK_SNAPSHOT_L1:
                return b[159:128] == 0 || b[191:160] <= b[159:128];
            tickforge_wire_pkg::MSG_TRADE: return b[159:128] == 0 || b[223:192] == 0;
            tickforge_wire_pkg::MSG_FILL_REPORT: return b[223:192] == 0;
            default: return 1'b1;
        endcase
    endfunction
    /* verilator lint_on UNUSEDSIGNAL */
endpackage
