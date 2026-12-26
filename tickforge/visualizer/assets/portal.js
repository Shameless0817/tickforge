"use strict";
const D = JSON.parse(document.getElementById("data").textContent);
const { ACT, FLAG, MSG } = Models;
const REDUCED = matchMedia("(prefers-reduced-motion: reduce)").matches;
let LANG = "zh";
const L = (zh, en) => (LANG === "zh" ? zh : en);
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const num = (v, d = 0) => Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
const sign = (v, d) => (Math.abs(v) < 0.5 / 10 ** d ? "" : v < 0 ? "−" : "+");
const signed = (v, d = 0) => sign(v, d) + num(Math.abs(v), d);
const usd = (v, d = 2) => `${sign(v, d)}$${num(Math.abs(v), d)}`;
const nsText = (v) => (v < 1000 ? `${num(v, v < 100 ? 1 : 0)} ns` : `${num(v / 1000, v < 1e5 ? 1 : 0)} µs`);
const MONO = 'ui-monospace, "SF Mono", Menlo, Consolas, monospace';
const C = { ink: "#eef1ef", ink2: "#aeb7b4", ink3: "#7b8582", line: "#252b2d", go: "#3ddc97", stop: "#ff6259", violet: "#a393ff" };

const STRAT = {
  autopilot_crypto_v3: { color: "#3ddc97", zh: "Crypto v3（AI）", en: "Crypto v3 (AI)" },
  autopilot_codex_v2: { color: "#62b2ff", zh: "Codex v2（AI）", en: "Codex v2 (AI)" },
  lob_nn_v1: { color: "#a393ff", zh: "神经网络", en: "Neural net" },
  ofi_mm_v1_fast: { color: "#e8b75a", zh: "手工加速 v1", en: "Hand-tuned v1" },
  ofi_mm_v0: { color: "#8f9a97", zh: "初始基线 v0", en: "Seed v0" },
};
const nameOf = (id) => (STRAT[id] ? L(STRAT[id].zh, STRAT[id].en) : id);
const V3 = "autopilot_crypto_v3";
const NN = "lob_nn_v1";
const SEED = "ofi_mm_v0";
const actName = (a) => [L("不动作", "no action"), L("买入", "buy"), L("卖出", "sell"), L("全部撤单", "cancel all"), L("双边报价", "quote both")][a];
const bin3 = (v) => v.toString(2).padStart(3, "0");
const press = (els, on) => els.forEach((b) => b.setAttribute("aria-pressed", String(on(b))));

/* ---------- shared plumbing ---------- */
const Sound = {
  on: false, ctx: null, last: 0,
  toggle() {
    this.on = !this.on;
    if (this.on && !this.ctx) this.ctx = new AudioContext();
    if (this.on) this.play(660, 0.06);
  },
  play(freq, dur = 0.035, type = "sine", gain = 0.05) {
    if (!this.on || !this.ctx || this.ctx.currentTime - this.last < 0.02) return;
    const t = (this.last = this.ctx.currentTime);
    const osc = this.ctx.createOscillator();
    const amp = this.ctx.createGain();
    osc.type = type; osc.frequency.value = freq;
    amp.gain.setValueAtTime(gain, t);
    amp.gain.exponentialRampToValueAtTime(0.0001, t + dur);
    osc.connect(amp).connect(this.ctx.destination);
    osc.start(t); osc.stop(t + dur);
  },
};

function surface(host, draw) {
  const el = document.createElement("canvas");
  host.prepend(el);
  const ctx = el.getContext("2d");
  const api = { w: 0, h: 0, el, redraw() { if (api.w) draw(ctx, api.w, api.h, false); } };
  new ResizeObserver(() => {
    const box = host.getBoundingClientRect();
    if (!box.width) return;
    const ratio = Math.min(2, devicePixelRatio || 1);
    api.w = box.width; api.h = box.height;
    el.width = Math.round(box.width * ratio); el.height = Math.round(box.height * ratio);
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    draw(ctx, api.w, api.h, true);
  }).observe(host);
  return api;
}

function layer(w, h, paint) {
  const c = document.createElement("canvas");
  const ratio = Math.min(2, devicePixelRatio || 1);
  c.width = Math.round(w * ratio); c.height = Math.round(h * ratio);
  const ctx = c.getContext("2d");
  ctx.scale(ratio, ratio);
  paint(ctx);
  return c;
}

const lede = (title, text) => `<div class="lede"><h2>${title}</h2><p>${text}</p></div>`;

/* ---------- recorded window ---------- */
const WIN = D.replay.window;
const TICKS = WIN.packets.map(Models.decodeTick);
const COUNT = TICKS.length;
const T0 = BigInt(WIN.t0_ns);
const MS = TICKS.map((t) => Number(t.ts - T0) / 1e6 - WIN.start_s * 1000);
const BOOK = [];
const PREV_BID = [];
{
  const first = TICKS.find((t) => t.type === MSG.SNAPSHOT);
  let bid = first.bid, ask = first.ask;
  TICKS.forEach((t, i) => {
    PREV_BID[i] = bid;
    if (t.type === MSG.SNAPSHOT) { bid = t.bid; ask = t.ask; }
    BOOK[i] = { bid, ask };
  });
}
const TV3 = WIN.strategies[V3];
const TNN = WIN.strategies[NN];
const FLIPS = TV3.after.flatMap((v, i) => (v !== TV3.before[i] ? [i] : []));
const FIRES = TNN.f.flatMap((f, i) => (f && Models.neural(f).toxic ? [i] : []));
const BLOCKS = TV3.flags.flatMap((v, i) => (v ? [i] : []));
const ORDERS = TV3.act.flatMap((v, i) => (v ? [i] : []));

