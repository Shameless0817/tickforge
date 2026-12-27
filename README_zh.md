<h1 align="center">TickForge</h1>

<p align="center"><b>面向高频交易的 AI Agent × FPGA 协同进化系统原型</b></p>
<p align="center"><i>「预测决定信号的寿命，芯片决定你能否赶在截止前行动。」</i></p>

<p align="center">
  <a href="README.md">English</a> · <b>简体中文</b> · <a href="https://shameless0817.github.io/tickforge/">公网交互式展示门户 ↗</a> · <a href="REPORT_zh.md">完整实测报告</a> · <a href="docs/VIVADO_PNR_REPORT.md">11 份 Vivado Post-PnR 签核</a> · <a href="DISCLAIMER.md">免责声明</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Tests-500%2B%20passed%20(Real%20Verilator)-059669" alt="Tests">
  <img src="https://img.shields.io/badge/Vivado%20Post--PnR-5.64%20ns%20@%20354.5%20MHz%20(U280%20MET)-059669" alt="5.64 ns Post-PnR">
  <img src="https://img.shields.io/badge/Inline%20MLP%20RTL-14.03%20ns%20@%20285.1%20MHz%20(U50%20MET)-7c3aed" alt="14.03 ns Inline NN">
  <img src="https://img.shields.io/badge/Recorded%20Binance-524%2C917%20Ticks%20(3%20Pairs)-2563eb" alt="录制的 Binance 行情">
  <img src="https://img.shields.io/badge/License-Apache%202.0-18181b" alt="Apache 2.0">
</p>

TickForge 把 **量化微结构策略研发** 与 **纳秒级 FPGA 硬件综合** 打通为同一协同进化闭环。所有策略运行在 **SHA-256 锁定外壳与 6 重不可篡改硬件硬风控** 之后，在 **Verilator 中与 Python 模型逐比特一致**，并用 **AMD Vivado `2022.2` 布局布线**（11 次中 6 次达标，未达标的也照实列出），再把布线后的延迟 `T2T_ns` 注入 **延迟感知撮合回测** 与 **Binance / OKX 公开行情 WebSocket 影子交易**（模拟成交，不发真实订单）。

![TickForge 交互式展示门户](docs/screenshots/overview_portal.png)

---

## 真实 AMD Vivado `2022.2` Post-PnR 与 5 大策略跨范式实测

| 策略 | 范式与作者 | 最优 MET 硅片 | **Post-PnR $F_{\max}$** | **真实物理 T2T** | LUT (`%`) / DSP | 合成行情 Held-Out PnL (Sharpe)† | BTC 模拟盈亏（10 基点费率）* | ETH 模拟盈亏（10 基点费率）* |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`autopilot_crypto_v3`** | **Codex 零进位温度计动量 (`2c`)** | **U280 350 MHz MET** (`+0.036 ns`) | **`354.47 MHz`** | **`5.64 ns`** | **`554 (0.04%)` / `0`** | `-10,334.4` (`-6.22`) | `-$6,862.83` | `-$712.59` |
| **`autopilot_codex_v2`** | **Codex 位约简 L1 做市 (`2c`)** | **U280 300 MHz MET** (`+0.115 ns`) | **`310.72 MHz`** | **`6.44 ns`** | **`935 (0.07%)` / `0`** | `+108.3` (`0.67`) | `-$4,440.59` | `-$146.35` |
| **`lob_nn_v1`** | **内联 6→8 ReLU→3 量化 MLP (`4c`)** | **U50 250 MHz MET** (`+0.492 ns`) | **`285.06 MHz`** | **`14.03 ns`** | **`2,054 (0.24%)` / `0`** | `+29.6` (`0.22`) | `-$946.57` | `-$51.37` |
| **`ofi_mm_v1_fast`** | 人工单周期融合 OFI+Vol (`2c`) | U50/U280（**时序违例**） | `143.97 MHz` | `13.89 ns` | `2,977 (0.34%)` / `0` | `-131.5` (`-0.99`) | `-$1,955.38` | `-$5.30` |
| **`ofi_mm_v0`** | Seed 4 周期流水线 OFI (`4c`) | U50 250 MHz **MET** (`+0.486 ns`) | `284.58 MHz` | `14.06 ns` | `2,100 (0.24%)` / `0` | `-386.6` (`-0.70`) | `-$8,662.43` | `-$197.10` |

\* **扣除真实手续费后，这里没有一套策略盈利。** 以上是在录制行情上做的模拟回放，每笔成交按现货基础档 10 个基点收费。`v0.7` 之前的版本只收约 0.007 个基点，因此 `autopilot_crypto_v3` 在 BTC 上显示为 +$628.69；它每次成交都是吃单，BTC 约 0.85 个基点、ETH 约 1.06 个基点就归零。合成行情一列仍用很小的固定费率，因为合成价格没有对应的真实交易所。历史数据上的滚动检验见 [research/RESULTS.md](research/RESULTS.md)。

