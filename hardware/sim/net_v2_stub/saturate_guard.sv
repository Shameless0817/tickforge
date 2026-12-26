// Simulation stress ONLY. The production two-credit policy makes an
// active beat held behind a full FIFO unreachable. Remove just that
// environmental assumption, preserving the real guard, queue and MAC.
module saturate_guard;
    initial force tickforge_net_top_v2.pressure = 1'b0;
endmodule
bind tickforge_net_top_v2 saturate_guard saturation();
