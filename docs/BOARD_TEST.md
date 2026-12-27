# U50 isolated self-test

`tickforge_selftest` has only `ap_clk`, `ap_rst_n` and **one AXI4-Lite slave**.
It replays and captures the [routed v2 logic](NET_DATAPATH_V2.md) entirely in
local RAM. No DMA, HBM, GT, QSFP, MAC or cable. Only host register reads
return results. It tests MAC-side input to MAC-side output, not the network,
the exchange, or a live gateway. Local verification uses Verilator and a
compiled XRT stub. Routed alone in Vivado
2022.2 on 25 December 2026, this kernel met 156.25 MHz with +0.183 ns setup and
+0.028 ns hold slack, no failing endpoint, 25,563 LUTs.

**The first link with the U50 shell failed** on 24 December 2026: -0.679 ns, 2,226
failing endpoints, no image. Routed alone, the same kernel had met. Two paths caused
all of it: a stop that ran from the guard through the order queue and the arbiter back
into the guard in one cycle, and a report register of the replay unit absorbed into
block RAM. Both were changed, and **the second link met timing** on 25 December: +0.055 ns
setup and +0.009 ns hold for the whole design, +0.185 and +0.010 ns for the kernel, 26,321
LUTs. Image UUID `ed4556fd-ba3c-6ade-2c25-5c3f80e79417`; receipts are in
`data/vivado_receipts_net/selftest_u50_shell_*`.

## Result on a card

**All 15 scenarios passed on an Alveo U50 on 26 December 2026**, one iteration each. All 5,632 captured output
beats and the final state words are byte for byte what the reference model predicts, and every latency counted
by the hardware equals the simulated one.

| Measured on the card | First beat in to first beat out | Last beat in to first beat out |
| --- | --- | --- |
| Native, 96-byte frame | 18 cycles, **115.2 ns** | 7 cycles, 44.8 ns |
| ITCH add, 100-byte frame | 25 cycles, 160.0 ns | 13 cycles, 83.2 ns |

The kernel clock was counted at 156.262 MHz against the host's clock, 0.008% above nominal. XRT reported 17.4 W for
the whole card after the run.

What this does **not** show: the frames came from memory inside the chip. No network port, MAC, transceiver,
cable or exchange was involved, and those add their own latency. One short run says nothing about hours of
operation. Receipt and raw captures: `data/u50_card_run/`; `tests/test_card_run.py` compares them again with the
current reference model, and `python scripts/u50_receipt_summary.py data/u50_card_run/receipt.json`
prints a compact summary.

![Real AMD Alveo U50 on-card self-test terminal recording](screenshots/u50_card_selftest.gif)

*25 s unedited terminal recording of a repeat run of the same image on `0000:01:00.1` (156.260 MHz counted, 21.7 W / 76 °C warm board): [MP4](screenshots/u50_card_selftest.mp4) · [asciinema `.cast`](screenshots/u50_card_selftest.cast).*

## Run in order

Use Bash at the repo root as a normal user. Set `PY` to the absolute project
Python 3.11+ executable (including pytest), `W` to the absolute build root,
and `VITIS` to the Vitis 2022.2 directory. Stop on any unexpected result.
Only **step 4** opens a device.

1. Read-only inventory, then generate the 15 scenarios. Preflight needs only
   system Python 3.8 and reads sysfs and local files. Expect one line per
   check and `PENDING` for checks without an image or vectors.

```bash
set -e
: "${PY:?}" "${W:?}" "${VITIS:?}"
BDF=0000:01:00.1
OLD=00000000-0000-0000-0000-000000000000
py() { env -u PYTHONHOME -u PYTHONPATH "$PY" -B "$@"; }
ctl() { env -u PYTHONHOME -u PYTHONPATH /usr/bin/python3.8 -B -S -m hardware.board.run_card "$@"; }
ctl --preflight "$BDF"
py -m hardware.board.prepare "$W/vectors"
```

   Use the user function `.1` (`0x5021`), never management `.0` (`0x5020`).
   Expect `ready=0x1` or `1`, `dev_offline=0`, and matching resident UUIDs
   in `xclbinuuid` and `kdsstat`. Zero means **no user image**. If nonzero,
   stop and consult the owner before using their `--current-uuid "$OLD"`.
   No outstanding execs, foreign clients or unexplained contexts are allowed;
   `total execs` is history. Missing or unparseable data stops the run.