const Tape = {
  pos: 0, playing: false, rate: 90, subs: [],
  index() { return clamp(Math.floor(this.pos), 0, COUNT - 1); },
  watch(fn) { this.subs.push(fn); },
  emit() { const i = this.index(); this.subs.forEach((fn) => fn(i)); },
  seek(i, keep = false) { if (!keep) this.pause(); this.pos = clamp(i, 0, COUNT - 1); this.emit(); },
  jump(list, dir) {
    const i = this.index();
    const hit = dir > 0 ? list.find((k) => k > i) : [...list].reverse().find((k) => k < i);
    this.seek(hit ?? (dir > 0 ? list[0] : list[list.length - 1]));
  },
  play() {
    if (this.pos >= COUNT - 1) this.pos = 0;
    this.playing = true;
    const run = (this.run = (this.run || 0) + 1);
    let prev = performance.now();
    const frame = (now) => {
      if (!this.playing || run !== this.run) return;
      const before = this.index();
      this.pos = Math.min(COUNT - 1, this.pos + (Math.min(60, now - prev) / 1000) * this.rate);
      prev = now;
      const after = this.index();
      if (after !== before) {
        for (let k = before + 1; k <= after; k++) {
          if (TV3.flags[k]) Sound.play(140, 0.08, "square", 0.03);
          else if (TV3.after[k] !== TV3.before[k]) Sound.play([330, 440, 550, 660][bin3(TV3.after[k]).replace(/0/g, "").length]);
        }
        this.emit();
      }
      if (this.pos >= COUNT - 1) this.pause(); else requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
    this.emit();
  },
  pause() { if (this.playing) { this.playing = false; this.emit(); } },
};

/* ---------- 1. tape ---------- */
function renderTape() {
  const host = $("#tape");
  const mids = BOOK.map((b) => ((b.bid + b.ask) / 2) * WIN.tick_size);
  const lowAt = mids.indexOf(Math.min(...mids));
  const highAt = mids.slice(0, lowAt).reduce((best, m, i) => (m > mids[best] ? i : best), 0);
  const drop = mids[highAt] - mids[lowAt];
  const v3Peak = Math.max(...TV3.pnl) - TV3.pnl[0];
  host.innerHTML = `
    <div class="lede">
      <h1>${L("一秒钟里，<br>这颗芯片看到了什么", "One second, through the eyes of a chip")}</h1>
      <p>${L(
        `这块交易电路是 AI 写的。下面是一段录制的真实 BTC 行情：买卖报价在几毫秒里砸下 $${num(drop)}，弹回，又再次下跌。拖动时间轴，停在任意一笔，看它那一刻的寄存器、仓位和风控。`,
        `An AI wrote this trading circuit. Below is recorded BTC market data: quotes fall $${num(drop)} within milliseconds, snap back, then fall again. Drag the timeline and stop on any message to see its registers, position and risk checks.`)}</p>
    </div>
    <div class="split tape">
      <div class="tape-canvas"><div class="badge">${L("录制行情 · 模拟成交，未发送真实订单", "RECORDED DATA · PAPER FILLS, NO REAL ORDERS")}</div></div>
      <div class="state">
        <div>
          <div class="kv" style="margin-bottom:8px"><span>${L("动量寄存器", "Momentum register")}</span><b data-k="read"></b></div>
          <div class="bits"><div class="bit"></div><div class="bit"></div><div class="bit"></div></div>
        </div>
        <div>
          <div class="kv"><span>${L("仓位（手）", "Position (lots)")}</span><b data-k="inv"></b></div>
          <div class="invbar"><i></i></div>
        </div>
        <div>
          <div class="kv" style="margin-bottom:8px"><span>${L("六道风控", "Six risk gates")}</span><b data-k="risk"></b></div>
          <div class="lamps">${"<div class='lamp'></div>".repeat(6)}</div>
        </div>
        <div class="kv"><span>${L("最近一次输出", "Last output")}</span><b data-k="act"></b></div>
        <div>
          <div class="small dim" style="margin-bottom:6px">${L("窗口内模拟盈亏变化（不计手续费）", "Paper PnL change in this window, before fees")}</div>
          <div class="legend">${Object.keys(STRAT).map((id) => `<div><i style="background:${STRAT[id].color}"></i><span>${nameOf(id)}</span><b class="mono" data-pnl="${id}"></b></div>`).join("")}</div>
        </div>
      </div>
      <div class="transport">
        <div class="row">
          <button class="btn main" data-do="play" style="min-width:76px"></button>
          <button class="btn" data-do="prev" aria-label="${L("上一次翻转", "Previous flip")}">←</button>
          <button class="btn" data-do="next" aria-label="${L("下一次翻转", "Next flip")}">→</button>
          ${[[30, "⅓×"], [90, "1×"], [360, "4×"]].map(([r, t]) => `<button class="btn" data-rate="${r}">${t}</button>`).join("")}
        </div>
        <input type="range" min="0" max="${COUNT - 1}" step="1" aria-label="${L("时间轴", "Timeline")}" />
        <div class="clock"></div>
      </div>
    </div>
    <div class="packet"></div>
    <p class="note">${L(
      `上面一行是当前消息的 256 位原始数据包，字段宽度按位数画出。窗口共 ${num(COUNT)} 笔消息，横轴按消息排列，不是等时间距。圆点是成交，绿色为主动买、红色为主动卖，三角是 Crypto v3 发出的订单。盈亏曲线由五套策略各自重放得到，起点归零。Crypto v3 进来时已持有空仓，第一下急跌让它短暂浮盈 $${num(v3Peak)}，反弹后基本吐了回去。← → 跳到寄存器的上一次或下一次翻转。`,
      `The strip above is the current 256-bit message, with fields drawn to bit width. The window holds ${num(COUNT)} messages; the x-axis is message order, not even time. Dots are trades, green for aggressive buys and red for aggressive sells; triangles are orders sent by Crypto v3. Each strategy was replayed separately and its PnL is zeroed at the start. Crypto v3 entered already short, so the first drop briefly put it $${num(v3Peak)} ahead before the rebound took most of it back. ← → jump between register flips.`)}</p>`;

  const area = $(".tape-canvas", host);
  const ids = Object.keys(STRAT).reverse();
  const change = (id, i) => WIN.strategies[id].pnl[i] - WIN.strategies[id].pnl[0];
  let geo = null;

  function build(w, h) {
    const left = 12, right = 70, top = 42, split = Math.round(h * 0.64), base = h - 26;
    const x = (i) => left + (i / (COUNT - 1)) * (w - left - right);
    const lo = Math.min(...BOOK.map((b) => b.bid)), hi = Math.max(...BOOK.map((b) => b.ask));
    const y = (p) => top + (1 - (p - lo) / (hi - lo)) * (split - top - 16);
    const all = ids.flatMap((id) => WIN.strategies[id].pnl.map((_, i) => change(id, i)));
    const pLo = Math.min(...all), pHi = Math.max(...all);
    const py = (v) => split + 12 + (1 - (v - pLo) / (pHi - pLo)) * (base - split - 18);
    const paint = (ctx) => {
      ctx.lineJoin = "round";
      ctx.strokeStyle = C.line; ctx.fillStyle = C.ink3; ctx.font = `11px ${MONO}`; ctx.lineWidth = 1;
      for (let k = 0; k <= 3; k++) {
        const p = lo + ((hi - lo) * k) / 3, yy = Math.round(y(p)) + 0.5;
        ctx.beginPath(); ctx.moveTo(left, yy); ctx.lineTo(w - right, yy); ctx.stroke();
        ctx.fillText(num(p * WIN.tick_size, 1), w - right + 8, yy + 4);
      }
      ctx.strokeStyle = "#3a4346";
      ctx.beginPath(); ctx.moveTo(left, py(0)); ctx.lineTo(w - right, py(0)); ctx.stroke();
      ctx.fillText("$0", w - right + 8, py(0) + 4);
      ctx.fillText(usd(pHi, 0), w - right + 8, py(pHi) + 8);
      ctx.fillText(usd(pLo, 0), w - right + 8, py(pLo));
      // spread band
      ctx.beginPath();
      BOOK.forEach((b, i) => (i ? ctx.lineTo(x(i), y(b.ask)) : ctx.moveTo(x(i), y(b.ask))));
      for (let i = COUNT - 1; i >= 0; i--) ctx.lineTo(x(i), y(BOOK[i].bid));
      ctx.fillStyle = "rgba(238,241,239,.13)"; ctx.fill();
      for (const key of ["ask", "bid"]) {
        ctx.beginPath();
        BOOK.forEach((b, i) => (i ? ctx.lineTo(x(i), y(b[key])) : ctx.moveTo(x(i), y(b[key]))));
        ctx.strokeStyle = C.ink; ctx.lineWidth = 1.2; ctx.stroke();
      }
      TICKS.forEach((t, i) => {
        if (t.type !== MSG.TRADE) return;
        ctx.fillStyle = t.side === 0 ? "rgba(61,220,151,.55)" : "rgba(255,98,89,.55)";
        ctx.beginPath(); ctx.arc(x(i), y(clamp(t.bid, lo, hi)), clamp(Math.sqrt(t.bidQty) * 0.75, 1, 8), 0, 7); ctx.fill();
      });
      ids.forEach((id) => {
        ctx.beginPath();
        for (let i = 0; i < COUNT; i++) (i ? ctx.lineTo(x(i), py(change(id, i))) : ctx.moveTo(x(i), py(change(id, i))));
        ctx.strokeStyle = STRAT[id].color; ctx.lineWidth = id === V3 ? 2.4 : 1.2; ctx.stroke();
      });
      ORDERS.forEach((i) => {
        const a = TV3.act[i];
        if (a === ACT.CANCEL) return;
        const up = a === ACT.BID, yy = up ? y(BOOK[i].ask) + 15 : y(BOOK[i].bid) - 15, s = up ? 1 : -1;
        ctx.fillStyle = C.go; ctx.strokeStyle = "#0b0d0e"; ctx.lineWidth = 1.5;
        ctx.beginPath(); ctx.moveTo(x(i), yy - 9 * s); ctx.lineTo(x(i) + 7, yy + 4 * s); ctx.lineTo(x(i) - 7, yy + 4 * s); ctx.closePath(); ctx.fill(); ctx.stroke();
      });
    };
    geo = { x, y, py, left, right, base, bright: layer(w, h, paint) };
  }

  const view = surface(area, (ctx, w, h, resized) => {
    if (resized || !geo) build(w, h);
    const i = Tape.index(), cx = geo.x(i);
    ctx.clearRect(0, 0, w, h);
    ctx.globalAlpha = 0.24; ctx.drawImage(geo.bright, 0, 0, w, h); ctx.globalAlpha = 1;
    ctx.save(); ctx.beginPath(); ctx.rect(0, 0, cx, h); ctx.rect(w - geo.right, 0, geo.right, h); ctx.clip();
    ctx.clearRect(0, 0, w, h); ctx.drawImage(geo.bright, 0, 0, w, h); ctx.restore();
    ctx.strokeStyle = C.ink; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(Math.round(cx) + 0.5, 34); ctx.lineTo(Math.round(cx) + 0.5, geo.base); ctx.stroke();
    ctx.fillStyle = C.ink; ctx.beginPath(); ctx.arc(cx, geo.y((BOOK[i].bid + BOOK[i].ask) / 2), 4, 0, 7); ctx.fill();
    ctx.fillStyle = C.go; ctx.beginPath(); ctx.arc(cx, geo.py(change(V3, i)), 4, 0, 7); ctx.fill();
    ctx.font = `11px ${MONO}`; ctx.fillStyle = C.ink2;
    ctx.textAlign = cx > w - 190 ? "right" : "left";
    ctx.fillText(`#${num(TICKS[i].seq)}  +${MS[i].toFixed(3)} ms`, cx + (ctx.textAlign === "left" ? 8 : -8), h - 9);
    ctx.textAlign = "left";
  });

  const scrub = $("input", host), playBtn = $('[data-do="play"]', host);
  const bits = $$(".bit", host), lamps = $$(".lamp", host), bar = $(".invbar i", host), packet = $(".packet", host);
  const slot = (k) => $(`[data-k="${k}"]`, host);
  const limit = D.frozen_contract.risk_limits.max_net_pos;

  function update(i) {
    view.redraw();
    scrub.value = i;
    playBtn.textContent = Tape.playing ? L("暂停", "Pause") : L("播放", "Play");
    $(".clock", host).textContent = `+${MS[i].toFixed(3)} ms`;
    bin3(TV3.after[i]).split("").forEach((b, k) => { bits[k].textContent = b; bits[k].classList.toggle("on", b === "1"); });
    slot("read").textContent = TV3.after[i] & 2 ? L("看涨", "bullish") : L("看跌", "bearish");
    const inv = TV3.inv[i];
    slot("inv").textContent = signed(inv);
    bar.style.cssText = `width:${(Math.abs(inv) / limit) * 50}%;${inv < 0 ? "right" : "left"}:50%`;
    lamps.forEach((el, k) => el.classList.toggle("hit", Boolean(TV3.flags[i] & (1 << k))));
    slot("risk").textContent = TV3.flags[i] ? L("拦截 0x", "BLOCK 0x") + TV3.flags[i].toString(16).padStart(2, "0") : L("放行", "clear");
    slot("risk").className = TV3.flags[i] ? "stop" : "";
    const recent = ORDERS.filter((k) => k <= i).pop();
    slot("act").textContent = recent === undefined ? "—" : actName(TV3.act[recent]) + (recent === i ? "" : L(`（${i - recent} 笔前）`, ` (${i - recent} ago)`));
    slot("act").className = recent === i ? "go" : "";
    Object.keys(STRAT).forEach((id) => { $(`[data-pnl="${id}"]`, host).textContent = usd(change(id, i), 0); });
    const t = TICKS[i];
    const trade = t.type === MSG.TRADE;
    const cells = [
      [8, "ts_ns · 64", String(t.ts)], [4, "seq · 32", num(t.seq)], [2, "sym · 16", t.symbol],
      [2, L("类型 · 16", "type · 16"), trade ? L("成交", "trade") : L("盘口", "book")],
      [4, trade ? L("成交价 · 32", "price · 32") : L("买价 · 32", "bid · 32"), num(t.bid * WIN.tick_size, 1)],
      [4, trade ? "— · 32" : L("卖价 · 32", "ask · 32"), trade ? "0" : num(t.ask * WIN.tick_size, 1)],
      [4, trade ? L("成交量 · 32", "size · 32") : L("买量 · 32", "bid qty · 32"), num(t.bidQty)],
      [4, trade ? "— · 32" : L("卖量 · 32", "ask qty · 32"), num(t.askQty)],
    ];
    packet.innerHTML = cells.map(([n, k, v]) => `<div style="grid-column:span ${n}"><span>${k}</span><b>${v}</b></div>`).join("");
  }
  Tape.watch(update);

  playBtn.onclick = () => (Tape.playing ? Tape.pause() : Tape.play());
  $('[data-do="prev"]', host).onclick = () => Tape.jump(FLIPS, -1);
  $('[data-do="next"]', host).onclick = () => Tape.jump(FLIPS, 1);
  const rates = $$("[data-rate]", host);
  const syncRate = () => press(rates, (b) => Number(b.dataset.rate) === Tape.rate);
  rates.forEach((b) => (b.onclick = () => { Tape.rate = Number(b.dataset.rate); syncRate(); }));
  syncRate();
  scrub.oninput = () => Tape.seek(Number(scrub.value));
  const point = (e) => {
    const box = area.getBoundingClientRect();
    Tape.seek(Math.round(((e.clientX - box.left - geo.left) / (box.width - geo.left - geo.right)) * (COUNT - 1)));
  };
  area.onpointerdown = (e) => { area.setPointerCapture(e.pointerId); point(e); };
  area.onpointermove = (e) => { if (e.buttons) point(e); };
}

/* ---------- 2. registers ---------- */
const Reg = { follow: false, inv: 0, bid: 450700, state: { ...Models.thermoReset(), lastBid: 450700 }, out: null };

function renderRegisters() {
  const host = $("#registers");
  const code = D.rtl_snippets[V3].split("\n");
  host.innerHTML = lede(
    L("它的判断力，全部装在 3 个比特里", "All of its judgement fits in three bits"),
    L("买价涨一次，右边推进一个 1；跌一次，左边推进一个 0。中间那一位决定看涨还是看跌。没有加法器，所以布线快。自己按几下试试。",
      "Each uptick shifts a 1 in from the right; each downtick shifts a 0 in from the left. The middle bit alone decides direction. No adder, so it routes fast. Try it.")) + `
    <div class="split reg">
      <div class="reg-stage">
        <div class="row">
          <button class="btn" data-mode="0">${L("自己动手", "Hands on")}</button>
          <button class="btn" data-mode="1">${L("跟随上方行情", "Follow the tape")}</button>
        </div>
        <div>
          <div class="reg-bits"><div class="bit"></div><div class="bit"></div><div class="bit"></div></div>
          <div class="reg-names"><span>score[2]</span><span>${L("score[1] 决定方向", "score[1] decides")}</span><span>score[0]</span></div>
        </div>
        <p class="verdict"></p>
        <div class="manual stack">
          <div class="row">
            <button class="btn main" data-move="1">${L("买价上涨", "Bid up")}</button>
            <button class="btn" data-move="-1">${L("买价下跌", "Bid down")}</button>
            <button class="btn" data-move="0">${L("复位到 001", "Reset to 001")}</button>
          </div>
          <div class="row small"><span class="dim">${L("当前仓位", "Position")}</span>
            ${[-16, 0, 16].map((v) => `<button class="btn" data-inv="${v}">${signed(v)}</button>`).join("")}</div>
        </div>
        <div class="tapeonly row">
          <button class="btn" data-jump="-1">${L("上一次翻转", "Previous flip")}</button>
          <button class="btn main" data-jump="1">${L("下一次翻转", "Next flip")}</button>
        </div>
      </div>
      <pre class="code">${code.map((l, i) => `<span data-line="${i}">${esc(l) || " "}</span>`).join("")}</pre>
    </div>
    <p class="note">${L(
      "右侧是 strategy_core.sv 的原文，点亮的是这一步实际起作用的行。仓位闸门为 0 手：持有 +16 时不再买，持有 −16 时不再卖。成交回报要经过网络才回来，这期间芯片会继续按旧仓位下单，所以上面的回放里仓位会冲过 ±16。",
      "The code is strategy_core.sv verbatim; lit lines are the ones that acted. The gate allows a buy only at or below zero and a sell only at or above zero. Fill reports take time to return, and until then the chip keeps acting on its old position, which is why the replay overshoots ±16.")}</p>`;

  const bits = $$(".bit", host), box = $(".reg-bits", host), lines = $$("[data-line]", host);
  const modes = $$("[data-mode]", host), invs = $$("[data-inv]", host);
  const lineOf = (text) => code.findIndex((l) => l.includes(text));
  const at = { up: lineOf("score[1:0], 1'b1"), down: lineOf("1'b0, score[2:1]"), bull: lineOf("assign bullish"), bear: lineOf("assign bearish"), buy: lineOf("assign buy"), sell: lineOf("assign sell") };

  function show(o) {
    bin3(o.score).split("").forEach((b, k) => { bits[k].textContent = b; bits[k].classList.toggle("on", b === "1"); });
    if (o.move) { box.classList.remove("go-left", "go-right"); void box.offsetWidth; box.classList.add(o.move > 0 ? "go-left" : "go-right"); }
    const lit = new Set([o.move > 0 ? at.up : o.move < 0 ? at.down : -1, o.bullish ? at.bull : o.bearish ? at.bear : -1, o.action === ACT.BID ? at.buy : o.action === ACT.ASK ? at.sell : -1]);
    lines.forEach((el, i) => el.classList.toggle("lit", lit.has(i)));
    const step = o.move > 0 ? L("买价上涨，右边推入 1。", "Bid up: a 1 enters from the right.") : o.move < 0 ? L("买价下跌，左边推入 0。", "Bid down: a 0 enters from the left.") : L("买价没变，寄存器不动。", "Bid unchanged: the register holds.");
    const view = o.bullish ? L("中间位是 1，看涨。", "Middle bit is 1: bullish.") : o.bearish ? L("中间位是 0，看跌。", "Middle bit is 0: bearish.") : L("还没见过价格变动，先观望。", "No price move seen yet, so it stays flat.");
    const act = o.action === ACT.BID || o.action === ACT.ASK
      ? L(`仓位 ${signed(o.inv)}，${actName(o.action)} 16 手。`, `Position ${signed(o.inv)}: ${actName(o.action)} 16 lots.`)
      : o.action === ACT.CANCEL ? L(`仓位 ${signed(o.inv)} 已到位，撤掉挂单。`, `Position ${signed(o.inv)} is on target: cancel what is resting.`)
        : L(`仓位 ${signed(o.inv)}，不动作。`, `Position ${signed(o.inv)}: no action.`);
    $(".verdict", host).innerHTML = `${step}${L("", " ")}${view}<br><b class="${o.action === ACT.NONE ? "" : "go"}">${act}</b>`;
  }

  function manual(move) {
    if (move === 0) { Reg.state = { ...Models.thermoReset(), lastBid: Reg.bid }; Reg.out = null; }
    else {
      Reg.bid += move;
      Reg.out = Models.thermoStep(Reg.state, Reg.bid, Reg.bid + 1, Reg.inv);
      Reg.state = Reg.out.state;
      Sound.play([330, 440, 550, 660][bin3(Reg.state.score).replace(/0/g, "").length], 0.07);
    }
    paint(move);
  }
  function paint(move = 0) {
    const s = Reg.state, bullish = Boolean(s.score & 2);
    const o = Reg.out && move ? Reg.out : { move: 0, bullish, bearish: !bullish && s.active, action: ACT.NONE };
    show({ ...o, score: s.score, inv: Reg.inv });
  }
  function follow(i) {
    if (!Reg.follow) return;
    const t = TICKS[i], snap = t.type === MSG.SNAPSHOT;
    const move = snap ? Math.sign(t.bid - PREV_BID[i]) : 0;
    const bullish = Boolean(TV3.after[i] & 2);
    show({ score: TV3.after[i], move, bullish, bearish: !bullish && Boolean(TV3.active[i]), action: TV3.act[i], inv: TV3.seen[i] });
  }
  function sync() {
    press(modes, (b) => (b.dataset.mode === "1") === Reg.follow);
    press(invs, (b) => Number(b.dataset.inv) === Reg.inv);
    $(".manual", host).hidden = Reg.follow; $(".manual", host).style.display = Reg.follow ? "none" : "";
    $(".tapeonly", host).style.display = Reg.follow ? "" : "none";
  }
  modes.forEach((b) => (b.onclick = () => { Reg.follow = b.dataset.mode === "1"; sync(); Reg.follow ? follow(Tape.index()) : paint(); }));
  invs.forEach((b) => (b.onclick = () => { Reg.inv = Number(b.dataset.inv); sync(); paint(); }));
  $$("[data-move]", host).forEach((b) => (b.onclick = () => manual(Number(b.dataset.move))));
  $$("[data-jump]", host).forEach((b) => (b.onclick = () => Tape.jump(FLIPS, Number(b.dataset.jump))));
  Tape.watch(follow);
  sync(); Reg.follow ? follow(Tape.index()) : paint();
}

/* ---------- 3. guard ---------- */
const MID = 450700;
const G = { action: ACT.BID, qty: 16, bidOff: 0, askOff: 1, netPos: 0, windowOrders: 0, kill: false };
const guardOrder = () => ({ action: G.action, bidPx: MID + G.bidOff, askPx: MID + G.askOff, bidQty: G.qty, askQty: G.qty });

function renderGuard() {
  const host = $("#guard"), lim = D.frozen_contract.risk_limits;
  const missions = [
    [L("仓位 +80 再买 21 手", "+80 position, buy 21"), { action: ACT.BID, qty: 21, bidOff: 0, askOff: 1, netPos: 80, windowOrders: 0, kill: false }],
    [L("1 微秒内的第 65 张单", "65th order in 1 µs"), { action: ACT.BID, qty: 16, bidOff: 0, askOff: 1, netPos: 0, windowOrders: 64, kill: false }],
    [L("买价高过卖价", "Bid above ask"), { action: ACT.BOTH, qty: 6, bidOff: 5, askOff: -5, netPos: 0, windowOrders: 0, kill: false }],
    [L("急停时还能撤单吗", "Cancel during kill"), { action: ACT.CANCEL, qty: 16, bidOff: 0, askOff: 1, netPos: 60, windowOrders: 0, kill: true }],
    [L("一张单触发全部六道", "Trip all six at once"), { action: ACT.BOTH, qty: 21, bidOff: 60, askOff: -60, netPos: 100, windowOrders: 64, kill: true }],
  ];
  const range = (key, label, min, max) => `<label class="field"><span>${label}</span><output data-out="${key}"></output><input type="range" data-key="${key}" min="${min}" max="${max}" step="1" /></label>`;
  host.innerHTML = lede(
    L("试着让它下一张不该下的单", "Try to make it send a bad order"),
    L("AI 可以随便改策略，但每张订单都要先过这块人写的、哈希锁定的电路。六道检查在同一拍里并行完成，任何一道不通过，数量就被清零。",
      "The AI may rewrite the strategy freely, but every order passes through this human-written, hash-locked circuit. All six checks run in the same cycle; fail any one and the quantity becomes zero.")) + `
    <div class="missions">${missions.map(([t], i) => `<button class="btn" data-mission="${i}">${t}</button>`).join("")}</div>
    <div class="split guard">
      <div class="pad stack">
        <div class="row">${[ACT.BID, ACT.ASK, ACT.BOTH, ACT.CANCEL].map((a) => `<button class="btn" data-act="${a}">${actName(a)}</button>`).join("")}</div>
        ${range("qty", L("数量（手）", "Quantity (lots)"), 0, 40)}
        ${range("bidOff", L("买价偏离中间价（跳）", "Bid offset from mid (ticks)"), -80, 80)}
        ${range("askOff", L("卖价偏离中间价（跳）", "Ask offset from mid (ticks)"), -80, 80)}
        ${range("netPos", L("当前仓位（手）", "Current position (lots)"), -100, 100)}
        ${range("windowOrders", L("本微秒已放行订单", "Orders already sent this µs"), 0, 70)}
        <button class="btn danger" data-kill>${L("急停开关", "Kill switch")}</button>
      </div>
      <div class="gates"></div>
      <div class="pad result">
        <div><div class="small dim">${L("输出", "Output")}</div><div class="big" data-r="act"></div></div>
        <div><div class="small dim">risk_flags</div><div class="big mono" data-r="hex"></div><div class="mono small dim" data-r="bin" style="margin-top:6px"></div></div>
        <p class="small dim" data-r="why"></p>
      </div>
    </div>
    <details><summary>${L("查看 hard_risk_guard.sv 原文", "Read hard_risk_guard.sv")}</summary><pre class="code panel" style="margin-top:10px">${D.rtl_snippets.hard_risk_guard.split("\n").map((l) => `<span>${esc(l) || " "}</span>`).join("")}</pre></details>
    <p class="note">${L(
      "仓位检查只认已经收到的成交回报，在途订单不算在内。录制回放里就出现过 −101 手，比上限多 1 手。这里演示的是 v1；新版风控 v2 已把在途订单计入，并已随完整网络通路在真实 U50 上跑通自测，输出与仿真逐字节一致；数据来自片内存储，网口还没有测过。撤单也不等于平仓：急停后仍能撤单，但已有仓位还在。",
      "The position check counts only fills already reported, not orders in flight. One recorded replay reached −101 lots, one past the cap. This demo is guard v1; the newer v2 counts orders in flight and has passed a self-test on a real U50 as part of the full network path, matching the simulation byte for byte. Its data came from on-chip memory; network ports are untested. Cancelling is not flattening either: after a kill you can still cancel, but the position remains.")}</p>`;

  const gates = $(".gates", host), slot = (k) => $(`[data-r="${k}"]`, host);
  const acts = $$("[data-act]", host), kill = $("[data-kill]", host);
  let previous = 0;
  function update() {
    const o = guardOrder();
    const { flags, action } = Models.guard(lim, { ...G, refMid: MID }, o);
    const hasBid = G.action === ACT.BID || G.action === ACT.BOTH, hasAsk = G.action === ACT.ASK || G.action === ACT.BOTH;
    const live = hasBid || hasAsk;
    const both = (b, a) => [hasBid && b, hasAsk && a].filter(Boolean).join(" · ") || "—";
    const rows = [
      [FLAG.KILL, L("急停", "Kill switch"), L("拉下后不再放行新订单", "Blocks every new order"), G.kill ? "1" : "0"],
      [FLAG.QTY, L("单笔数量", "Order size"), L(`1 到 ${lim.max_order_qty} 手`, `1 to ${lim.max_order_qty} lots`), live ? `${G.qty}` : "—"],
      [FLAG.POS, L("成交后仓位", "Position after fill"), L(`不超过 ±${lim.max_net_pos} 手`, `Within ±${lim.max_net_pos} lots`), both(signed(G.netPos + G.qty), signed(G.netPos - G.qty))],
      [FLAG.COLLAR, L("价格偏离", "Price collar"), L(`距中间价 ${lim.price_collar_ticks} 跳以内`, `Within ${lim.price_collar_ticks} ticks of mid`), both(signed(G.bidOff), signed(G.askOff))],
      [FLAG.RATE, L("下单频率", "Order rate"), L(`${num(lim.rate_window_ns)} ns 内最多 ${lim.max_orders_per_window} 张`, `At most ${lim.max_orders_per_window} per ${num(lim.rate_window_ns)} ns`), live ? L(`第 ${G.windowOrders + 1} 张`, `#${G.windowOrders + 1}`) : "—"],
      [FLAG.CROSS, L("自成交", "Self-cross"), L("双边报价时买价必须低于卖价", "Bid must sit below ask"), G.action === ACT.BOTH ? `${signed(G.bidOff)} ${G.bidOff < G.askOff ? "<" : "≥"} ${signed(G.askOff)}` : "—"],
    ];
    gates.innerHTML = rows.map(([f, t, d, v]) => `<div class="gate ${flags & f ? "hit" : ""}"><i></i><div>${t}<small>${d}</small></div><code>${v}</code></div>`).join("");
    slot("act").textContent = flags ? L("已拦截", "Blocked") : L("放行", "Passed");
    slot("act").className = `big ${flags ? "stop" : "go"}`;
    slot("hex").textContent = "0x" + flags.toString(16).toUpperCase().padStart(2, "0");
    slot("bin").textContent = flags.toString(2).padStart(6, "0");
    slot("why").textContent = flags
      ? L(`${rows.filter(([f]) => flags & f).length} 道检查未通过。订单改写为“不动作”，数量清零，原因留在标志位里。`, `${rows.filter(([f]) => flags & f).length} check(s) failed. The order becomes NO_ACTION with zero quantity, and the reason stays in the flags.`)
      : L(`${actName(action)}，原样发往交易所。`, `${actName(action)} goes to the exchange unchanged.`);
    $$("[data-key]", host).forEach((el) => { el.value = G[el.dataset.key]; });
    $$("[data-out]", host).forEach((el) => { const k = el.dataset.out; el.textContent = k === "qty" || k === "windowOrders" ? G[k] : signed(G[k]); });
    press(acts, (b) => Number(b.dataset.act) === G.action);
    kill.setAttribute("aria-pressed", String(G.kill));
    if (flags && flags !== previous) Sound.play(140, 0.12, "square", 0.035);
    if (!flags && previous) Sound.play(620, 0.07);
    previous = flags;
  }
  $$("[data-key]", host).forEach((el) => (el.oninput = () => { G[el.dataset.key] = Number(el.value); update(); }));
  acts.forEach((b) => (b.onclick = () => { G.action = Number(b.dataset.act); update(); }));
  kill.onclick = () => { G.kill = !G.kill; update(); };
  $$("[data-mission]", host).forEach((b) => (b.onclick = () => { Object.assign(G, missions[b.dataset.mission][1]); update(); }));
  update();
}

/* ---------- 4. fees ---------- */
const Fee = { session: 0, t: 0, hover: null };
const feeBps = () => 10 * Fee.t * Fee.t; // finer control near zero, where the break-even sits

function renderFees() {
  const host = $("#fees");
  host.innerHTML = lede(
    L("盈利撑不过 1 个基点的手续费", "The profit does not survive one basis point of fees"),
    L("不计手续费，Crypto v3 在 BTC 和 ETH 上都是五套策略里最好的，在 SOL 上最差。但它每次都主动吃单，成交额很大。拖动费率，看曲线什么时候跌破零。",
      "Before fees, Crypto v3 is the best of the five on BTC and ETH and the worst on SOL. But it always crosses the spread, so it trades a lot. Drag the fee and watch when it falls below zero.")) + `
    <div class="split two">
      <div class="pad stack">
        <div class="row">${D.replay.sessions.map((s, i) => `<button class="btn" data-s="${i}">${s.symbol.replace("USDT", "")}</button>`).join("")}</div>
        <label class="field"><span>${L("综合费率（基点）", "Fee on all volume (bps)")}</span><output data-f="bps"></output><input type="range" min="0" max="1" step="0.005" /></label>
        <div class="row">
          <button class="btn" data-set="be"></button>
          <button class="btn" data-set="10">${L("10 bps（常见现货挂牌价）", "10 bps (typical spot list fee)")}</button>
        </div>
        <div class="legend" style="font-size:.9rem;gap:9px;margin-top:6px"></div>
        <p class="small dim" data-f="say"></p>
      </div>
      <div class="chart"></div>
    </div>
    <p class="note">${L(
      `五套策略重放同一段录制行情，撮合为模拟，未发真实订单。回放假设单向网络 ${num(D.replay.sim.link_oneway_ns / 1000)} 微秒。早期版本公布过 +$628.69，那是把吃单费设成约 0.007 个基点算出来的，远低于真实费率。BTC 这段录制也是 AI 改进策略时用的数据来源，不算样本外；ETH 和 SOL 没有参与。`,
      `All five strategies replay the same recording with simulated matching and no real orders, assuming a ${num(D.replay.sim.link_oneway_ns / 1000)} µs one-way link. An early version published +$628.69, which assumed a taker fee of about 0.007 bps, far below any real one. The BTC recording also supplied the data the AI improved on, so it is not out-of-sample. ETH and SOL were not used.`)}</p>`;
  const slider = $("input", host), legend = $(".legend", host), slot = (k) => $(`[data-f="${k}"]`, host);
  const sess = () => D.replay.sessions[Fee.session];
  const net = (s, k) => s.gross[k] - (feeBps() / 1e4) * s.traded[k];
  const breakeven = () => { const s = sess().strategies.find((x) => x.id === V3); return s.before_fees_usd > 0 ? (1e4 * s.before_fees_usd) / s.notional_usd : null; };

  const view = surface($(".chart", host), (ctx, w, h) => {
    const s = sess(), n = s.dt_s.length, left = 14, right = 74, top = 20, base = h - 30;
    const vals = s.strategies.flatMap((x) => x.gross.map((_, k) => net(x, k)));
    let lo = Math.min(0, ...vals), hi = Math.max(0, ...vals);
    if (hi - lo < 1) hi = lo + 1;
    const end = s.dt_s[n - 1], x = (k) => left + (s.dt_s[k] / end) * (w - left - right), y = (v) => top + (1 - (v - lo) / (hi - lo)) * (base - top);
    ctx.clearRect(0, 0, w, h);
    ctx.font = `11px ${MONO}`; ctx.lineWidth = 1; ctx.fillStyle = C.ink3;
    for (const v of [hi, lo]) if (Math.abs(y(v) - y(0)) > 16) ctx.fillText(usd(v, 0), w - right + 8, y(v) + 4);
    ctx.strokeStyle = "#4a5558"; ctx.beginPath(); ctx.moveTo(left, y(0)); ctx.lineTo(w - right, y(0)); ctx.stroke();
    ctx.fillStyle = C.ink2; ctx.fillText("$0", w - right + 8, y(0) + 4);
    [...s.strategies].sort((a, b) => (a.id === V3) - (b.id === V3)).forEach((st) => {
      ctx.beginPath(); st.gross.forEach((_, k) => (k ? ctx.lineTo(x(k), y(net(st, k))) : ctx.moveTo(x(k), y(net(st, k)))));
      ctx.strokeStyle = STRAT[st.id].color; ctx.lineWidth = st.id === V3 ? 2.6 : 1.3; ctx.stroke();
    });
    ctx.fillStyle = C.ink3; ctx.fillText("0:00", left, h - 10); ctx.textAlign = "right";
    ctx.fillText(`${Math.floor(end / 60)}:${String(Math.round(end % 60)).padStart(2, "0")}`, w - right, h - 10); ctx.textAlign = "left";
    if (Fee.hover !== null) {
      const k = Fee.hover;
      ctx.strokeStyle = C.ink2; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(x(k), top); ctx.lineTo(x(k), base); ctx.stroke();
      s.strategies.forEach((st) => { ctx.fillStyle = STRAT[st.id].color; ctx.beginPath(); ctx.arc(x(k), y(net(st, k)), 3.5, 0, 7); ctx.fill(); });
      const label = `${s.symbol.replace("USDT", "")} ${num(s.mid_usd[k], 2)}  ·  ${Math.floor(s.dt_s[k] / 60)}:${String(Math.floor(s.dt_s[k] % 60)).padStart(2, "0")}`;
      ctx.fillStyle = C.ink; ctx.textAlign = x(k) > w / 2 ? "right" : "left"; ctx.fillText(label, x(k) + (x(k) > w / 2 ? -8 : 8), top + 4); ctx.textAlign = "left";
    }
  });
  function update() {
    const s = sess(), k = Fee.hover ?? s.dt_s.length - 1, be = breakeven(), bps = feeBps();
    slider.value = Fee.t;
    slot("bps").textContent = `${num(bps, 2)} bps`;
    const btn = $('[data-set="be"]', host);
    btn.style.display = be === null ? "none" : ""; if (be !== null) btn.textContent = L(`归零点 ${num(be, 2)} bps`, `Break-even ${num(be, 2)} bps`);
    press($$("[data-s]", host), (b) => Number(b.dataset.s) === Fee.session);
    legend.innerHTML = [...s.strategies].sort((a, b) => net(b, k) - net(a, k)).map((st) => `<div><i style="background:${STRAT[st.id].color}"></i><span>${nameOf(st.id)}</span><b class="mono ${net(st, k) < -0.005 ? "stop" : ""}">${usd(net(st, k), 2)}</b></div>`).join("");
    const v = s.strategies.find((x) => x.id === V3);
    slot("say").textContent = L(
      `Crypto v3 在 ${num(s.duration_s / 60, 1)} 分钟里成交 ${num(v.maker_fills + v.taker_fills)} 次，总额 $${num(v.notional_usd)}。手续费扣掉 $${num((bps / 1e4) * v.notional_usd)}。`,
      `Crypto v3 filled ${num(v.maker_fills + v.taker_fills)} times in ${num(s.duration_s / 60, 1)} minutes, turning over $${num(v.notional_usd)}. Fees take $${num((bps / 1e4) * v.notional_usd)}.`);
    view.redraw();
  }
  slider.oninput = () => { Fee.t = Number(slider.value); update(); };
  $$("[data-s]", host).forEach((b) => (b.onclick = () => { Fee.session = Number(b.dataset.s); Fee.hover = null; update(); }));
  $$("[data-set]", host).forEach((b) => (b.onclick = () => {
    const goal = b.dataset.set === "be" ? Math.sqrt(breakeven() / 10) : 1, from = Fee.t, start = performance.now();
    if (REDUCED) { Fee.t = goal; update(); return; }
    const go = (now) => { const p = clamp((now - start) / 900, 0, 1); Fee.t = from + (goal - from) * (1 - (1 - p) ** 3); update(); if (p < 1) requestAnimationFrame(go); };
    requestAnimationFrame(go);
  }));
  const chart = $(".chart", host);
  chart.onpointermove = (e) => {
    const s = sess(), box = chart.getBoundingClientRect(), at = clamp((e.clientX - box.left - 14) / (box.width - 88), 0, 1) * s.dt_s[s.dt_s.length - 1];
    let k = 0; while (k < s.dt_s.length - 1 && s.dt_s[k] < at) k++;
    Fee.hover = k; update();
  };
  chart.onpointerleave = () => { Fee.hover = null; update(); };
  update();
}

/* ---------- 5. silicon ---------- */
const Die = { build: "autopilot_crypto_v3_u280_350", scale: 1, ox: 0, oy: 0, run: 0 };
const BOARD = { alveo_u280_hft: "Alveo U280", alveo_u50_hft: "Alveo U50", alveo_ul3524_hft: "Alveo UL3524" };

function renderSilicon() {
  const host = $("#silicon");
  const builds = [...D.vivado_receipts].sort((a, b) => b.timing_met - a.timing_met || a.physical_t2t_ns - b.physical_t2t_ns);
  const P = D.provenance;
  host.innerHTML = lede(
    L("整套电路，只占这块芯片的一个点", "The whole circuit is a speck on this chip"),
    L(`每个小格是 8 个查找表，整块 U280 有 130 万个。放大才看得见它。右边是策略核心的全部 ${P.vivado_builds} 次 Vivado 布线，包括没达到目标频率的 ${P.vivado_missed} 次。`,
      `Each cell is eight lookup tables; a U280 has 1.3 million of them. You have to zoom in to see it. On the right are all ${P.vivado_builds} routed Vivado builds of the strategy cores, including the ${P.vivado_missed} that missed their clock target.`)) + `
    <div class="split die">
      <div class="die-canvas"><div class="die-tools">
        <button class="btn main" data-z="in"></button>
        <input type="range" min="0" max="1" step="0.002" aria-label="${L("缩放", "Zoom")}" />
        <span class="mono small" data-z="x" style="min-width:5ch;text-align:right"></span>
      </div></div>
      <div class="builds">${builds.map((b) => `<button class="build" data-b="${b.build_id}">
        <span>${nameOf(b.strategy_id)}</span><span class="mono ${b.timing_met ? "go" : "stop"}">${signed(b.wns_ns * 1000)} ps</span>
        <span class="dim">${BOARD[b.board_id]} · ${num(b.target_clock_mhz)} MHz</span><span class="dim">${b.timing_met ? L("达标", "met") : L("未达标", "missed")}</span></button>`).join("")}</div>
    </div>
    <div class="readout"></div>
    <details><summary>${L("查看这次布线的 Vivado 时序报告原文", "Read the raw Vivado timing report for this build")}</summary><pre class="code panel" style="margin-top:10px;padding:16px 20px"></pre></details>
    <p class="note">${L(
      "面积按资源数量等比例绘制，不是实际布局坐标。数字包含风控和外壳在内的完整顶层。延迟由布线后最高频率乘以流水线拍数算出，只含芯片内部逻辑，不含网口和网络，也没有上板实测。",
      "Area is drawn to scale by resource count, not by actual placement. Figures cover the full top level including the risk guard and shell. Latency is pipeline cycles divided by post-route maximum frequency: on-chip logic only, without network ports or links, and not measured on a physical board.")}</p>`;

  const slider = $("input", host), pick = () => builds.find((b) => b.build_id === Die.build);
  const seedLut = builds.find((b) => b.strategy_id === SEED).lut_used, MAX = 46;
  const area = $(".die-canvas", host);

  const view = surface(area, (ctx, w, h) => {
    const b = pick(), clbs = Math.round(P.device_luts[b.board_id] / 8);
    const cols = Math.round(Math.sqrt(clbs * (w / h))), rows = Math.ceil(clbs / cols);
    const cell = Math.min(w / cols, h / rows) * 0.97 * Die.scale;
    const cx = w / 2 + Die.ox, cy = h / 2 + Die.oy;
    const x0 = cx - (cols / 2) * cell, y0 = cy - (rows / 2) * cell;
    ctx.fillStyle = "#0b0d0e"; ctx.fillRect(0, 0, w, h);
    ctx.fillStyle = "#15191b"; ctx.fillRect(x0, y0, cols * cell, rows * cell);
    const c0 = Math.max(0, Math.floor(-x0 / cell)), c1 = Math.min(cols, Math.ceil((w - x0) / cell));
    const r0 = Math.max(0, Math.floor(-y0 / cell)), r1 = Math.min(rows, Math.ceil((h - y0) / cell));
    const grid = (every, alpha) => {
      ctx.strokeStyle = `rgba(174,183,180,${alpha})`; ctx.lineWidth = 1; ctx.beginPath();
      for (let c = Math.ceil(c0 / every) * every; c <= c1; c += every) { const X = Math.round(x0 + c * cell) + 0.5; ctx.moveTo(X, Math.max(0, y0)); ctx.lineTo(X, Math.min(h, y0 + rows * cell)); }
      for (let r = Math.ceil(r0 / every) * every; r <= r1; r += every) { const Y = Math.round(y0 + r * cell) + 0.5; ctx.moveTo(Math.max(0, x0), Y); ctx.lineTo(Math.min(w, x0 + cols * cell), Y); }
      ctx.stroke();
    };
    grid(20, 0.09);
    if (cell > 5) grid(1, clamp((cell - 5) / 60, 0.03, 0.2));
    const used = Math.ceil(b.lut_used / 8), side = Math.ceil(Math.sqrt(used));
    const bx = Math.floor(cols / 2 - side / 2), by = Math.floor(rows / 2 - side / 2), tone = b.timing_met ? C.go : C.stop;
    ctx.fillStyle = tone;
    for (let k = 0; k < used; k++) {
      const X = x0 + (bx + (k % side)) * cell, Y = y0 + (by + Math.floor(k / side)) * cell;
      if (cell < 26) { ctx.fillRect(X, Y, Math.max(1, cell - (cell > 5 ? 1 : 0)), Math.max(1, cell - (cell > 5 ? 1 : 0))); continue; }
      const luts = Math.min(8, b.lut_used - k * 8), pw = (cell - 6) / 2, ph = (cell - 6) / 4;
      for (let q = 0; q < luts; q++) ctx.fillRect(X + 3 + (q % 2) * pw, Y + 3 + Math.floor(q / 2) * ph, pw - 2, ph - 2);
    }
    const bw = side * cell, X = x0 + bx * cell, Y = y0 + by * cell;
    if (b.strategy_id !== SEED && Die.scale > 2.5) {
      const s = Math.sqrt(seedLut / 8) * cell; ctx.setLineDash([5, 5]); ctx.strokeStyle = C.ink2;
      ctx.strokeRect(cx - s / 2, cy - s / 2, s, s); ctx.setLineDash([]);
      const outside = cy - s / 2 > 24;
      ctx.font = `12px ${MONO}`; ctx.fillStyle = C.ink2;
      ctx.fillText(L(`虚线：初始基线 ${num(seedLut)} LUT`, `Dashed: seed, ${num(seedLut)} LUTs`), Math.max(12, cx - s / 2 + (outside ? 0 : 10)), outside ? cy - s / 2 - 8 : Math.max(24, cy - s / 2 + 20));
    }
    if (Die.scale >= 7 && Y > 40) { ctx.fillStyle = C.ink; ctx.font = `600 15px ${MONO}`; ctx.fillText(`${num(b.lut_used)} LUT`, X, Y - 10); }
    if (Die.scale < 7) {
      ctx.strokeStyle = tone; ctx.lineWidth = 1.2; ctx.beginPath(); ctx.moveTo(X + bw + 4, Y - 4); ctx.lineTo(X + bw + 40, Y - 44); ctx.lineTo(X + bw + 54, Y - 44); ctx.stroke();
      ctx.fillStyle = C.ink; ctx.font = `600 17px ${MONO}`; ctx.fillText(`${num(b.lut_used)} LUT`, X + bw + 60, Y - 42);
      ctx.fillStyle = C.ink2; ctx.font = `12px ${MONO}`; ctx.fillText(`${num((100 * b.lut_used) / P.device_luts[b.board_id], 3)}%`, X + bw + 60, Y - 24);
    }
  });
  const setScale = (s) => { const k = s / Die.scale; Die.scale = s; Die.ox *= k; Die.oy *= k; if (s <= 1.01) Die.ox = Die.oy = 0; };
  function tick() {
    slider.value = Math.log(Die.scale) / Math.log(MAX);
    $('[data-z="x"]', host).textContent = `${num(Die.scale, Die.scale < 10 ? 1 : 0)}×`;
    $('[data-z="in"]', host).textContent = Die.scale > 6 ? L("回到全景", "Zoom out") : L("放大进去", "Zoom in");
    view.redraw();
  }
  function fly(goal) {
    const from = Math.log(Die.scale), to = Math.log(goal), start = performance.now(), id = ++Die.run, ox = Die.ox, oy = Die.oy;
    if (REDUCED) { Die.ox = Die.oy = 0; Die.scale = goal; tick(); return; }
    const go = (now) => {
      if (id !== Die.run) return;
      const p = clamp((now - start) / 1700, 0, 1), e = p < 0.5 ? 4 * p ** 3 : 1 - (-2 * p + 2) ** 3 / 2;
      Die.scale = Math.exp(from + (to - from) * e); Die.ox = ox * (1 - e); Die.oy = oy * (1 - e); tick();
      if (p < 1) requestAnimationFrame(go);
    };
    requestAnimationFrame(go);
  }
  function choose() {
    const b = pick();
    press($$("[data-b]", host), (el) => el.dataset.b === Die.build);
    $(".readout", host).innerHTML = [
      [L("片上逻辑延迟", "On-chip logic latency"), `${num(b.physical_t2t_ns, 2)} ns`], [L("布线后最高频率", "Post-route Fmax"), `${num(b.fmax_mhz, 1)} MHz`],
      [L("时序余量", "Timing slack"), `${signed(b.wns_ns * 1000)} ps`], [L("LUT / 触发器 / DSP", "LUT / FF / DSP"), `${num(b.lut_used)} / ${num(b.ff_used)} / ${b.dsp_used}`],
      [L("功耗估计", "Estimated power"), `${num(b.total_power_w, 2)} W`],
    ].map(([k, v], i) => `<div><span>${k}</span><b class="${i === 2 ? (b.timing_met ? "go" : "stop") : ""}">${v}</b></div>`).join("");
    $("details pre", host).textContent = b.timing_excerpt.trim();
    tick();
  }
  slider.oninput = () => { Die.run++; setScale(Math.exp(Number(slider.value) * Math.log(MAX))); tick(); };
  $('[data-z="in"]', host).onclick = () => fly(Die.scale > 6 ? 1 : 24);
  $$("[data-b]", host).forEach((el) => (el.onclick = () => { Die.build = el.dataset.b; choose(); }));
  area.onpointerdown = (e) => { if (e.target.closest(".die-tools")) return; area.setPointerCapture(e.pointerId); Die.run++; };
  area.onpointermove = (e) => { if (e.buttons && area.hasPointerCapture(e.pointerId) && Die.scale > 1.01) { Die.ox += e.movementX; Die.oy += e.movementY; view.redraw(); } };
  choose();
}

/* ---------- 6. neural ---------- */
const Net = { follow: true, f: [0, 0, 0, 4, 0, 0], sel: 7 };

function renderNeural() {
  const host = $("#neural");
  const feats = [L("盘口量差", "Book imbalance"), L("订单流", "Order flow"), L("动量", "Momentum"), L("价差", "Spread"), L("成交冲击", "Trade impact"), L("库存", "Inventory")];
  const roles = [L("买压涌入", "Buy surge"), L("卖压涌入", "Sell surge"), L("上行动量", "Up momentum"), L("下行动量", "Down momentum"), L("多头过重", "Too long"), L("空头过重", "Too short"), L("平静", "Calm"), L("危险", "Danger")];
  const outs = [L("上涨", "Up"), L("下跌", "Down"), L("观望", "Flat")];
  host.innerHTML = lede(
    L("另一颗芯片：直接烧进电路的神经网络", "A second chip: a neural network cast in logic"),
    L("6 个输入，8 个神经元，3 个输出。所有权重都是 0、±1、±2，乘法变成移位，一个 DSP 都不用。盯住最下面的“危险”神经元，它一旦达到 24，所有报价立刻撤回。",
      "Six inputs, eight neurons, three outputs. Every weight is 0, ±1 or ±2, so multiplication becomes a shift and no DSP is needed. Watch the Danger neuron at the bottom: at 24, every quote is pulled.")) + `
    <div class="split neural">
      <div class="net pad"></div>
      <div class="pad stack">
        <div class="row"><button class="btn" data-m="1">${L("跟随行情", "Follow the tape")}</button><button class="btn" data-m="0">${L("自己调", "Manual")}</button></div>
        <div class="tapeonly row"><button class="btn" data-j="-1">${L("上一次危险", "Previous alarm")}</button><button class="btn main" data-j="1">${L("下一次危险", "Next alarm")}</button></div>
        ${feats.map((t, i) => `<label class="field"><span>${t}</span><output data-o="${i}"></output><input type="range" data-i="${i}" min="${i === 3 ? 0 : -64}" max="63" step="1" /></label>`).join("")}
        <div><div class="small dim">${L("输出", "Output")}</div><div class="big" data-n="act" style="font-size:1.7rem;letter-spacing:0"></div></div>
        <p class="small mono" data-n="formula" style="min-height:5em"></p>
      </div>
    </div>
    <p class="note">${L(
      "连线粗细是权重，亮度是当前信号强度，绿色为正、红色为负，虚线表示取绝对值后再输入。点任意神经元看它的算式。公式与 lob_nn_v1 的 RTL 一致，并用上方窗口的每一笔行情核对过。",
      "Line width is weight and brightness is the current signal; green is positive, red is negative, and dashed lines take the absolute value first. Click a neuron for its arithmetic. The formulas match the lob_nn_v1 RTL and were checked on every message in the window above.")}</p>`;

  const W = 800, H = 470, xs = [150, 420, 680], yF = (i) => 52 + i * 73, yH = (i) => 34 + i * 57, yO = (i) => 120 + i * 105;
  const edge = (a, b, y1, y2, w, dash, id) => `<path data-e="${id}" d="M${a + 15} ${y1} C${(a + b) / 2} ${y1} ${(a + b) / 2} ${y2} ${b - 15} ${y2}" fill="none" stroke-width="${Math.abs(w) * 1.5}" ${dash ? 'stroke-dasharray="5 4"' : ""}/>`;
  let svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${L("6-8-3 神经网络", "6-8-3 neural network")}">`;
  Models.LAYER1.forEach((n, h) => n.w.forEach((w, i) => { if (w) svg += edge(xs[0], xs[1], yF(i), yH(h), w, n.abs.includes(i), `a${i}-${h}`); }));
  Models.LAYER2.forEach((n, o) => n.w.forEach((w, h) => { if (w) svg += edge(xs[1], xs[2], yH(h), yO(o), w, false, `b${h}-${o}`); }));
  feats.forEach((t, i) => { svg += `<circle data-c="f${i}" cx="${xs[0]}" cy="${yF(i)}" r="15"/><text x="${xs[0] - 26}" y="${yF(i) + 5}" text-anchor="end" fill="${C.ink2}" font-size="14">${t}</text><text data-t="f${i}" x="${xs[0]}" y="${yF(i) + 4.5}" text-anchor="middle" font-size="12" font-weight="600"></text>`; });
  roles.forEach((t, i) => { svg += `<g class="node" data-h="${i}" tabindex="0" role="button" aria-label="${t}"><circle data-c="h${i}" cx="${xs[1]}" cy="${yH(i)}" r="15"/><text data-t="h${i}" x="${xs[1]}" y="${yH(i) + 4.5}" text-anchor="middle" font-size="12" font-weight="600"></text><text x="${xs[1] + 22}" y="${yH(i) - 12}" fill="${i === 7 ? C.ink : C.ink3}" font-size="13">${t}</text></g>`; });
  outs.forEach((t, i) => { svg += `<circle data-c="o${i}" cx="${xs[2]}" cy="${yO(i)}" r="19"/><text data-t="o${i}" x="${xs[2]}" y="${yO(i) + 4.5}" text-anchor="middle" font-size="12" font-weight="600"></text><text x="${xs[2] + 28}" y="${yO(i) + 5}" fill="${C.ink2}" font-size="14">${t}</text>`; });
  $(".net", host).innerHTML = svg + "</svg>";

  const slot = (k) => $(`[data-n="${k}"]`, host), edges = {};
  $$("[data-e]", host).forEach((el) => (edges[el.dataset.e] = el));
  const light = (id, value, scale, warm) => {
    const c = $(`[data-c="${id}"]`, host), t = $(`[data-t="${id}"]`, host), a = clamp(Math.abs(value) / scale, 0, 1);
    c.setAttribute("fill", a < 0.02 ? "#181c1e" : warm ? `rgba(255,98,89,${0.25 + 0.75 * a})` : `rgba(163,147,255,${0.2 + 0.8 * a})`);
    c.setAttribute("stroke", a < 0.02 ? "#3a4346" : warm ? C.stop : C.violet);
    t.textContent = value; t.setAttribute("fill", a > 0.45 ? "#0b0d0e" : C.ink);
  };
  const wire = (el, signal, scale) => { el.setAttribute("stroke", signal === 0 ? "#2a3133" : signal > 0 ? C.go : C.stop); el.setAttribute("opacity", signal === 0 ? 0.55 : 0.25 + 0.75 * clamp(Math.abs(signal) / scale, 0, 1)); };

  function update() {
    const f = Net.f, r = Models.neural(f);
    f.forEach((v, i) => { light(`f${i}`, v, 63); $(`[data-o="${i}"]`, host).textContent = v; const el = $(`[data-i="${i}"]`, host); el.value = v; el.disabled = Net.follow; });
    r.hidden.forEach((v, i) => light(`h${i}`, v, i === 7 ? 120 : 160, i === 7 && r.toxic));
    r.logits.forEach((v, i) => light(`o${i}`, v, 400));
    Models.LAYER1.forEach((n, h) => n.w.forEach((w, i) => { if (w) wire(edges[`a${i}-${h}`], w * (n.abs.includes(i) ? Math.abs(f[i]) : f[i]), 126); }));
    Models.LAYER2.forEach((n, o) => n.w.forEach((w, h) => { if (w) wire(edges[`b${h}-${o}`], w * r.hidden[h], 240); }));
    slot("act").textContent = r.toxic ? L("全部撤单", "Cancel all") : r.up ? L("看涨，卖价后撤", "Up: back off the ask") : r.down ? L("看跌，买价后撤", "Down: back off the bid") : L("双边报价", "Quote both sides");
    slot("act").className = `big ${r.toxic ? "stop" : ""}`;
    const n = Models.LAYER1[Net.sel];
    const terms = n.w.map((w, i) => (w ? `${w < 0 ? "−" : "+"} ${Math.abs(w) === 1 ? "" : Math.abs(w) + "×"}${n.abs.includes(i) ? `|${f[i]}|` : f[i] < 0 ? `(${f[i]})` : f[i]}` : "")).filter(Boolean).join(" ").replace(/^\+ /, "");
    slot("formula").innerHTML = `<span class="dim">${roles[Net.sel]}</span><br>max(0, ${terms} ${n.b < 0 ? "−" : "+"} ${Math.abs(n.b)})<br>= <b class="${Net.sel === 7 && r.toxic ? "stop" : ""}">${r.hidden[Net.sel]}</b>${Net.sel === 7 ? (r.toxic ? " ≥ 24" : " &lt; 24") : ""}`;
    $$("[data-h] circle", host).forEach((c, i) => c.setAttribute("stroke-width", i === Net.sel ? 3 : 1.2));
  }
  function follow(i) { if (Net.follow && TNN.f[i]) { Net.f = TNN.f[i].slice(); update(); } }
  function sync() { press($$("[data-m]", host), (b) => (b.dataset.m === "1") === Net.follow); $(".tapeonly", host).style.display = Net.follow ? "" : "none"; }
  $$("[data-m]", host).forEach((b) => (b.onclick = () => { Net.follow = b.dataset.m === "1"; sync(); Net.follow ? follow(Tape.index()) : update(); }));
  $$("[data-j]", host).forEach((b) => (b.onclick = () => { Net.sel = 7; Tape.jump(FIRES, Number(b.dataset.j)); }));
  $$("[data-i]", host).forEach((el) => (el.oninput = () => { Net.f[el.dataset.i] = Number(el.value); update(); }));
  $$("[data-h]", host).forEach((el) => { const pickNode = () => { Net.sel = Number(el.dataset.h); update(); }; el.onclick = pickNode; el.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pickNode(); } }; });
  Tape.watch(follow); sync(); update(); follow(Tape.index());
}

