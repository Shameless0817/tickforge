// Integer mirrors of the TickForge RTL, shared by the portal and tests/test_portal_models.py.
// Sources: autopilot_crypto_v3 and lob_nn_v1 strategy_core.sv, frozen/hard_risk_guard.sv.
const Models = (() => {
  const MSG = { SNAPSHOT: 1, DELTA: 2, TRADE: 3, FILL: 4 };
  const ACT = { NONE: 0, BID: 1, ASK: 2, CANCEL: 3, BOTH: 4 };
  const FLAG = { KILL: 1, QTY: 2, POS: 4, COLLAR: 8, RATE: 16, CROSS: 32 };

  function decodeTick(hex) {
    const bytes = new Uint8Array(32);
    for (let i = 0; i < 32; i++) bytes[i] = parseInt(hex.substr(i * 2, 2), 16);
    const v = new DataView(bytes.buffer);
    const meta = v.getUint8(15);
    return {
      ts: v.getBigUint64(0, true),
      seq: v.getUint32(8, true),
      symbol: v.getUint16(12, true),
      type: v.getUint8(14),
      side: meta & 3,
      level: (meta >> 2) & 3,
      venue: (meta >> 4) & 15,
      bid: v.getUint32(16, true),
      ask: v.getUint32(20, true),
      bidQty: v.getUint32(24, true),
      askQty: v.getUint32(28, true),
    };
  }

  // autopilot_crypto_v3: 3-bit unary register, BASE_QUOTE_QTY = SOFT_POS_LIMIT = 16
  const thermoReset = () => ({ score: 1, lastBid: 0, active: false, pending: false });

  function thermoStep(state, bid, ask, inventory) {
    const QTY = 16;
    const ROOM = 0;
    let score = state.score;
    let move = 0;
    if (state.lastBid !== 0 && bid > state.lastBid) {
      score = ((score << 1) | 1) & 7;
      move = 1;
    } else if (bid < state.lastBid) {
      score >>= 1;
      move = -1;
    }
    const bullish = (score & 2) !== 0;
    const bearish = !bullish && (state.active || (score & 1) === 0);
    const buy = bullish && inventory <= ROOM;
    const sell = bearish && inventory >= -ROOM;
    const action = buy ? ACT.BID : sell ? ACT.ASK : state.pending ? ACT.CANCEL : ACT.NONE;
    return {
      state: { score, lastBid: bid, active: bullish || bearish, pending: buy || sell },
      move, bullish, bearish, action,
      price: buy ? ask : sell ? bid : 0,
      qty: buy || sell ? QTY : 0,
    };
  }

  // lob_nn_v1: 6 features -> 8 ReLU -> 3 logits. "abs" columns take |f| instead of f.
  const LAYER1 = [
    { w: [2, 2, 0, 0, 1, 0], abs: [], b: -16 },
    { w: [-2, -2, 0, 0, -1, 0], abs: [], b: -16 },
    { w: [2, 0, 1, 0, 1, 0], abs: [], b: -8 },
    { w: [-2, 0, -1, 0, -1, 0], abs: [], b: -8 },
    { w: [0, 1, 0, 0, 0, 2], abs: [], b: -4 },
    { w: [0, -1, 0, 0, 0, -2], abs: [], b: -4 },
    { w: [0, -1, 0, 1, 0, 0], abs: [1], b: 12 },
    { w: [2, 2, 1, 0, 0, 0], abs: [0, 1, 2], b: -48 },
  ];
  const LAYER2 = [
    { w: [2, 0, 2, 0, -1, 1, 0, 0], b: 0 },
    { w: [0, 2, 0, 2, 1, -1, 0, 0], b: 0 },
    { w: [0, 0, 0, 0, 0, 0, 2, -2], b: 16 },
  ];
  const TOXIC_THRESHOLD = 24;

  function neural(f) {
    const hidden = LAYER1.map((n) =>
      Math.max(0, n.w.reduce((acc, w, i) => acc + w * (n.abs.includes(i) ? Math.abs(f[i]) : f[i]), n.b)));
    const logits = LAYER2.map((n) => n.w.reduce((acc, w, i) => acc + w * hidden[i], n.b));
    const [up, down, flat] = logits;
    const toxic = hidden[7] >= TOXIC_THRESHOLD;
    return {
      hidden, logits, toxic,
      up: up > flat && up >= down,
      down: down > flat && down > up,
      action: toxic ? ACT.CANCEL : ACT.BOTH,
    };
  }

  // hard_risk_guard.sv. windowOrders = orders already accepted in the current, unexpired window.
  function guard(limits, env, order) {
    const hasBid = order.action === ACT.BID || order.action === ACT.BOTH;
    const hasAsk = order.action === ACT.ASK || order.action === ACT.BOTH;
    let flags = 0;
    if (hasBid || hasAsk) {
      const badQty = (q) => q === 0 || q > limits.max_order_qty;
      const badPx = (p) => p === 0 || (env.refMid !== null && Math.abs(p - env.refMid) > limits.price_collar_ticks);
      if (env.kill) flags |= FLAG.KILL;
      if ((hasBid && badQty(order.bidQty)) || (hasAsk && badQty(order.askQty))) flags |= FLAG.QTY;
      if ((hasBid && env.netPos + order.bidQty > limits.max_net_pos) ||
          (hasAsk && env.netPos - order.askQty < -limits.max_net_pos)) flags |= FLAG.POS;
      if ((hasBid && badPx(order.bidPx)) || (hasAsk && badPx(order.askPx))) flags |= FLAG.COLLAR;
      if (env.windowOrders >= limits.max_orders_per_window) flags |= FLAG.RATE;
      if (order.action === ACT.BOTH && order.bidPx >= order.askPx) flags |= FLAG.CROSS;
    }
    return { flags, action: flags ? ACT.NONE : order.action };
  }

  return { MSG, ACT, FLAG, LAYER1, LAYER2, TOXIC_THRESHOLD, decodeTick, thermoReset, thermoStep, neural, guard };
})();
if (typeof module !== "undefined") module.exports = Models;
