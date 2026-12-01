#!/usr/bin/env python3
"""Unit tests for Slice Intent Engine, Online Convex Mitigator, and Rule-Based Mitigator."""

from pathlib import Path
import sys
import unittest

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from control.actuators import SliceActuators
from control.agent import OnlineConvexMitigator, RuleBasedMitigator
from control.intent_engine import SliceIntentEngine
from control.observer import ObservationSnapshot


def make_snap(
    t_s: float = 1.0,
    p99_ms: float = 1.5,
    drops: int = 0,
    embb_cpu: float = 10.0,
    ipc: float = 0.42,
    cmiss: float = 400.0,
) -> ObservationSnapshot:
    return ObservationSnapshot(
        t_s=t_s,
        urllc_p99_ms=p99_ms,
        urllc_avg_ms=min(p99_ms, 1.2),
        urllc_jitter_ms=0.3,
        urllc_drops=drops,
        urllc_latency_age_ms=50.0,
        urllc_cycles=1_000_000.0,
        urllc_instructions=420_000.0,
        urllc_ipc=ipc,
        urllc_cache_misses=cmiss,
        urllc_ctx_switches=35.0,
        urllc_cpu_pct=0.8,
        embb_cpu_pct=embb_cpu,
        embb_throttled_pct=0.0,
        urllc_cpu_psi_avg10=0.0,
        urllc_udp_socket_drops_delta=0,
        embb_udp_socket_drops_delta=0,
        sran_urllc_drops_delta=0,
        sran_embb_drops_delta=0,
        telemetry_cpu_overhead_pct=0.5,
    )


class TestControlPlane(unittest.TestCase):
    def setUp(self):
        self.engine = SliceIntentEngine(ROOT_DIR / "configs" / "intents.yaml")

    def test_intent_engine_compiles_and_verifies_smf(self):
        p = self.engine.profile
        self.assertEqual(p.urllc_dnn, "edge-urllc")
        self.assertEqual(p.embb_dnn, "internet")
        self.assertAlmostEqual(p.observation_interval_s, 0.2)
        ok, issues = self.engine.verify_smf_policy(ROOT_DIR / "configs" / "open5gs" / "smf.yaml")
        self.assertTrue(ok, f"SMF policy verification failed: {issues}")

    def test_intent_engine_applies_all_strategies_dry_run(self):
        act = SliceActuators(cgroup_paths={}, dry_run=True)
        for strat in ["best_effort", "static_reservation", "rule_based", "agentic"]:
            info = self.engine.apply_initial_strategy(act, strat)
            self.assertEqual(info["strategy"], strat)

    def test_convex_mitigator_throttles_migrates_and_recovers(self):
        mit = OnlineConvexMitigator(self.engine.profile)
        # 1. Zero-load keeps eMBB near max
        a0 = mit.step(make_snap(t_s=0.2, p99_ms=1.5, embb_cpu=0.0))
        self.assertGreaterEqual(a0.embb_tc_rate_mbps, 900.0)
        self.assertFalse(a0.migrated)
        self.assertLess(a0.solve_time_ms, 15.0)

        # 2. Sustained SLA violation triggers convex throttling + UPF migration after 3 windows
        for i in range(4):
            a_v = mit.step(make_snap(t_s=1.0 + i * 0.2, p99_ms=45.0, drops=2, embb_cpu=94.0, cmiss=3000.0))
        self.assertLess(a_v.embb_tc_rate_mbps, 700.0)
        self.assertLess(a_v.embb_cpu_quota, 0.85)
        self.assertTrue(a_v.migrated)
        self.assertEqual(a_v.urllc_cpuset, self.engine.profile.urllc_migration_cpuset)

        # 3. Clean recovery restores eMBB rate & consolidates UPF back to shared core
        for i in range(40):
            a_r = mit.step(make_snap(t_s=5.0 + i * 0.2, p99_ms=1.4, drops=0, embb_cpu=5.0))
        self.assertFalse(a_r.migrated)
        self.assertEqual(a_r.urllc_cpuset, self.engine.profile.shared_upf_cpuset)
        self.assertGreater(a_r.embb_tc_rate_mbps, 850.0)

    def test_rule_based_mitigator_trigger_and_recover(self):
        mit = RuleBasedMitigator(self.engine.profile)
        a_trig = mit.step(make_snap(p99_ms=20.0, drops=1, embb_cpu=90.0))
        self.assertAlmostEqual(a_trig.embb_tc_rate_mbps, 300.0)
        self.assertFalse(a_trig.migrated)
        for _ in range(12):
            a_rec = mit.step(make_snap(p99_ms=1.5, drops=0, embb_cpu=5.0))
        self.assertGreaterEqual(a_rec.embb_tc_rate_mbps, 900.0)


if __name__ == "__main__":
    unittest.main()