† **合成行情一栏（`v0.7` 更正）。** 结果对应同一行的板卡，按其目标频率和 140 ns 链路计算。此前版本在这里填的是 UL3524 的结果（`autopilot_codex_v2` 为 `+1,123.1`，`lob_nn_v1` 为 `+1,281.5`），前提是 7 ns 链路和约 645 MHz。没有任何设计在该器件上布过线，所有器件上布线后的最高频率是 354 MHz。在布过线的板卡上，最好的两套接近于零，其余亏损。

- **6 ns 以内的布线后逻辑延迟（U280 `5.64 ns` MET）**：`codex:gpt-6.3-astra` 写出 3-bit 一元温度计移位寄存器动量 RTL（`autopilot_crypto_v3`），仅用 **`554 LUT`（占 U280 `0.04%`、`0 DSP`）** 在 350 MHz 收敛（`354.47 MHz`）。这里的 T2T 是布线后最高频率下的两拍，只含片上逻辑，不含网口和网络，也没有上板实测。
- **`14.03 ns` 真实路由内联神经网络推理（`lob_nn_v1`）**：全展开 0-DSP 量化 6→8 ReLU→3 MLP 在 Alveo U50 250 MHz 一次收敛（`285.06 MHz`、`2,054 LUT`、`2.243 W`）。在该板卡上，合成行情 Held-Out Sharpe 为 `0.22`。
- **录制 524,917 笔公开 Binance 行情**：覆盖 `BTCUSDT`、`ETHUSDT`、`SOLUSDT` 三场 15 分钟录制。每场前 2,000 笔（共 6,000 笔）送进 Verilator 跑真实 RTL，与参考模型逐比特一致；其余用参考模型回放。详见 [REPORT_zh.md](REPORT_zh.md) 与 [docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md)。

---

## 策略核心之外

**目前还不能用于真实资金**，哪些已经验证、哪些没有，见 [docs/READINESS.md](docs/READINESS.md)。

- **[硬件风控 v2](docs/RISK_GUARD_V2.md)**：亏损限额计入手续费，在途订单计入仓位，检测行情断档和过期，急停自动撤单，每个品种单独设限额。已在 Verilator 中核对，并随网络通路一起完成布线。
- **[网络通路](docs/NET_DATAPATH.md)**：从以太网/UDP 行情包到订单包，支持两路冗余行情和 ITCH 5.0 订单簿。[第二版](docs/NET_DATAPATH_V2.md)接入了硬件风控 v2，在 U50 上布局布线后达到 156.25 MHz：从首拍进到首拍出 18 个周期，即 115.2 ns，不含 MAC、收发器和板卡。[在真实 U50 上的自测](docs/BOARD_TEST.md#result-on-a-card)用片内存储的数据包，输出与仿真逐字节、逐周期一致；网口还没有测过。适合用组播发行情的交易所，无法连接 Binance 或 OKX。
- **[下单网关](docs/EXECUTION_GATEWAY.md)**：只连测试网，默认只演练，支持对账、崩溃恢复和急停。已在模拟交易所上测试，尚未用真实测试网账号验证。操作见[上线手册](docs/RUNBOOK.md)。
- **[常见策略扣费后还能赚钱吗？](research/RESULTS.md)**：领先-滞后和简单做市不能；资金费率套利能，但 2026 年年化已降到约 1%，而且用不上 FPGA。

### 钻进真实的 Alveo U50：18 拍穿芯与硬件急停同拍拦截

![真实 Alveo U50 9 级硬件流水线与急停拦截实卡数据动画](docs/screenshots/u50_pipeline_demo.gif)

*每一拍脉冲均由真实 Alveo U50（`0000:01:00.1`，镜像 `ed4556fd-ba3c-6ade-2c25-5c3f80e79417`）的实测捕获驱动：实测时钟 156.262 MHz，15 个场景共 5,632 拍输出与仿真逐字节一致（片内存储回放，仅含 MAC 侧逻辑，不含网口）。完整 [45 秒 1080p 60fps 产品宣传片（MP4）](docs/screenshots/tickforge_showcase_45s.mp4) · [网页可交互芯片透视与时序排障剧场](https://shameless0817.github.io/tickforge/#u50) · [25 秒无剪辑真卡终端录屏（GIF）](docs/screenshots/u50_card_selftest.gif)（[MP4](docs/screenshots/u50_card_selftest.mp4) · [`.cast`](docs/screenshots/u50_card_selftest.cast)）。*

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

> **研究与仿真声明**：本项目为开源科研与硬件验证原型，不构成任何投资或交易建议。影子交易只读订阅公开行情，不发送订单。另有独立的下单网关，默认只演练，且只能连接币安测试网，无法连接正式交易所。详见 [DISCLAIMER.md](DISCLAIMER.md)。