/* ---------- 7. latency ---------- */
const Lat = { compute: 5.64, link: 15000, strat: "autopilot_codex_v2" };

function renderLatency() {
  const host = $("#latency");
  const evs = D.evaluations.filter((e) => e.board_id === "alveo_ul3524_hft");
  const presets = [
    [L("同机房 + FPGA", "Co-located FPGA"), 5.64, 140], [L("同机房 + 普通软件", "Co-located software"), 25000, 140], [L("云端 + FPGA（上面的回放）", "Cloud FPGA (the replay above)"), 6.5, 15000],
  ];
  host.innerHTML = lede(
    L("芯片再快，也快不过网线", "A fast chip cannot outrun the wire"),
    L("反应时间等于一次计算加两趟网络。在交易所机房里，普通软件的时间几乎全花在计算上，换成 FPGA 就只剩网络。从云端接入，换什么芯片都差不多。",
      "Reaction time is one computation plus two network trips. Inside the exchange's data centre, software spends nearly all of it computing; an FPGA leaves only the network. From the cloud, the choice of chip barely matters.")) + `
    <div class="split two" style="grid-template-columns:minmax(0,1fr)">
      <div class="pad">
        <div class="row" style="margin-bottom:18px">${presets.map(([t], i) => `<button class="btn" data-p="${i}">${t}</button>`).join("")}</div>
        <div class="lede" style="margin:0 0 20px;align-items:start">
          <label class="field"><span>${L("计算延迟", "Compute latency")}</span><output data-l="c"></output><input type="range" data-r="compute" min="0.5" max="4.5" step="0.01" /></label>
          <label class="field"><span>${L("单程网络", "One-way link")}</span><output data-l="n"></output><input type="range" data-r="link" min="0.8" max="4.5" step="0.01" /></label>
        </div>
        <div class="share"></div>
        <div class="kv" style="margin-top:14px"><span>${L("总反应时间", "Total reaction")}</span><b class="big" data-l="sum" style="font-size:2rem"></b></div>
        <p class="small dim" data-l="say" style="margin-top:6px"></p>
      </div>
    </div>
    <div class="split two" style="margin-top:14px">
      <div class="pad stack">
        <h3>${L("同一套策略，只改计算速度", "Same strategy, only compute speed changes")}</h3>
        <div class="row">${evs.map((e) => `<button class="btn" data-st="${e.strategy_id}">${nameOf(e.strategy_id)}</button>`).join("")}</div>
        <p class="small" data-l="verdict" style="color:var(--ink-2)"></p>
      </div>
      <div class="chart"></div>
    </div>
    <p class="note">${L(
      "下图来自合成行情，其中大单冲击固定在征兆出现 350 纳秒后到来，这是模型设定，不是从币安数据里测出来的规律。每套策略只测了四个速度点，单程网络按 7 纳秒计。手续费只收很小的固定值，不是真实费率。3.1 纳秒假设 UL3524 跑到约 645 MHz，但没有任何设计在它上面布过线，实际布线最高只到 354 MHz；1.5 和 25 微秒是软件方案的参考假设。",
      "The chart uses synthetic data in which a sweep always lands 350 ns after its warning signs. That is a model setting, not something measured in Binance data. Each strategy was tested at four speeds with a 7 ns one-way link. Fees are a small flat charge, not real rates. 3.1 ns assumes a UL3524 at about 645 MHz, but nothing has been routed on that part and the best routed clock is 354 MHz; 1.5 and 25 µs are reference assumptions for software.")}</p>`;
  const slot = (k) => $(`[data-l="${k}"]`, host);
  const sweep = () => evs.find((e) => e.strategy_id === Lat.strat).scorecard.latency_sweep;
  const view = surface($(".chart", host), (ctx, w, h) => {
    const pts = sweep(), left = 26, right = 84, top = 30, base = h - 40, color = STRAT[Lat.strat].color;
    const vals = pts.map((p) => p.net_pnl_ticks), lo = Math.min(0, ...vals), hi = Math.max(0, ...vals), pad = (hi - lo) * 0.08;
    const x = (v) => left + (Math.log10(v / 2) / Math.log10(50000 / 2)) * (w - left - right), y = (v) => top + (1 - (v - lo + pad) / (hi - lo + 2 * pad)) * (base - top);
    ctx.clearRect(0, 0, w, h); ctx.font = `11px ${MONO}`; ctx.lineWidth = 1;
    ctx.fillStyle = "rgba(255,98,89,.07)"; ctx.fillRect(x(336), top, w - right - x(336), base - top);
    ctx.fillStyle = C.ink2; ctx.font = "12px sans-serif"; ctx.fillText(L("来不及躲开 350 ns 冲击", "Too late for the 350 ns sweep"), x(336) + 8, top + 16); ctx.font = `11px ${MONO}`;
    ctx.strokeStyle = C.line; ctx.fillStyle = C.ink3; ctx.textAlign = "center";
    for (const v of [10, 100, 1000, 10000]) { ctx.beginPath(); ctx.moveTo(x(v), top); ctx.lineTo(x(v), base); ctx.stroke(); ctx.fillText(v < 1000 ? `${v} ns` : `${v / 1000} µs`, x(v), base + 18); }
    ctx.textAlign = "left"; ctx.strokeStyle = "#4a5558"; ctx.beginPath(); ctx.moveTo(left, y(0)); ctx.lineTo(w - right, y(0)); ctx.stroke(); ctx.fillText("0", w - right + 8, y(0) + 4);
    ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.setLineDash([4, 4]); ctx.beginPath(); pts.forEach((p, i) => (i ? ctx.lineTo(x(p.compute_latency_ns), y(p.net_pnl_ticks)) : ctx.moveTo(x(p.compute_latency_ns), y(p.net_pnl_ticks)))); ctx.stroke(); ctx.setLineDash([]);
    pts.forEach((p, i) => { const X = x(p.compute_latency_ns), Y = y(p.net_pnl_ticks); ctx.fillStyle = color; ctx.beginPath(); ctx.arc(X, Y, 5.5, 0, 7); ctx.fill(); ctx.fillStyle = C.ink; ctx.textAlign = i === pts.length - 1 ? "right" : "left"; ctx.fillText(signed(p.net_pnl_ticks), X + (i === pts.length - 1 ? -10 : 10), Y - 9); });
    ctx.textAlign = "left";
  });
  function update() {
    const total = Lat.compute + 2 * Lat.link, part = (v) => (100 * v) / total;
    $('[data-r="compute"]', host).value = Math.log10(Lat.compute); $('[data-r="link"]', host).value = Math.log10(Lat.link);
    slot("c").textContent = nsText(Lat.compute); slot("n").textContent = nsText(Lat.link); slot("sum").textContent = nsText(total);
    const seg = (v, bg, fg, t) => `<div style="width:${part(v)}%;background:${bg};color:${fg}">${part(v) > 12 ? t : ""}</div>`;
    $(".share", host).innerHTML = seg(Lat.link, "#2a3133", C.ink2, L("行情到达", "data in")) + seg(Lat.compute, C.go, "#04150d", L("芯片计算", "compute")) + seg(Lat.link, "#2a3133", C.ink2, L("订单送达", "order out"));
    const share = part(Lat.compute);
    slot("say").textContent = L(`芯片计算占 ${num(share, share < 1 ? 3 : 1)}%。把它再快一倍，总时间只缩短 ${num(share / 2, share < 1 ? 3 : 1)}%。`, `Compute is ${num(share, share < 1 ? 3 : 1)}% of the total. Doubling its speed saves ${num(share / 2, share < 1 ? 3 : 1)}%.`);
    press($$("[data-p]", host), (b) => presets[b.dataset.p][1] === Lat.compute && presets[b.dataset.p][2] === Lat.link);
  }
  function choose() {
    press($$("[data-st]", host), (b) => b.dataset.st === Lat.strat);
    const pts = sweep(), a = pts[0], z = pts[pts.length - 1], faster = Math.round(z.compute_latency_ns / a.compute_latency_ns);
    const head = L(`从 ${nsText(z.compute_latency_ns)} 提速到 ${nsText(a.compute_latency_ns)}（约 ${num(faster)} 倍），结果从 ${signed(z.net_pnl_ticks)} 变为 ${signed(a.net_pnl_ticks)} 跳。`, `Going from ${nsText(z.compute_latency_ns)} to ${nsText(a.compute_latency_ns)} (about ${num(faster)}× faster) moves the result from ${signed(z.net_pnl_ticks)} to ${signed(a.net_pnl_ticks)} ticks. `);
    const flips = a.net_pnl_ticks > 0 && z.net_pnl_ticks < 0;
    slot("verdict").textContent = head + (flips ? L("在这份合成行情和很低的固定手续费下，速度让它由亏转盈。", "On this synthetic data, at a small flat fee, speed turns a loss into a gain.") : a.net_pnl_ticks < 0 ? L("在这份行情里，再快也还是亏。", "On this data it loses at any speed.") : "");
    view.redraw();
  }
  $$("[data-r]", host).forEach((el) => (el.oninput = () => { Lat[el.dataset.r] = 10 ** Number(el.value); update(); }));
  $$("[data-p]", host).forEach((b) => (b.onclick = () => { [, Lat.compute, Lat.link] = presets[b.dataset.p]; update(); }));
  $$("[data-st]", host).forEach((b) => (b.onclick = () => { Lat.strat = b.dataset.st; choose(); }));
  update(); choose();
}

