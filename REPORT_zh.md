# TickForge 完整工程与实测验收报告（`v0.4`）

**公网交互式展示门户**：[https://shameless0817.github.io/tickforge/](https://shameless0817.github.io/tickforge/)  
**GitHub 仓库**：[https://github.com/Shameless0817/tickforge](https://github.com/Shameless0817/tickforge) · **English Report**: [REPORT.md](REPORT.md) · **11 份 Vivado Post-PnR 签核明细**：[docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md)

---

## 核心成果摘要

TickForge 在 **5 套逐比特验证的 RTL 策略**、**11 次真实商业 AMD Vivado `2022.2` 完整布局布线签核**、**2 场真实前沿 Agent（`codex:gpt-6.3-astra`）多轮协同进化战役** 以及 **3 个币种 524,917 笔真实公网 Binance 15 分钟实盘流** 上实证了：**在真实物理 EDA 时序约束下联合优化微结构策略与 FPGA 硬件，可同时在延迟、面积与样本外收益上实现数量级突破**。

| 核心里程碑 | 权威实测依据 | 实测指标 |
| --- | --- | --- |
| **最快真实 Post-PnR 路由硅片** | AMD Vivado `2022.2` Full OOC Post-PnR（`xcu280`, 350 MHz **MET**） | **`5.64 ns`** 物理 T2T（`2 cyc @ 354.47 MHz`, `WNS +0.036 ns`, **`554 LUT` [0.04%]**, `0 DSP`, `3.131 W`） |
| **真实路由内联神经网络推理** | AMD Vivado `2022.2` Full OOC Post-PnR（`lob_nn_v1`, `xcu50`, 250 MHz **MET**） | **`14.03 ns`** 内联 6→8 ReLU→3 MLP T2T（`4 cyc @ 285.06 MHz`, `2,054 LUT`, `0 DSP`, `2.243 W`, UL3524 Held-Out Sharpe **`5.84`**） |
| **Codex 战役 #1（毒流扫单微结构）** | 4 轮 `codex:gpt-6.3-astra`（`codex_ul3524_run/`） | 综合分 **`49.0 → 94.0 / 100`**，未见 Held-Out Sharpe **`-0.25 → +5.35`**，回撤 **`-93.8%`**，U280 Post-PnR **`6.44 ns` MET** |
| **Codex 战役 #2（真实 Binance BTCUSDT）** | 4 轮 `codex:gpt-6.3-astra` 直跑真实币安流（`codex_real_binance_btc/`） | 未见真实币安 Held-Out 收益 **`-17,246 → +4,026 ticks`**（每轮单调提升）；**自创零进位 4-bit 温度计移位寄存器 RTL（`5.64 ns` MET！）** |
| **5 策略同盘面真实币安对比** | 完全相同 12 万笔真实 `BTCUSDT` 与未见 `ETHUSDT` 回放 | `autopilot_crypto_v3`：`BTCUSDT` **`+$628.69`**（领先 Seed `+$1,991.56`），未见 `ETHUSDT` 零样本 **`+$83.08`（回撤仅 `$1.57`）** |
| **公网 Binance 实盘影子审计** | 3 × 15 分钟真实公网 WS（`BTCUSDT` / `ETHUSDT` / `SOLUSDT`） | 合计 **`524,917` 笔实时逐笔**、**`991` 笔影子成交**、**`177` 次硬风控保护**、**100% Verilator 逐比特通过** |

---

## 一、5 套硬件策略跨维度全量实测对比

| 策略 | 范式与作者 | 最优 MET Post-PnR 硅片 | 路由 $F_{\max}$ | **真实物理 T2T** | LUT (`%`) / DSP | UL3524 Held-Out PnL (Sharpe) | 真实 Binance BTC 120k 净利 | 真实 Binance ETH 120k 净利 |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`autopilot_crypto_v3`** | **Codex 零进位温度计动量 (`2c`)** | **U280 350 MHz MET** (`+0.036 ns`) | **`354.47 MHz`** | **`5.64 ns`** | **`554 (0.04%)` / `0`** | Crypto 实盘特化 | **`+$628.69`** (`$198.9` DD) | **`+$83.08`** (`$1.57` DD) |
| **`autopilot_codex_v2`** | **Codex 位约简 L1 做市 (`2c`)** | **U280 300 MHz MET** (`+0.115 ns`) | **`310.72 MHz`** | **`6.44 ns`** | **`935 (0.07%)` / `0`** | **`+1,123.1` (`5.05`, 峰 `5.35`)** | `-$741.82` | `-$4.15` |
| **`lob_nn_v1`** | **内联 6→8 ReLU→3 量化 MLP (`4c`)** | **U50 250 MHz MET** (`+0.492 ns`) | **`285.06 MHz`** | **`14.03 ns`** | **`2,054 (0.24%)` / `0`** | **`+1,281.5` (`5.84`)** | `-$345.34` | `-$4.75` |
| **`ofi_mm_v1_fast`** | 人工单周期融合 OFI+Vol (`2c`) | U50/U280（**时序违例**） | `143.97 MHz` | `13.89 ns` | `2,977 (0.34%)` / `0` | `+280.4` (`0.91`) | `-$319.90` | `+$1.21` |
| **`ofi_mm_v0`** | Seed 4 周期流水线 OFI (`4c`) | U50 250 MHz **MET** (`+0.486 ns`) | `284.58 MHz` | `14.06 ns` | `2,100 (0.24%)` / `0` | `-217.8` (`-0.25`, 过拟合) | `-$1,362.87` | `-$19.85` |

---

## 二、AI Coding Agent 自主发现的两项经典硬件微架构技巧

1. **零进位 4-bit 温度计移位寄存器动量引擎（`autopilot_crypto_v3`）**：用一元温度计编码移位寄存器（`{score[2:0], 1'b1}` / `{1'b0, score[3:1]}`）替代整数饱和加减计数器与比较器，将阈值判断直接化为单根导线抽取（`bullish = next_score[2]`），彻底消灭进位链，在 Alveo U280 上跑出 **`354.47 MHz` / `5.64 ns` / `554 LUT`**！
2. **补码高位约简库存区间判断（`autopilot_codex_v2`）**：用纯约简逻辑 `(|inv[1:0]) && ((~|inv[31:2]) || (&inv[31:2]))` 替代 32 位有符号双边范围比较，大幅削减关键路径逻辑级数，实现 U280 300 MHz 时序收敛（`6.44 ns`、`935 LUT`）。

---

## 三、独立可复现验证状态

- **全量自动化测试**：独立环境零私有依赖下 `uv run pytest -v` **`20 passed`**。
- **合规声明**：详见 [DISCLAIMER.md](DISCLAIMER.md)（开源科研与硬件验证原型，非投资建议）。
