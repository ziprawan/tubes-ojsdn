#!/usr/bin/env python3
"""Unit tests for campaign statistical analysis and 5 report figure generation."""

import csv
import json
from pathlib import Path
import random
import sys
import tempfile
import unittest

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from analysis.analyze_campaign import analyze_campaign, mean_ci95


def make_synthetic_trial(strategy: str, vol_mbps: float, rep: int) -> dict:
    rng = random.Random(hash((strategy, vol_mbps, rep)) & 0xFFFFFFFF)
    if strategy in ("best_effort", "static_reservation"):
        viol = 9.0 + (vol_mbps - 500.0) / 100.0 + rng.uniform(-1.0, 1.5)
        p99 = 18.0 + (vol_mbps - 500.0) / 25.0 + rng.uniform(-2.0, 4.0)
        drops = int(20 + (vol_mbps - 500.0) / 15.0)
        e_loss = rng.uniform(0.0, 2.0)
        restore_s = 1.6 + rng.uniform(-0.2, 0.4)
        react = 0.0
        mig = 0
        rtts = [rng.uniform(0.9, 2.5) for _ in range(90)] + [rng.uniform(6.0, p99) for _ in range(10)]
    elif strategy == "rule_based":
        viol = 1.6 + rng.uniform(-0.3, 0.5)
        p99 = 4.2 + rng.uniform(-0.5, 0.6)
        drops = 3
        e_loss = 65.0 + rng.uniform(-5.0, 5.0)
        restore_s = 0.8 + rng.uniform(-0.1, 0.2)
        react = 35.0 + rng.uniform(-5.0, 5.0)
        mig = 0
        rtts = [rng.uniform(0.8, 2.0) for _ in range(98)] + [rng.uniform(4.0, 5.2) for _ in range(2)]
    else:
        viol = 1.2 + rng.uniform(-0.3, 0.4)
        p99 = 4.0 + rng.uniform(-0.4, 0.6)
        drops = 2
        e_loss = 45.0 + rng.uniform(-4.0, 4.0)
        restore_s = 0.6 + rng.uniform(-0.1, 0.15)
        react = 12.0 + rng.uniform(-2.0, 2.0)
        mig = 1
        rtts = [rng.uniform(0.8, 1.9) for _ in range(99)] + [4.8]

    win = [
        {"t_s": round(i * 0.2, 2), "p99_ms": 1.2 if i < 15 or i > 65 else p99, "avg_ms": 1.1, "drops": 0, "jitter_ms": 0.2, "sent": 20}
        for i in range(80)
    ]
    hist = []
    for i in range(80):
        t_s = round(i * 0.2, 2)
        is_mig = (strategy == "agentic" and i == 18)
        hist.append(
            {
                "step": i + 1,
                "obs": {"t_s": t_s, "urllc_ctx_switches": 38.0},
                "action": {
                    "embb_tc_rate_mbps": 950.0 if (i < 15 or i > 65) else (380.0 if strategy == "agentic" else 300.0),
                    "embb_cpu_quota": 1.0 if (i < 15 or i > 65) else 0.45,
                    "reason": "migrate_urllc_upf_and_throttle" if is_mig else "steady",
                },
            }
        )

    return {
        "tag": f"{strategy}_{int(vol_mbps)}M_r{rep:02d}",
        "strategy": strategy,
        "burst_volume_mbps": vol_mbps,
        "direction": "downlink",
        "sla_ms": 5.0,
        "prometheus_verified": True,
        "urllc_phases": {
            "pre_burst": {"drop_pct": 0.0},
            "burst": {
                "avg_ms": 1.1,
                "p95_ms": 2.5,
                "p99_ms": round(p99, 2),
                "max_ms": round(p99 + 2.0, 2),
                "jitter_ms": 0.3,
                "drops": drops,
                "sla_violation_rate_pct": round(viol, 2),
            },
            "post_burst": {"drop_pct": 0.0},
        },
        "burst_rtts_ms": [round(x, 3) for x in rtts],
        "urllc_windows_200ms": win,
        "embb_flood": {
            "target_mbps": vol_mbps,
            "dn_delivered_mbps": round(vol_mbps * (1.0 - e_loss / 100.0), 2),
            "throughput_loss_pct": round(e_loss, 2),
        },
        "agent_summary": {
            "reaction_time_ms_avg": round(react, 2),
            "time_to_restore_compliance_s": round(restore_s, 2),
            "migrations_triggered": mig,
            "telemetry_cpu_overhead_pct_avg": 1.8,
        },
        "agent_history": hist,
    }


class TestAnalysisPipeline(unittest.TestCase):
    def test_mean_ci95_basic(self):
        st = mean_ci95([10.0, 12.0, 14.0, 12.0])
        self.assertEqual(st["n"], 4)
        self.assertAlmostEqual(st["mean"], 12.0, places=3)
        self.assertGreater(st["ci95"], 0.0)

    def test_analyze_campaign_outputs_csv_json_and_5_figures(self):
        with tempfile.TemporaryDirectory() as tmp:
            in_dir = Path(tmp) / "campaign"
            fig_dir = Path(tmp) / "figures"
            in_dir.mkdir()

            for rep in range(1, 3):
                for vol in [500.0, 700.0, 900.0]:
                    for strat in ["best_effort", "static_reservation", "rule_based", "agentic"]:
                        d = make_synthetic_trial(strat, vol, rep)
                        (in_dir / f"{d['tag']}.json").write_text(json.dumps(d))

            rep = analyze_campaign(in_dir, fig_dir)
            self.assertEqual(rep["total_trials"], 24)
            self.assertTrue((in_dir / "summary_by_strategy.csv").exists())
            self.assertTrue((in_dir / "summary_by_volume.csv").exists())
            self.assertTrue((in_dir / "statistical_report.json").exists())

            with open(in_dir / "summary_by_strategy.csv") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 4)
            self.assertEqual(int(rows[0]["trials"]), 6)

            expected_figs = [
                "fig1_latency_cdf_burst.png",
                "fig2_restoration_ci.png",
                "fig3_tradeoff_urllc_vs_embb.png",
                "fig4_burst_timeline_case_study.png",
                "fig5_telemetry_overhead_and_drops.png",
            ]
            for fn in expected_figs:
                fp = fig_dir / fn
                self.assertTrue(fp.exists(), f"Missing figure {fn}")
                self.assertGreater(fp.stat().st_size, 10_000, f"Figure too small: {fn}")


if __name__ == "__main__":
    unittest.main()
