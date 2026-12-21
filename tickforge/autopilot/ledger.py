"""Auditable Experiment Ledger tracking Strategy x FPGA iterations, RTL diffs & anti-overfit diagnostics."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class LedgerEntry:
    iteration: int
    timestamp: float
    strategy_id: str
    content_sha256: str
    hdl_language: str
    valid: bool
    composite_score: float
    t2t_p999_ns: float
    jitter_cycles: int
    val_net_pnl_ticks: float
    val_sharpe: float
    heldout_net_pnl_ticks: float | None
    heldout_sharpe: float | None
    fpga_vs_cpu_pnl_adv: float
    overfit_warning: bool
    gate_failures: tuple[str, ...]
    agent_label: str = "baseline"
    latency_cycles: int = 0
    val_max_dd: float = 0.0
    cancel_win_rate: float = 0.0
    hypothesis: str = ""
    rtl_lines_added: int = 0
    rtl_lines_removed: int = 0
    rtl_diff_excerpt: str = ""
    rolled_back: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "iteration": self.iteration,
            "timestamp": round(self.timestamp, 3),
            "strategy_id": self.strategy_id,
            "agent_label": self.agent_label,
            "content_sha256": self.content_sha256,
            "hdl_language": self.hdl_language,
            "valid": self.valid,
            "composite_score": round(self.composite_score, 2),
            "latency_cycles": self.latency_cycles,
            "t2t_p999_ns": round(self.t2t_p999_ns, 3),
            "jitter_cycles": self.jitter_cycles,
            "val_net_pnl_ticks": round(self.val_net_pnl_ticks, 3),
            "val_sharpe": round(self.val_sharpe, 3),
            "val_max_dd": round(self.val_max_dd, 2),
            "cancel_win_rate": round(self.cancel_win_rate, 4),
            "heldout_net_pnl_ticks": (
                round(self.heldout_net_pnl_ticks, 3) if self.heldout_net_pnl_ticks is not None else None
            ),
            "heldout_sharpe": round(self.heldout_sharpe, 3) if self.heldout_sharpe is not None else None,
            "fpga_vs_cpu_pnl_adv": round(self.fpga_vs_cpu_pnl_adv, 3),
            "overfit_warning": self.overfit_warning,
            "gate_failures": list(self.gate_failures),
            "hypothesis": self.hypothesis,
            "rtl_lines_added": self.rtl_lines_added,
            "rtl_lines_removed": self.rtl_lines_removed,
            "rtl_diff_excerpt": self.rtl_diff_excerpt,
            "rolled_back": self.rolled_back,
        }


def hash_strategy_tree(strategy_dir: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(strategy_dir.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            h.update(p.relative_to(strategy_dir).as_posix().encode("utf-8"))
            h.update(p.read_bytes())
    return "sha256:" + h.hexdigest()[:16]


class ExperimentLedger:
    """Append-only JSONL ledger recording every strategy/RTL co-design evaluation."""

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = run_dir
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path = self.run_dir / "ledger.jsonl"
        self.summary_path = self.run_dir / "summary.json"
        self.trajectory_path = self.run_dir / "trajectory.json"

    def read_all(self) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        return [
            json.loads(line)
            for line in self.ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def append(self, entry: LedgerEntry) -> dict[str, Any]:
        rec = entry.to_dict()
        with self.ledger_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
        self._refresh_summary()
        return rec

    def _refresh_summary(self) -> None:
        entries = self.read_all()
        valid_entries = [e for e in entries if e.get("valid")]
        best = max(valid_entries, key=lambda e: float(e.get("composite_score", 0.0))) if valid_entries else None
        summary = {
            "updated_at": round(time.time(), 3),
            "total_iterations": len(entries),
            "valid_iterations": len(valid_entries),
            "best_entry": best,
        }
        self.summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def export_trajectory(self, *, campaign_meta: dict[str, Any]) -> dict[str, Any]:
        entries = self.read_all()
        valid_entries = [e for e in entries if e.get("valid")]
        best = max(valid_entries, key=lambda e: float(e.get("composite_score", 0.0))) if valid_entries else None
        traj = {
            "schema_version": 1,
            "campaign": campaign_meta,
            "total_iterations": len(entries),
            "valid_iterations": len(valid_entries),
            "best_entry": best,
            "iterations": entries,
        }
        self.trajectory_path.write_text(json.dumps(traj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return traj
