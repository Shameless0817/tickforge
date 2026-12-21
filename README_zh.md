<h1 align="center">TickForge</h1>

<p align="center"><b>面向高频交易的 AI Agent × FPGA 协同进化系统原型</b></p>
<p align="center"><i>「预测决定信号的寿命，芯片决定你能否赶在截止前行动。」</i></p>

<p align="center">
  <a href="README.md">English</a> · <b>简体中文</b> · <a href="https://shameless0817.github.io/tickforge/">公网交互式展示门户 ↗</a> · <a href="docs/ARCHITECTURE.md">架构规范</a> · <a href="DISCLAIMER.md">研究免责声明</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Tests-15%20passed%20(Real%20Verilator)-059669" alt="Tests">
  <img src="https://img.shields.io/badge/UL3524%20T2T-3.10%20ns%20(2%20cyc%20%C2%B7%200%20Jitter)-059669" alt="3.10 ns T2T">
  <img src="https://img.shields.io/badge/U50%20T2T-8.00%20ns%20(0%20DSP)-2563eb" alt="8.00 ns U50">
  <img src="https://img.shields.io/badge/RTL%20Audit-100%25%20Bit--Exact%20Verilator-059669" alt="Bit-Exact">
  <img src="https://img.shields.io/badge/Live%20Feeds-Binance%20%7C%20OKX%20%7C%20ITCH%205.0%20%7C%20FI--2010-6d28d9" alt="Feeds">
  <img src="https://img.shields.io/badge/License-Apache%202.0-18181b" alt="Apache 2.0">
</p>

TickForge 把 **量化微结构策略研发** 与 **纳秒级 FPGA 硬件综合** 打通为同一协同进化闭环。所有策略核必须运行在 **SHA-256 锁定外壳与 6 重不可篡改硬件硬风控** 之后，经 **Verilator 100% 逐比特零抖动验证**，再把物理延迟 `T2T_ns` 直接注入 **价格-时间优先延迟感知撮合引擎** 与 **Binance / OKX 实盘 WebSocket 影子交易**。

- **100% 独立开箱即跑**：零私有外部依赖，任何 Linux / macOS 机器克隆后直接 `uv sync && uv run pytest` 即可跑通全部 Verilator 仿真、撮合回测与实时 WS 测试。
- **可选无缝接入 Silicothon（`hwforge`）**：与姊妹基础设施项目 [Silicothon / `hwforge`](https://shameless0817.github.io/silicothon-site/) 形成「通用硬件评测底座 × 高频交易垂直旗舰应用」双品牌矩阵，安装 `hwforge` 后自动升级启用完整 Vivado/Vitis Post-PnR 签核与多厂商 EDA 能力。

![TickForge 交互式展示门户](docs/screenshots/overview_portal.png)

---

## 真实实测演进结果（Verilator 周期精确仿真 + 延迟感知撮合）

| 策略 | RTL 流水线 | Alveo U50 (`250 MHz`*) | Alveo UL3524 (`644.5 MHz`*) | UL3524 Val PnL / Sharpe | UL3524 **Sealed Held-Out** PnL / Sharpe | 撤单胜率 | Co-Design 综合分 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`ofi_mm_v0`** (Seed) | 4 周期 · 0 抖动 · 逐比特等价 | `16.00 ns` | `6.21 ns` | `-194.0` / `-0.23` | `-217.8` / `-0.25` *(过拟合警告)* | `100.0%` | `49.01 / 100` |
| **`ofi_mm_v1_fast`** (进化版) | **2 周期 · 0 DSP · 0 抖动 · 逐比特等价** | **`8.00 ns`** (`2.0×`) | **`3.10 ns`** (`2.0×`) | **`+419.8`** / **`1.41`** | **`+280.4`** / **`0.91`** *(零过拟合)* | **`100.0%`** | **`77.03 / 100`** |

*\*上表延迟口径为 `Verilator 实测周期数 ÷ 板卡目标主频`（`target_clock_estimate`）；在装有 Vivado 的 Linux 宿主机上可通过 `tickforge synth-ooc` / `--use-vivado` 执行真实物理 Post-PnR 时序签核。*

| 延迟 × 收益敏感度对比（FPGA ns vs CPU µs） | 实时 Binance 影子交易 + Verilator RTL 审计 |
| --- | --- |
| ![延迟收益曲线](docs/screenshots/latency_alpha_portal.png) | ![实盘影子交易](docs/screenshots/live_crypto_shadow_portal.png) |

---

## 3 分钟快速上手（独立运行）

```bash
git clone https://github.com/Shameless0817/tickforge.git
cd tickforge
uv sync --dev --python 3.12

# 1. 校验冻结壳与硬件硬风控 SHA-256 锁 + 运行全量测试（15 项测试含真实 Verilator 与实时 WS）
uv run tickforge verify-frozen
uv run pytest -v

# 2. 运行 3 个独立上手示例
uv run python examples/01_verify_rtl.py
uv run python examples/02_latency_vs_alpha.py
uv run python examples/03_live_binance_paper.py

# 3. 实时抓取 Binance 公开行情跑影子交易 + 会话后 Verilator RTL 逐比特审计
uv run tickforge paper --venue binance-vision --symbol BTCUSDT \
  --strategy-dir hardware/strategies/ofi_mm_v1_fast --duration 20 --verbose-fills

# 4. 本地预览交互式展示门户
uv run tickforge serve-site --port 18910
```

> **研究与仿真声明**：本项目为开源科研与硬件验证原型，不构成任何投资或交易建议。影子交易仅只读订阅公开行情流，不发送任何实盘订单。详见 [DISCLAIMER.md](DISCLAIMER.md)。
