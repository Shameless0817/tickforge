<h1 align="center">TickForge</h1>

<p align="center"><b>面向高频交易的 AI Agent × FPGA 协同进化系统原型</b></p>
<p align="center"><i>「预测决定信号的寿命，芯片决定你能否赶在截止前行动。」</i></p>

<p align="center">
  <a href="README.md">English</a> · <b>简体中文</b> · <a href="https://shameless0817.github.io/tickforge/">公网交互式展示门户 ↗</a> · <a href="REPORT_zh.md">完整实测报告</a> · <a href="docs/VIVADO_PNR_REPORT.md">11 份 Vivado Post-PnR 签核</a> · <a href="DISCLAIMER.md">免责声明</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Tests-24%20passed%20(Real%20Verilator)-059669" alt="Tests">
  <img src="https://img.shields.io/badge/Vivado%20Post--PnR-5.64%20ns%20@%20354.5%20MHz%20(U280%20MET)-059669" alt="5.64 ns Post-PnR">
  <img src="https://img.shields.io/badge/Inline%20MLP%20RTL-14.03%20ns%20@%20285.1%20MHz%20(U50%20MET)-7c3aed" alt="14.03 ns Inline NN">
  <img src="https://img.shields.io/badge/Recorded%20Binance-524%2C917%20Ticks%20(3%20Pairs)-2563eb" alt="录制的 Binance 行情">
  <img src="https://img.shields.io/badge/License-Apache%202.0-18181b" alt="Apache 2.0">
</p>

TickForge 把 **量化微结构策略研发** 与 **纳秒级 FPGA 硬件综合** 打通为同一协同进化闭环。所有策略运行在 **SHA-256 锁定外壳与 6 重不可篡改硬件硬风控** 之后，经 **Verilator 100% 逐比特零抖动验证** 与 **11 份真实商业 AMD Vivado `2022.2` Post-PnR 路由签核**，把物理延迟 `T2T_ns` 直接注入 **延迟感知撮合回测** 与 **Binance / OKX 公开行情 WebSocket 影子交易**（模拟成交，不发真实订单）。

![TickForge 交互式展示门户](docs/screenshots/overview_portal.png)

---

## 真实 AMD Vivado `2022.2` Post-PnR 与 5 大策略跨范式实测

| 策略 | 范式与作者 | 最优 MET 硅片 | **Post-PnR $F_{\max}$** | **真实物理 T2T** | LUT (`%`) / DSP | 合成行情 Held-Out PnL (Sharpe) | BTC 模拟盈亏（近零费率）* | ETH 模拟盈亏（近零费率）* |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`autopilot_crypto_v3`** | **Codex 零进位温度计动量 (`2c`)** | **U280 350 MHz MET** (`+0.036 ns`) | **`354.47 MHz`** | **`5.64 ns`** | **`554 (0.04%)` / `0`** | `-10,334.4` (`-6.22`) | `+$628.69` (`$198.9` DD) | `+$83.08` (`$1.57` DD) |
| **`autopilot_codex_v2`** | **Codex 位约简 L1 做市 (`2c`)** | **U280 300 MHz MET** (`+0.115 ns`) | **`310.72 MHz`** | **`6.44 ns`** | **`935 (0.07%)` / `0`** | **`+1,123.1` (`5.05`, 峰 `5.35`)** | `-$741.82` | `-$4.15` |
| **`lob_nn_v1`** | **内联 6→8 ReLU→3 量化 MLP (`4c`)** | **U50 250 MHz MET** (`+0.492 ns`) | **`285.06 MHz`** | **`14.03 ns`** | **`2,054 (0.24%)` / `0`** | **`+1,281.5` (`5.84`)** | `-$345.34` | `-$4.75` |
| **`ofi_mm_v1_fast`** | 人工单周期融合 OFI+Vol (`2c`) | U50/U280（**时序违例**） | `143.97 MHz` | `13.89 ns` | `2,977 (0.34%)` / `0` | `+280.4` (`0.91`) | `-$319.90` | `+$1.21` |
| **`ofi_mm_v0`** | Seed 4 周期流水线 OFI (`4c`) | U50 250 MHz **MET** (`+0.486 ns`) | `284.58 MHz` | `14.06 ns` | `2,100 (0.24%)` / `0` | `-217.8` (`-0.25`, 过拟合) | `-$1,362.87` | `-$19.85` |

\* **扣除真实手续费后，这些盈利不成立。** 回放是在录制行情上做的模拟，吃单费率只设为每手 0.30 跳，约 0.007 个基点。`autopilot_crypto_v3` 每次成交都是吃单，BTC 上约 0.85 个基点就归零（ETH 约 1.06）。按常见的 10 个基点现货费率，同一段 BTC 回放约亏 $6,863。BTC 录制同时是 Agent 改进策略的数据来源，不算样本外；ETH 才是。

- **6 ns 以内的布线后逻辑延迟（U280 `5.64 ns` MET）**：`codex:gpt-6.3-astra` 写出 3-bit 一元温度计移位寄存器动量 RTL（`autopilot_crypto_v3`），仅用 **`554 LUT`（占 U280 `0.04%`、`0 DSP`）** 在 350 MHz 收敛（`354.47 MHz`）。这里的 T2T 是布线后最高频率下的两拍，只含片上逻辑，不含网口和网络，也没有上板实测。
- **`14.03 ns` 真实路由内联神经网络推理（`lob_nn_v1`）**：全展开 0-DSP 量化 6→8 ReLU→3 MLP 在 Alveo U50 250 MHz 一次收敛（`285.06 MHz`、`2,054 LUT`、`2.243 W`），UL3524 未见 Held-Out Sharpe 高达 **`5.84`**。
- **录制 524,917 笔公开 Binance 行情**：覆盖 `BTCUSDT`、`ETHUSDT`、`SOLUSDT` 三场 15 分钟录制。每场前 2,000 笔（共 6,000 笔）送进 Verilator 跑真实 RTL，与参考模型逐比特一致；其余用参考模型回放。详见 [REPORT_zh.md](REPORT_zh.md) 与 [docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md)。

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