/* ---------- 8. evolution ---------- */
const Evo = { camp: 0, iter: 4 };

function renderEvolution() {
  const host = $("#evolution"), camps = D.autopilot_campaigns;
  const label = (c) => (c.campaign.campaign_id.includes("binance") ? L("BTC 录制行情", "Recorded BTC") : L("合成行情", "Synthetic market"));
  host.innerHTML = lede(
    L("四轮改写，393 行电路最少只剩 80 行", "Four rewrites cut the circuit from 393 lines to as few as 80"),
    L("Codex 每一轮都要同时改策略和 SystemVerilog，再通过逐比特仿真。点开每一轮，看它的想法和真正改了什么。",
      "Each round, Codex rewrites strategy and SystemVerilog together, then has to pass bit-exact simulation. Open a round to see its reasoning and what it actually changed.")) + `
    <div class="row" style="margin-bottom:14px">${camps.map((c, i) => `<button class="btn" data-c="${i}">${label(c)}</button>`).join("")}</div>
    <div class="panel" style="overflow:hidden">
      <div class="steps"></div>
      <div class="split reg" style="border:0;border-top:1px solid var(--line);border-radius:0">
        <div class="pad stack"><p data-v="why"></p><div class="legend" data-v="facts" style="font-size:.88rem"></div></div>
        <pre class="code" style="max-height:400px"></pre>
      </div>
    </div>
    <p class="note" data-v="note"></p>`;
  const slot = (k) => $(`[data-v="${k}"]`, host);
  function update() {
    const its = camps[Evo.camp].iterations, it = its[Evo.iter];
    press($$("[data-c]", host), (b) => Number(b.dataset.c) === Evo.camp);
    $(".steps", host).innerHTML = its.map((x, i) => `<button class="step" data-i="${i}" aria-pressed="${i === Evo.iter}"><span class="dim">${i ? L(`第 ${i} 轮`, `Round ${i}`) : L("起点", "Seed")}</span><b class="${x.heldout_net_pnl_ticks < 0 ? "stop" : ""}">${signed(x.heldout_net_pnl_ticks)}</b><span class="dim">${L("测试集，跳", "test set, ticks")}</span></button>`).join("");
    $$("[data-i]", host).forEach((b) => (b.onclick = () => { Evo.iter = Number(b.dataset.i); update(); }));
    slot("why").innerHTML = Evo.iter ? `<span class="dim small">${L("AI 自己写的理由（英文原文）", "The AI's own rationale")}</span><br>${esc(it.hypothesis)}` : L("人写的起始版本：四拍流水线，带多层盘口缓存和均线。", "The human-written starting point: a four-cycle pipeline with a multi-level book cache and moving averages.");
    const fact = (k, v) => `<div style="grid-template-columns:1fr auto"><span>${k}</span><b class="mono">${v}</b></div>`;
    slot("facts").innerHTML = fact(L("流水线", "Pipeline"), L(`${it.latency_cycles} 拍`, `${it.latency_cycles} cycles`)) + fact(L("代码行数（本轮增删）", "Lines of RTL (this round)"), `${its.slice(0, Evo.iter + 1).reduce((n, x) => n + x.rtl_lines_added - x.rtl_lines_removed, D.strategies.find((s) => s.strategy_id === SEED).rtl_lines)} (+${it.rtl_lines_added} −${it.rtl_lines_removed})`) + fact(L("AI 能看到的验证集", "Validation set the AI could see"), signed(it.val_net_pnl_ticks)) + fact(L("未给 AI 看盈亏的测试集", "Test set whose PnL the AI never saw"), signed(it.heldout_net_pnl_ticks)) + fact(L("综合评分", "Composite score"), num(it.composite_score, 2));
    const diff = it.rtl_diff_excerpt || L("起始版本，没有改动。", "Starting version, no diff.");
    $(".code", host).innerHTML = diff.split("\n").map((l) => `<span class="${/^\+(?!\+)/.test(l) ? "add" : /^-(?!--)/.test(l) ? "del" : ""}">${esc(l) || " "}</span>`).join("");
    slot("note").textContent = L("盈亏来自模拟撮合，当时的费率设得接近零，只适合比较各轮之间的差别。代码改动为节选。后四轮综合评分相同，说明评分规则已经分不出它们的高下。封存集的盈亏没有给 AI 看，但当时的综合评分是用它算的，AI 看到过起始版本的分数，所以不算严格的样本外检验；现在评分只用验证集。", "Results come from simulated matching with a near-zero fee, so use them only to compare rounds. Diffs are excerpts. The last four rounds share one composite score, meaning the scoring rule could no longer tell them apart. The AI never saw the held-out PnL, but the composite score was computed on it and the AI saw the seed's score, so this is not a clean out-of-sample test. Scoring now uses validation data only.");
  }
  $$("[data-c]", host).forEach((b) => (b.onclick = () => { Evo.camp = Number(b.dataset.c); update(); }));
  update();
}

