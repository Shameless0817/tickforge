<h1 align="center">TickForge</h1>

<p align="center"><b>面向高频交易的 AI Agent × FPGA 协同进化系统原型</b></p>
<p align="center"><i>「预测决定信号的寿命，芯片决定你能否赶在截止前行动。」</i></p>

<p align="center">
  <a href="README.md">English</a> · <b>简体中文</b> · <a href="https://shameless0817.github.io/tickforge/">公网交互式展示门户 ↗</a> · <a href="REPORT_zh.md">完整实测报告</a> · <a href="docs/VIVADO_PNR_REPORT.md">Vivado Post-PnR 签核</a> · <a href="DISCLAIMER.md">免责声明</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Tests-15%20passed%20(Real%20Verilator)-059669" alt="Tests">
  <img src="https://img.shields.io/badge/Vivado%20Post--PnR-6.44%20ns%20@%20310.7%20MHz%20(U280)-059669" alt="6.44 ns Post-PnR">
  <img src="https://img.shields.io/badge/Codex%20Autopilot-94.0%2F100%20%C2%B7%20Held--Out%20Sharpe%205.35-6d28d9" alt="Codex Autopilot">
  <img src="https://img.shields.io/badge/Live%20Binance-454%2C861%20Ticks%20%C2%B7%20988%20Fills-2563eb" alt="Live Binance">
  <img src="https://img.shields.io/badge/License-Apache%202.0-18181b" alt="Apache 2.0">
</p>

TickForge 把 **量化微结构策略研发** 与 **纳秒级 FPGA 硬件综合** 打通为同一协同进化闭环。所有策略核必须运行在 **SHA-256 锁定外壳与 6 重不可篡改硬件硬风控** 之后，经 **Verilator 100% 逐比特零抖动验证** 与 **真实商业 AMD Vivado Post-PnR 布局布线签核**，再把物理延迟 `T2T_ns` 注入 **价格-时间优先延迟感知撮合引擎** 与 **Binance / OKX 实盘 WebSocket 影子交易**。

![TickForge 交互式展示门户](docs/screenshots/overview_portal.png)

---

## 真实 AMD Vivado `2022.2` Post-PnR 与 Codex Autopilot 突破性实测

| 策略 | 来源 | 目标硅片 | 时序签核 | **路由后 Post-PnR $F_{\max}$** | **真实物理 T2T** | LUT (`%`) / DSP | UL3524 **未见 Held-Out 净收益 (Sharpe)** | Co-Design 综合分 |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`ofi_mm_v0`** | Seed 基线（4 周期） | Alveo U50 (`xcu50`) | **MET** (`+0.486 ns`) | `284.58 MHz` | `14.06 ns` | `2,100 (0.24%)` / `0` | `-217.8` (`-0.25`, 过拟合) | `49.01 / 100` |
| **`ofi_mm_v1_fast`** | 人工融合（2 周期） | Alveo U50 / U280 | **违例** (`-2.946 ns`) | `143.97 / 146.84 MHz` | `13.89 / 13.62 ns` | `2,977 (0.34%)` / `0` | `+280.4` (`0.91`) | `77.03 / 100` |
| **`autopilot_codex_v2`** | **`codex:gpt-6.3-astra`（2 周期）** | **Alveo U50 (`250 MHz`)** | **MET (`+0.618 ns`)** | **`295.68 MHz`** | **`6.76 ns`** | **`931 (0.11%)` / `0`** | **`+1,123.1` (`5.21`, 峰值 `5.35`)** | **`94.00 / 100`** |
| **`autopilot_codex_v2`** | **`codex:gpt-6.3-astra`（2 周期）** | **Alveo U280 (`300 MHz`)** | **MET (`+0.115 ns`)** | **`310.72 MHz`** | **`6.44 ns`** (`2.18×`) | **`935 (0.07%)` / `0`** | **`+1,123.1` (`5.21`, 峰值 `5.35`)** | **`94.00 / 100`** |

- **真实 Vivado Post-PnR 戳破“纯周期数幻觉”**：人工将 OFI + 波动率 EMA 硬融合为单周期（`ofi_mm_v1_fast`）在 250/300 MHz 下发生严重时序违例（`143.97 MHz`，真实延迟 `13.89 ns` 几乎无加速）；而 `codex:gpt-6.3-astra` 自主重构出 **115 行浅层并行比较器 + 补码位约简 RTL（`931 LUT`，面积锐减 `68.7%`）**，在 **Alveo U280 300 MHz 一次收敛（`310.72 MHz`、`6.44 ns` 真实物理 T2T）**，并把未见 `sealed_heldout` Sharpe 从 `-0.25` 拉升至 **`+5.35`**！
- **15 分钟美盘重叠活跃时段真实 Binance 实盘审计**：录制 **454,861 笔实时逐笔**（`BTCUSDT 275,545` + `ETHUSDT 179,316`）与 **988 笔真实影子成交**，硬风控实时拦截 **177 次风险单**，会话后 **100% 通过 Verilator RTL 逐比特审计**。完整数据见 [REPORT_zh.md](REPORT_zh.md) 与 [docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md)。

---

## 3 分钟独立上手（零私有依赖）

```bash
git clone https://github.com/Shameless0817/tickforge.git
cd tickforge
uv sync --dev --python 3.12

uv run tickforge verify-frozen
uv run pytest -v
uv run python examples/01_verify_rtl.py
uv run python examples/02_latency_vs_alpha.py
uv run python examples/03_live_binance_paper.py
uv run tickforge serve-site --port 18910
```

> **研究与仿真声明**：本项目为开源科研与硬件验证原型，不构成任何投资或交易建议。影子交易仅只读订阅公开行情流，不发送任何实盘订单。详见 [DISCLAIMER.md](DISCLAIMER.md)。