2. Build. Each stage requires 20 GiB available RAM; OOC and package each
   need 4 GiB free disk, link needs 20 GiB. The link watchdog checks every
   second; below 10 GiB it stops only its own process group (TERM then KILL).
   Builds use nice 15, idle I/O, ≤4 CPUs, two synth and two implementation
   jobs. Keep `link/{signoff,reports,logs,temp}` for review.

```bash
source /opt/xilinx/xrt/setup.sh
fpga() ( source "$VITIS/settings64.sh"; py -m hardware.board.build "$1" "$W"; )
fpga ooc       # skip if the matching OOC run in $W/ooc already passed
# Inspect $W/ooc/signoff before proceeding.
fpga package
fpga link
```

   Do not reuse a failed stage. `gen_config.py` checks the receipt and both
   locks and uses `RiskLimitsV2.rtl_parameters()`. Signoff reads the final
   checkpoint: kernel clock 6.400 ns, nonnegative setup and hold for the
   kernel and for the whole shell, and a clock generator fed by the card's
   fixed 100 MHz (×9.375 ÷6). **The image's clock table does not list this
   clock.** Its `DATA_CLK` at 300 MHz belongs to the shell and is only recorded.
   v++ stores the `user_managed` kernel as `AP_CTRL_NONE`; XRT 2.14 lets only
   `xrt::ip` use that, which is what the helper does.
   If a link finished but its signoff did not, `fpga certify` reads it again.

3. Compile the XRT 2.14.354 helper, then check the exact files and preview.
   Neither command below the compiler starts the helper. Expect all checks
   `OK`, then `DRY RUN` with the replacement UUID, SHA-256 and scenario list.

```bash
g++ -std=c++17 -O2 -Wall -Wextra -I/opt/xilinx/xrt/include hardware/board/xrt_bridge.cpp \
  -L/opt/xilinx/xrt/lib -Wl,-rpath,/opt/xilinx/xrt/lib -lxrt_coreutil -lxrt_core -luuid -pthread -o "$W/xrt_bridge"
X="$W/link/tickforge_selftest.xclbin"
opts=(--vectors "$W/vectors" --xclbin "$X" --bridge "$W/xrt_bridge" --current-uuid "$OLD" --iterations 1 --out "$W/card-raw")
ctl --preflight "$BDF" "${opts[@]}"
ctl --preview-bdf "$BDF" "${opts[@]}"
```

   The image VBNV must be `xilinx_u50_gen3x16_xdma_5_202210_1`. The ROM
   `xilinx_u50_gen3x16_xdma_base_5` is a different stage. The card's
   `interface_uuids` value (`16e2362f82d2feab35529da27134b76d` here) must
   appear in **section 20, PARTITION_METADATA**, not the zeroed header slot.

4. **Stop for owner approval and an exclusive allocation.** LOAD replaces
   existing user logic and loses its volatile state. Have the owner approve
   the BDF, `OLD` (including empty), new UUID `NEW`, image SHA-256 `SHA`,
   exact command and iterations. Set `NEW` and `SHA` from that approval.
   For nonempty `OLD`, first secure the original image and checkpoint.
   `--exclusive` attests to the reservation; advisory locking and repeated
   `kdsstat` snapshots cannot prevent a noncooperating client from racing.

```bash
: "${NEW:?owner-approved UUID}" "${SHA:?owner-approved SHA-256}"
rc=0
ctl --execute "$BDF" "${opts[@]}" --exclusive --image-uuid "$NEW" --image-sha256 "$SHA" || rc=$?
py -m hardware.board.check "$W/vectors" "$W/card-raw" "$W/card.json" || rc=$?
test "$rc" -eq 0
```

   Python repeats preflight. Only the C++ helper opens the device. After
   OPEN, recheck files, UUIDs and clients (only the helper PID may appear),
   then issue a separate LOAD. Check live CU ABI and source ID before GO.
   Expect 15 PASS rows and `card: PASS`. The offline checker also records
   failures. Keep raw files and `card.json`, including XRT temperature and
   power where supported.