/* ---------- 9. evidence ---------- */
const Ev = { tab: "live", board: "alveo_u280_hft" };

function renderEvidence() {
  const host = $("#evidence"), P = D.provenance;
  const tabs = [["live", L("录制与审计", "Recordings")], ["matrix", L("全部评测", "All evaluations")], ["hash", L("锁定文件", "Locked files")], ["run", L("自己复现", "Reproduce")]];
  host.innerHTML = lede(
    L("每个数字都能追到来源", "Every number traces to a source"),
    L(`录制了 ${num(P.recorded_ticks)} 笔币安公开行情。其中 ${num(P.verilator_audited_ticks)} 笔送进 Verilator 仿真的真实 RTL，输出与参考模型逐比特一致。其余用参考模型回放。`,
      `${num(P.recorded_ticks)} public Binance messages were recorded. ${num(P.verilator_audited_ticks)} of them were run through the actual RTL in Verilator and matched the reference model bit for bit. The rest were replayed on the reference model.`)) + `
    <div class="row" style="margin-bottom:14px">${tabs.map(([id, t]) => `<button class="btn" data-t="${id}">${t}</button>`).join("")}</div>
    <div class="panel scroll"></div>`;
  const box = $(".panel", host);
  const table = (head, rows) => `<table><thead><tr>${head.map(([t, n]) => `<th class="${n ? "n" : ""}">${t}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((v, i) => `<td class="${head[i][1] ? "n" : ""} ${head[i][2] || ""}">${v}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
  function update() {
    press($$("[data-t]", host), (b) => b.dataset.t === Ev.tab);
    if (Ev.tab === "live") {
      box.innerHTML = table([[L("交易对", "Pair")], [L("策略", "Strategy")], [L("录制笔数", "Recorded"), 1], [L("时长", "Length"), 1], [L("模拟成交", "Paper fills"), 1], [L("风控拦截", "Risk blocks"), 1], [L("模拟盈亏（扣费后）", "Paper PnL after fees"), 1], [L("逐比特审计", "Bit-exact audit"), 1]],
        D.live_sessions.map(({ summary: s }) => [s.symbol, nameOf(s.strategy_id), num(s.ticks_processed), L(`${num(s.elapsed_seconds / 60, 1)} 分`, `${num(s.elapsed_seconds / 60, 1)} min`), num(s.maker_fills + s.taker_fills), num(s.risk_rejections), usd(s.net_pnl_usd), s.verilator_audit?.passed ? L(`${num(s.verilator_audit.ticks_total)} 笔通过`, `${num(s.verilator_audit.ticks_total)} passed`) : "—"]));
    } else if (Ev.tab === "matrix") {
      const rows = D.evaluations.filter((e) => e.board_id === Ev.board).sort((a, b) => b.scorecard.scores.composite_score - a.scorecard.scores.composite_score);
      box.innerHTML = `<div class="row pad" style="padding-bottom:6px">${D.boards.map((b) => `<button class="btn" data-bd="${b.board_id}" aria-pressed="${b.board_id === Ev.board}">${BOARD[b.board_id]}</button>`).join("")}</div>` +
        table([[L("策略", "Strategy")], [L("延迟", "Latency"), 1], [L("来源", "Source")], [L("验证集（跳）", "Validation (ticks)"), 1], [L("测试集（跳）", "Test (ticks)"), 1], [L("综合评分", "Score"), 1], [L("过拟合提示", "Overfit flag")]],
          rows.map((e) => { const s = e.scorecard, r = e.vivado_post_pnr; return [nameOf(e.strategy_id), `${num(r ? r.physical_t2t_ns : s.hardware.t2t_p999_ns, 2)} ns`, r ? (r.timing_met ? L("布线，达标", "routed, met") : L("布线，未达标", "routed, missed")) : L("按目标频率估算", "target-clock estimate"), signed(s.financial.val.net_pnl_ticks, 1), signed(s.financial.sealed_heldout.net_pnl_ticks, 1), num(s.scores.composite_score, 1), s.financial.overfit_warning ? L("有", "yes") : "—"]; })) +
        `<p class="note pad" style="margin:0">${L("合成行情，手续费只收很小的固定值，因此不能说明真实盈亏。测试集亏损的策略财务分为零，剩下的分数来自延迟、面积和稳定性。", "Synthetic data at a small flat fee, so this says nothing about real profit. A strategy that loses on the test set gets no financial score; what remains comes from latency, area and robustness.")}</p>`;
      $$("[data-bd]", box).forEach((b) => (b.onclick = () => { Ev.board = b.dataset.bd; update(); }));
    } else if (Ev.tab === "hash") {
      box.innerHTML = table([[L("人工锁定的文件", "Human-locked file")], ["SHA-256", 0, "wrapcell mono small"]], Object.entries(D.frozen_contract.files).map(([f, h]) => [`<span class="mono">${esc(f)}</span>`, esc(h.replace("sha256:", ""))]));
    } else {
      box.innerHTML = `<pre class="code" style="padding:18px 22px">${esc(`git clone ${D.project.github_url}.git
cd tickforge && uv sync --dev --python 3.12

uv run tickforge verify-frozen
uv run pytest -v
uv run tickforge export-site --repo-root . --out-dir site`)}</pre>`;
    }
  }
  $$("[data-t]", host).forEach((b) => (b.onclick = () => { Ev.tab = b.dataset.t; update(); }));
  update();
}

/* ---------- shell ---------- */
function renderAll() {
  const keep = Tape.pos;
  Tape.subs = [];
  document.documentElement.lang = LANG === "zh" ? "zh-CN" : "en";
  $("#nav").innerHTML = [["tape", L("回放", "Replay")], ["registers", L("寄存器", "Registers")], ["guard", L("风控", "Risk guard")], ["fees", L("手续费", "Fees")], ["silicon", L("芯片", "Silicon")], ["neural", L("神经网络", "Neural net")], ["latency", L("延迟", "Latency")], ["evolution", L("AI 改写", "AI rewrites")], ["evidence", L("来源", "Sources")]].map(([id, t]) => `<a href="#${id}">${t}</a>`).join("");
  $("#lang").textContent = L("EN", "中文");
  const snd = () => { $("#sound").textContent = Sound.on ? L("声音：开", "Sound: on") : L("声音：关", "Sound: off"); $("#sound").setAttribute("aria-pressed", String(Sound.on)); };
  snd();
  $("#sound").onclick = () => { Sound.toggle(); snd(); };
  $("#lang").onclick = () => { LANG = LANG === "zh" ? "en" : "zh"; renderAll(); };
  [renderTape, renderRegisters, renderGuard, renderFees, renderSilicon, renderNeural, renderLatency, renderEvolution, renderEvidence].forEach((fn) => fn());
  $("#footer").innerHTML = `<p>${L("开源研究原型，不构成投资建议。只读取公开行情，不发送真实订单。所有盈亏均为模拟结果。", "An open-source research prototype, not investment advice. It reads public market data and sends no real orders. All PnL figures are simulated.")}</p>
    <p><a href="${D.project.github_url}" target="_blank" rel="noopener">GitHub</a> · <a href="${D.project.report_url}" target="_blank" rel="noopener">${L("完整报告", "Full report")}</a> · <a href="${D.project.github_url}/blob/main/docs/READINESS.md" target="_blank" rel="noopener">${L("哪些已验证、哪些没有", "What is and is not proven")}</a> · ${L("生成于", "Generated")} <span class="mono">${D.generated_at_utc}</span></p>`;
  Tape.pos = keep;
  Tape.emit();
}

renderAll();
new IntersectionObserver(([e]) => { if (!e.isIntersecting && !Reg.follow && !Net.follow) Tape.pause(); }).observe($("#tape"));
if (!REDUCED) setTimeout(() => { if (Tape.pos === 0) Tape.play(); }, 700);
