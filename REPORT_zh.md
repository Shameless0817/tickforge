# TickForge 完整工程与实测验收报告（`v0.3`）

**公网交互式展示门户**：[https://shameless0817.github.io/tickforge/](https://shameless0817.github.io/tickforge/)  
**GitHub 仓库**：[https://github.com/Shameless0817/tickforge](https://github.com/Shameless0817/tickforge) · **English Report**: [REPORT.md](REPORT.md) · **Vivado 签核明细**：[docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md)

---

## 核心结论摘要

TickForge 是一套端到端的 **AI Agent × FPGA 高频交易协同进化系统原型**，用四组 100% 真实实测证据验证了：**在真实物理 EDA 布局布线约束下联合优化盘口微结构策略与 FPGA RTL 微架构，能够同时全面碾压纯软件量化与仅看周期数的朴素 RTL 优化**。

本报告所有数据均来自四条真实工具链实测（零虚构、零估算替代实测）：
1. **商业 AMD Vivado `2022.2` 完整 OOC Post-PnR 布局布线**（`synth_design → opt_design → place_design → route_design`），在真实 Alveo U50 (`xcu50-fsvh2104-2-e`) 与 Alveo U280 (`xcu280-fsvh2892-2L-e`) 硅片上完成 **5 份真实路由签核**。
2. **Verilator `5.054` 周期精确 RTL 仿真**（运行在 SHA-256 冻结外壳与 6 重不可篡改硬件硬风控 `hard_risk_guard.sv` 之后，100% 逐比特等价、0 抖动、0 `-Wall` 警告，全通反压/软复位/Kill-Switch 压测）。
3. **真实前沿 Coding Agent（`codex:gpt-6.3-astra`）4 轮自主 Co-Design Autopilot 进化**（从 4 周期 Seed 基线出发，严禁窥视 `sealed_heldout`，全自动重构 SystemVerilog RTL 与定点模型）。
4. **美股重叠活跃时段 15 分钟真实公网 Binance WebSocket 影子交易**（`BTCUSDT` + `ETHUSDT`，合计 **454,861 笔实时逐笔**、**988 笔真实影子成交**、100% 通过会话后 Verilator RTL 逐比特审计）。

---

## 一、真实 AMD Vivado `2022.2` Post-PnR 布局布线实测（物理时序为何不可替代）

全部 5 次编译在 `U50_server`（Ubuntu 20.04、12 核、125 GiB 内存、Vivado 2022.2、`maxThreads=2`、`nice -n 15`）上对顶层 `t2t_shell_wrap`（策略核 + 冻结硬风控）执行完整综合、优化、布局与布线：

| 构建实例 | 策略 | 目标硅片与约束 | 时序签核 | 路由后 WNS / WHS | **Post-PnR Kernel $F_{\max}$** | **真实物理 T2T** | LUT (`%`) | FF | DSP | 片上功耗 |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `ofi_mm_v0_u50` | Seed 基线（4 周期） | `xcu50-fsvh2104-2-e` (250 MHz) | **MET** | `+0.486 / +0.010 ns` | `284.58 MHz` | `14.06 ns` | `2,100` (`0.24%`) | `1,432` | `0` | `2.245 W` |
| `ofi_mm_v1_fast_u50` | 人工单周期融合（2 周期） | `xcu50-fsvh2104-2-e` (250 MHz) | **违例** | `-2.946 / +0.012 ns` | `143.97 MHz` | `13.89 ns` | `2,977` (`0.34%`) | `1,020` | `0` | `2.248 W` |
| `ofi_mm_v1_fast_u280` | 人工单周期融合（2 周期） | `xcu280-fsvh2892-2L-e` (300 MHz) | **违例** | `-3.477 / +0.011 ns` | `146.84 MHz` | `13.62 ns` | `2,993` (`0.23%`) | `1,020` | `0` | `3.169 W` |
| **`autopilot_codex_v2_u50`** | **Codex AI 自主设计（2 周期）** | **`xcu50-fsvh2104-2-e` (250 MHz)** | **MET** | **`+0.618 / +0.015 ns`** | **`295.68 MHz`** | **`6.76 ns`** | **`931` (`0.11%`)** | **`729`** | **`0`** | **`2.216 W`** |
| **`autopilot_codex_v2_u280`** | **Codex AI 自主设计（2 周期）** | **`xcu280-fsvh2892-2L-e` (300 MHz)** | **MET** | **`+0.115 / +0.011 ns`** | **`310.72 MHz`** | **`6.44 ns`** | **`935` (`0.07%`)** | **`729`** | **`0`** | **`3.132 W`** |

### 核心硬件洞察
- **只看周期数会严重误判**：人工把 OFI + 波动率 EMA + 动态点差 + 钳位硬塞进 1 个周期（`ofi_mm_v1_fast`）虽然把周期减半（`4 → 2`），但真实 Vivado 路由暴露出 **`6.95 ns` 组合关键路径（`WNS = -2.946 ns`、真实主频暴跌至 `143.97 MHz`）**，真实物理延迟 `13.89 ns` 几乎没比 Seed (`14.06 ns`) 快！
- **真正的 Strategy × Silicon 协同优化实现全维碾压**：`codex:gpt-6.3-astra` 自主砍掉冗长的多级 EMA 链，改用浅层并行比较器 + 补码位约简范围判断（`(~|inventory_q[31:2]) || (&inventory_q[31:2])`），代码压缩至 115 行纯 LUT SystemVerilog，在 **Alveo U280 300 MHz 一次时序收敛（`WNS = +0.115 ns`、真实 Post-PnR $F_{\max} = \mathbf{310.72\text{ MHz}}$）**，**真实物理延迟压到 `6.44 ns`**（比 Seed 快 **`2.18×`**、比人工 v1 快 **`2.11×`**），同时 LUT 面积暴降 **`68.7%`**（仅 `931 LUT`，占 U50 芯片 `0.11%`）！

---

## 二、真实 `codex:gpt-6.3-astra` 4 轮 Autopilot 协同进化轨迹

从 `ofi_mm_v0`（Seed，4 周期）出发，在严格封锁 `sealed_heldout` 的条件下，Codex 自主完成 4 轮 RTL + 策略迭代（轨迹完整保存在 `data/autopilot_campaigns/codex_ul3524_run/trajectory.json`）：

| 轮次 | Agent | RTL 改动 (`strategy_core.sv`) | 周期 / 延迟 (UL3524) | Val 净收益 (Sharpe) | **未见 Held-Out 净收益 (Sharpe)** | Val 最大回撤 | FPGA vs CPU 优势 | 综合分 |
| :---: | --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `0` | Seed 基线 (`ofi_mm_v0`) | `+0 / -0` | `4 cyc` / `6.21 ns` | `-194.0` (`-0.23`) | `-217.8` (`-0.25`, 过拟合) | `960.4` | `+1,308.1` | `49.01` |
| `1` | `codex:gpt-6.3-astra` | `+50 / -343` | **`2 cyc` / `3.10 ns`** | `+668.6` (`3.60`) | `+1,042.0` (`4.76`) | `116.9` | `+1,644.6` | `94.00` |
| `2` | `codex:gpt-6.3-astra` | `+38 / -29` | **`2 cyc` / `3.10 ns`** | `+720.1` (`3.72`) | **`+1,198.6` (`5.35`)** | `83.4` | **`+2,192.1`** | `94.00` |
| `3` | `codex:gpt-6.3-astra` | `+9 / -3` | **`2 cyc` / `3.10 ns`** | `+756.7` (`4.43`) | `+1,105.3` (`5.33`) | `59.2` | `+2,117.5` | `94.00` |
| `4` | `codex:gpt-6.3-astra` | `+17 / -17` | **`2 cyc` / `3.10 ns`** | **`+762.8` (`4.44`)** | `+1,123.1` (`5.21`) | **`59.1`** | `+2,102.7` | **`94.00`** |

---

## 三、活跃时段 15 分钟真实公网 Binance WebSocket 影子交易实录

在周一晚美盘重叠活跃时段（`15:33–15:48 UTC`）直连公网 `binance-vision` 公开逐笔流（只读零 API Key、零实盘下单，数据固化于 `data/live_sessions/`）：

| 实盘会话 | 录制时长 | 真实逐笔数 | 行情速率 | 影子委托 | Maker / Taker 成交 | 硬件硬风控实时拦截 | 结束库存 | 实时 MTM 净盈亏 | 会话后 Verilator RTL 审计 |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`binance-vision:BTCUSDT`** (`ofi_mm_v1_fast` @ UL3524) | `910.0 s` (`15.2 min`) | **`275,545`** | `302.8 msg/s` | `221,428` | `936 / 9`（成交 `66.35 BTC`） | **`177` 次实时触发保护** | `-19 lots` | `-$631.94` *(15 分钟单边急涨 `+$203`)* | **`PASS` · 100% 逐比特 · `2 cyc` · `0` 抖动 · KillSwitch OK** |
| **`binance-vision:ETHUSDT`** (`ofi_mm_v1_fast` @ U50) | `908.4 s` (`15.1 min`) | **`179,316`** | `197.4 msg/s` | `125,376` | `43 / 0`（成交 `7.30 ETH`） | `0` | `-2 lots` | `-$0.22` *(最大回撤 `$8.93`)* | **`PASS` · 100% 逐比特 · `2 cyc` · `0` 抖动 · KillSwitch OK** |

- 完整揭示了真实市场规律：在 `BTCUSDT` 15 分钟单边暴拉 `+$203` 期间，冻结的 `HardRiskGuard` 实时拦截了 **177 次超限风险单** 牢牢守住安全底线，同时忠实反映了对称做市在强单边趋势下的逆向选择成本；在震荡的 `ETHUSDT` 上则实现了 43 笔干净的 Post-Only 被动成交与近乎零库存收尾（`-2 lots`、`-$0.22`）。

---

## 四、可复现性与工程测试状态

- **零私有依赖独立运行**：`uv sync --dev --python 3.12 && uv run pytest -v` 在无 `../silicothon` 环境下全量 **`15 passed`**；安装 `silicothon/hwforge` 后自动启用完整多厂商 EDA 集成。
- **合规边界**：详见 [DISCLAIMER.md](DISCLAIMER.md)。