The receipt separates requested and counted Hz. Three 0.5 s
counter/host-monotonic samples must each be 156.25 MHz within 0.1%, with
spread ≤0.1% of the median. Only that median is used
for nanoseconds. For an approved soak change `--iterations` in the preview
and run together (1–4096), with a fresh output directory.

Ctrl-C requests stop after the current iteration. The driver verifies **CU**
reset; the helper also requests it on EOF, TERM, broken pipes or exceptions
when the CU is identified. Loss of MMIO, an unknown ABI or SIGKILL of the
helper can prevent verification. Runs are finite even then; stop and notify
the owner. Never reset, reflash or hot-plug the card. **Our image stays
loaded until the next user loads theirs.** If `OLD` was zero there is nothing
to restore. Otherwise the owner can separately reload their saved xclbin,
verify `OLD` and restore their checkpoint. A UUID alone is not a backup.

Optional offline rehearsal after preparation (Verilator, same AXI driver,
no XRT; expect `verilator: PASS`, `measured: null`):

```bash
py -m hardware.board.sim "$W/sim"
ctl --vectors "$W/vectors" --sim "$W/sim/obj/Vtickforge_selftest" --iterations 3 --out "$W/sim-raw"
py -m hardware.board.check "$W/vectors" "$W/sim-raw" "$W/sim.json"
```

## ABI and interpretation

32-bit little-endian register byte offsets. Unmapped or misaligned accesses
return DECERR, illegal commands and protected accesses SLVERR. AW and W may
arrive independently. Use full strobes on commands, PUSH and capture index.

- `00/04` TFST and ABI `00010000`; `08` busy/done/DUT-held/stopping bits
  0–3; `0c` sticky errors; `10` command 1 GO, 2 STOP, 4 CU reset/clear.
- `14` loaded rows, `18/1c` time start low/high, `20` unsigned Q16.16 ns
  step, `24` repetitions (hardware 0 until STOP), `28/2c/30` expected CRC,
  stamp sum, beat count. `34/38/3c/40` stored beats/passes/failures/first
  bad iteration (one-based); `44/48` observed CRC/sum.
- `4c/50` free-running counter (read low latches high), `54` scheduled
  reports, `58/5c` capacities, `60..7c` source SHA-256 low word first.
- `80..b4` stage 14 words then `b8=1` appends. Words 0–3: A/B data low/high.
  Word 4: A/B low/high halfwords with keep[7:0], valid/last/user bits 8–10.
  Word 5: TX ready, kill, synchronized, ITCH bits 0–3, clear mask 4–7,
  report posted bit 8, A/B latency tags 9/10. Words 6–13: execution TickMsg.
- `c0` beat index, `c4..d0` stamp, data low/high, keep/last/user (bits 0–9).
  `100..28c` 100 final words: v2 `COUNTERS` order (64-bit expected/missing),
  status masks, report count, four lanes of ten words each, latency count
  and first/last min/max/sum, sizes, errors and accepted-report folds. Exact
  packing is in `prepare.py`. Results are frozen until CU reset.

4,096 rows per iteration (`4096 / measured_Hz` seconds of replay), including
four reset rows and at least 544 quiet drain rows. 2,048 capture beats fit.
One row per clock; time is `start + floor(row × step / 65536)`. The silence
test accelerates logical time. Report RAM stores one release row per post;
the prefetched port holds valid/data until ready. It advances exactly once per
handshake and checks the final accepted count. RX never waits for reports.

Stimulus RAM, report lookahead, all DUT inputs and time are registered.
Output taps sample both sides and the row number together; the last result
bank samples before reset takes effect. Only isolated tagged triggers count:
actual RX first/last to the next accepted TX first beat. The simulation-only
port bind checks every input and acceptance independently of wrapper stamps.
Simulated first/last: **18/7 native, 25/13 ITCH, 19/7 VLAN** in cycles.

Each iteration scans stored beats including stamps and the final state with
CRC-32 plus a separate stamp sum modulo 2³². One bit changes CRC; translating
a nonempty capture by a cycle changes the sum. The first failure stops and
freezes evidence. Error bits 0–10: load overflow, invalid row, capture
overflow, missing reports, incomplete frame/probe, bad tag, time wrap,
signature, count, drain, iteration overflow. Any error fails the run.
