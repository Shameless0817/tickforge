// Integration smoke with the unmodified three-stage ofi_mm_v0 strategy.
module tb_t2t_shell_v2;
    import tickforge_wire_pkg::*;
    logic clk, rst_n, kill_switch_i, clear_loss_i;
    logic [63:0] now_ns_i;
    logic [255:0] s_axis_tick_tdata, m_axis_order_tdata;
    logic s_axis_tick_tvalid, s_axis_tick_tready;
    logic m_axis_order_tvalid, m_axis_order_tready, m_axis_order_auto_o;
    logic signed [31:0] hw_net_pos_o [1];
    logic [31:0] hw_open_buy_o [1], hw_open_sell_o [1], hw_ref_mid_o [1];
    logic [31:0] hw_last_md_seq_o [1], hw_cancel_pending_o [1];
    logic [63:0] hw_last_md_ns_o [1];
    logic signed [63:0] hw_pnl_o [1];
    logic hw_loss_latched_o, hw_gap_o, hw_stale_o, hw_feed_fault_o, hw_fatal_o;
    logic [31:0] risk_reject_cnt_o;

    t2t_shell_wrap_v2 #(.NUM_INSTRUMENTS(1)) dut (.*);

    task automatic cycle();
        #1 clk = 1;
        #1 clk = 0;
        #1;
    endtask

    initial begin
        clk = 0;
        rst_n = 0;
        now_ns_i = 100;
        clear_loss_i = 0;
        kill_switch_i = 0;
        m_axis_order_tready = 1;
        s_axis_tick_tvalid = 0;
        s_axis_tick_tdata = 0;
        cycle();
        rst_n = 1;
        s_axis_tick_tvalid = 1;
        s_axis_tick_tdata = {32'd10, 32'd10, 32'd10001, 32'd9999, 8'd0,
                             MSG_BOOK_SNAPSHOT_L1, 16'd1, 32'd1, 64'd100};
        cycle();
        if (!s_axis_tick_tready || m_axis_order_tvalid || hw_ref_mid_o[0] != 10000)
            $fatal(1, "first snapshot");
        s_axis_tick_tdata[95:64] = 2;
        cycle();
        if (m_axis_order_tvalid) $fatal(1, "early order");
        s_axis_tick_tvalid = 0;
        cycle();
        if (m_axis_order_tvalid) $fatal(1, "early order");
        cycle();
        if (!m_axis_order_tvalid || m_axis_order_auto_o ||
            m_axis_order_tdata != pack_order(100, 1, 1, ACT_QUOTE_BOTH, 0, 9999, 10001, 5, 5))
            $fatal(1, "expected first checked quote at stage four");

        // The second quote is at the strategy output. A held tick must
        // not retire the first quote until the strategy accepts that tick.
        now_ns_i = 101;
        m_axis_order_tready = 0;
        kill_switch_i = 1;
        s_axis_tick_tvalid = 1;
        s_axis_tick_tdata = {32'd0, 32'd5, 64'd0, 8'd0, MSG_ORDER_DONE, 16'd1, 32'd1000, 64'd101};
        cycle();
        if (s_axis_tick_tready || hw_open_buy_o[0] != 5 || hw_cancel_pending_o[0] != 1)
            $fatal(1, "snoop advanced while stalled");
        m_axis_order_tready = 1;
        cycle();
        if (!m_axis_order_tvalid || !m_axis_order_auto_o || hw_open_buy_o[0] != 5 ||
            m_axis_order_tdata != pack_order(101, 0, 1, ACT_CANCEL_ALL, 0, 0, 0, 0, 0))
            $fatal(1, "automatic cancel");
        cycle();
        if (!m_axis_order_tvalid || m_axis_order_auto_o || hw_open_buy_o[0] != 0 ||
            hw_open_sell_o[0] != 5 || risk_reject_cnt_o != 1 ||
            m_axis_order_tdata != pack_order(100, 2, 1, ACT_NO_ACTION, 1, 9999, 10001, 0, 0))
            $fatal(1, "lost kill rejection or retirement");
        s_axis_tick_tvalid = 0;
        kill_switch_i = 0;
        cycle();
        if (m_axis_order_tvalid || hw_gap_o || hw_stale_o || hw_feed_fault_o || hw_fatal_o ||
            hw_loss_latched_o || hw_last_md_ns_o[0] != 100 || hw_last_md_seq_o[0] != 2 ||
            hw_net_pos_o[0] != 0 || hw_pnl_o[0] != 0) $fatal(1, "unexpected state after drain");
        $finish;
    end
endmodule
