// TickForge Frozen Top-Level Tick-to-Trade Shell Wrapper (SHA-256 Locked)
// Connects 256-bit AXI-Stream market data -> agent strategy_core -> immutable hard_risk_guard -> 256-bit AXI-Stream order output.
// Ready for both boardless Verilator/Vivado OOC evaluation and physical 10G/25G MAC shell drop-in.
module t2t_shell_wrap
    import tickforge_wire_pkg::*;
#(
    parameter int unsigned MAX_ORDER_QTY         = 20,
    parameter int unsigned MAX_NET_POS           = 100,
    parameter int unsigned PRICE_COLLAR_TICKS    = 50,
    parameter int unsigned MAX_ORDERS_PER_WINDOW = 64,
    parameter longint unsigned RATE_WINDOW_NS    = 64'd1000
) (
    input  logic         clk,
    input  logic         rst_n,
    input  logic         kill_switch_i,

    // Inbound market ticks & fill reports (from NIC MAC / replay harness)
    input  logic [255:0] s_axis_tick_tdata,
    input  logic         s_axis_tick_tvalid,
    output logic         s_axis_tick_tready,

    // Outbound risk-checked trading orders (to NIC MAC / exchange simulator)
    output logic [255:0] m_axis_order_tdata,
    output logic         m_axis_order_tvalid,
    input  logic         m_axis_order_tready,

    // Read-only hardware telemetry from frozen risk guard
    output logic signed [31:0] hw_net_pos_o,
    output logic [31:0]        hw_ref_mid_o,
    output logic [31:0]        risk_reject_cnt_o
);

    logic [255:0] strat_order_tdata;
    logic         strat_order_tvalid;
    logic         strat_order_tready;

    logic tick_fire;
    assign tick_fire = s_axis_tick_tvalid & s_axis_tick_tready;

    // Agent-authored strategy core (swappable, language-agnostic RTL/HLS)
    strategy_core u_strategy_core (
        .clk                 (clk),
        .rst_n               (rst_n),
        .s_axis_tick_tdata   (s_axis_tick_tdata),
        .s_axis_tick_tvalid  (s_axis_tick_tvalid),
        .s_axis_tick_tready  (s_axis_tick_tready),
        .m_axis_order_tdata  (strat_order_tdata),
        .m_axis_order_tvalid (strat_order_tvalid),
        .m_axis_order_tready (strat_order_tready)
    );

    // Human-locked hard pre-trade risk guard (cannot be bypassed)
    hard_risk_guard #(
        .MAX_ORDER_QTY         (MAX_ORDER_QTY),
        .MAX_NET_POS           (MAX_NET_POS),
        .PRICE_COLLAR_TICKS    (PRICE_COLLAR_TICKS),
        .MAX_ORDERS_PER_WINDOW (MAX_ORDERS_PER_WINDOW),
        .RATE_WINDOW_NS        (RATE_WINDOW_NS)
    ) u_hard_risk_guard (
        .clk                 (clk),
        .rst_n               (rst_n),
        .kill_switch_i       (kill_switch_i),
        .snoop_tick_tdata    (s_axis_tick_tdata),
        .snoop_tick_fire     (tick_fire),
        .s_axis_order_tdata  (strat_order_tdata),
        .s_axis_order_tvalid (strat_order_tvalid),
        .s_axis_order_tready (strat_order_tready),
        .m_axis_order_tdata  (m_axis_order_tdata),
        .m_axis_order_tvalid (m_axis_order_tvalid),
        .m_axis_order_tready (m_axis_order_tready),
        .hw_net_pos_o        (hw_net_pos_o),
        .hw_ref_mid_o        (hw_ref_mid_o),
        .risk_reject_cnt_o   (risk_reject_cnt_o)
    );

endmodule
