<h1 align="center">TickForge</h1>

<p align="center"><b>面向高频交易的 AI Agent × FPGA 协同进化系统原型</b></p>

<p align="center">
  <a href="README.md">English</a> · <b>简体中文</b> · <a href="https://shameless0817.github.io/tickforge/">公网交互式展示门户 ↗</a> · <a href="docs/ARCHITECTURE.md">架构设计规范</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/UL3524%20T2T-3.10%20ns%20(2%20cyc%20%C2%B7%200%20Jitter)-059669" alt="3.10 ns T2T">
  <img src="https://img.shields.io/badge/U50%20T2T-8.00%20ns%20(0%20DSP)-2563eb" alt="8.00 ns U50">
  <img src="https://img.shields.io/badge/RTL%20Audit-100%25%20Bit--Exact%20Verilator-059669" alt="Bit-Exact">
  <img src="https://img.shields.io/badge/Live%20Feeds-Binance%20%7C%20OKX%20%7C%20ITCH%205.0%20%7C%20FI--2010-6d28d9" alt="Feeds">
  <img src="https://img.shields.io/badge/Built%20On-Silicothon%20%2F%20HWForge-18181b" alt="HWForge">
</p>

TickForge 把 **量化盘口策略研发** 与 **纳秒级 FPGA 硬件综合** 打通为同一协同进化闭环，零拷贝复用 [Silicothon / `hwforge`](https://shameless0817.github.io/silicothon-site/) 工具链。所有策略核必须运行在 **SHA-256 锁定外壳与 6 重不可篡改硬件硬风控** 之后，经 **Verilator 100% 逐比特零抖动验证** 与 **HWForge + Vivado Post-PnR $F_{\max}$** 测出真实物理延迟 `T2T_ns`，再把真实延迟注入 **价格-时间优先延迟感知撮合引擎** 与 **Binance / OKX 实盘 WebSocket 影子交易**。

![TickForge 交互式展示门户](docs/screenshots/overview_portal.png)

---

## 真实实测演进结果（100% Verilator 仿真 + 延迟感知撮合）

| 策略 | RTL 流水线 | Alveo U50 (`250 MHz`) | Alveo UL3524 (`644.5 MHz`) | UL3524 Val PnL / Sharpe | UL3524 **Sealed Held-Out** PnL / Sharpe | 撤单胜率 | Co-Design 综合分 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`ofi_mm_v0`** (Seed) | 4 周期 · 0 抖动 · 逐比特等价 | `16.00 ns` | `6.21 ns` | `-194.0` / `-0.23` | `-217.8` / `-0.25` *(过拟合警告)* | `100.0%` | `49.01 / 100` |
| **`ofi_mm_v1_fast`** (进化版) | **2 周期 · 0 DSP · 0 抖动 · 逐比特等价** | **`8.00 ns`** (`2.0×`) | **`3.10 ns`** (`2.0×`) | **`+419.8`** / **`1.41`** | **`+280.4`** / **`0.91`** *(零过拟合)* | **`100.0%`** | **`77.03 / 100`** |

**同策略延迟敏感度实测（`ofi_mm_v1_fast`，UL3524 Val 集）：**
- **FPGA Verified RTL (`3.1 ns` / 总反应 `17 ns`)**：**`+419.8 ticks`**（Sharpe `1.41`，撤单胜率 `100.0%`，毒流率仅 `12.0%`）
- **FPGA 慢 2 倍 (`43.1 ns` / 总反应 `57 ns`)**：`+248.8 ticks`（仅慢 40 ns 净收益即萎缩 41%）
- **Kernel-Bypass C++ (`1.5 µs`)**：**`-54.4 ticks`**（撤单胜率 `0.0%`，毒流率飙升至 `50.0%`）
- **标准 CPU 软件栈 (`25 µs`)**：**`-82.0 ticks`**（撤单胜率 `0.0%`）

**真实公网 Binance WebSocket 影子交易 + Post-Session Verilator RTL 逐比特审计：**
- `binance-vision:BTCUSDT`：**1,000 笔实时逐笔**（`13.38s`），`832` 笔委托、`0` 次硬风控违例、真实 Post-Only 被动成交，**Verilator RTL 审计 `PASS`（100% 逐比特等价，2 周期 = `3.10 ns`，`0` 抖动，KillSwitch `OK`）**。
- `binance-vision:ETHUSDT`：**1,000 笔实时逐笔**（`13.06s`），`850` 笔委托、`0` 次硬风控违例，**Verilator RTL 审计 `PASS`（100% 逐比特等价，2 周期 = `8.00 ns` U50，`0` 抖动）**。

| 延迟 × 收益敏感度对比（FPGA ns vs CPU µs） | 实时 Binance 影子交易 + Verilator RTL 审计 |
| --- | --- |
| ![延迟收益曲线](docs/screenshots/latency_alpha_portal.png) | ![实盘影子交易](docs/screenshots/live_crypto_shadow_portal.png) |

---

## 快速开始

```bash
git clone https://github.com/Shameless0817/tickforge.git
cd tickforge
uv sync --dev --python 3.12

# 1. 校验冻结硬件外壳与硬风控 SHA-256 锁 + 运行全量测试（15 项测试含真实 Verilator 与实时 WS）
uv run tickforge verify-frozen
uv run pytest -v

# 2. 评测 2 周期进化版策略（UL3524 / U50 / U280）
uv run tickforge evaluate --strategy-dir hardware/strategies/ofi_mm_v1_fast --board configs/boards/alveo_ul3524_hft.yaml

# 3. 录制真实 Binance / OKX WebSocket 实时逐笔为 256-bit .tfbin
uv run tickforge record --venue binance-vision --symbol BTCUSDT --duration 20

# 4. 启动真实行情 Shadow/Paper Trading + 会话后 Verilator RTL 逐比特审计
uv run tickforge paper --venue binance-vision --symbol BTCUSDT \
  --strategy-dir hardware/strategies/ofi_mm_v1_fast --duration 20 --verbose-fills

# 5. 导出并本地预览交互式展示网站
uv run tickforge export-site --out-dir site
uv run tickforge serve-site --port 18910

# 6. 启动 Co-Design Autopilot Agent 迭代闭环（Claude Code / Codex / Gemini CLI）
uv run tickforge autopilot --agent claude-code --model claude-opus-5-5 --effort high --iterations 3
```
