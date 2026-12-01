#!/usr/bin/env python3
"""Mitigation Agent with Online Convex Optimization and Comparison Baselines.

Supports 4 strategies matching Topic 06 (tubes.pdf):
  1. best_effort        : Unthrottled cgroups, round-robin OVS dispatch, no tc shaping
  2. static_reservation : Static CPU weights + static OVS priority, unthrottled cgroups
  3. rule_based         : Fixed-threshold step throttling on URLLC P99 > SLA
  4. agentic            : Online convex optimization (SLSQP) adjusting cgroup v2 CPU quota,
                          tc HFSC/FQ-CoDel + ingress policer, OVS flow priority, and
                          adaptive UPF core migration/split via cpuset.cpus.
"""

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy.optimize import minimize

from control.actuators import SliceActuators
from control.intent_engine import CompiledIntentProfile, SliceIntentEngine
from control.observer import InterferenceObserver, ObservationSnapshot


@dataclass
class ControlAction:
    embb_cpu_quota: float
    embb_tc_rate_mbps: float
    urllc_cpuset: str
    embb_cpuset: str
    urllc_ovs_prio: int
    embb_ovs_prio: int
    migrated: bool
    dual_lambda: float
    solve_time_ms: float
    reason: str


class OnlineConvexMitigator:
    """Primal-dual online convex optimizer for joint (CPU quota, tc rate) + UPF migration."""

    def __init__(self, profile: CompiledIntentProfile):
        self.p = profile
        m = profile.mitigation_cfg
        self.w_rate = float(m.get("w_rate_loss", 1.0))
        self.w_cpu = float(m.get("w_cpu_loss", 0.35))
        self.w_smooth = float(m.get("w_smoothness", 0.40))
        self.eta_up = float(m.get("dual_step_up", 3.5))
        self.eta_down = float(m.get("dual_step_down", 0.8))
        self.dual_max = float(m.get("dual_max", 45.0))
        self.mig_viol_streak = int(m.get("migration_violation_streak", 2))
        self.mig_lambda_trig = float(m.get("migration_lambda_trigger", 12.0))
        self.mig_rec_streak = int(m.get("migration_recovery_streak", 15))

        self.q_min = profile.embb_min_cpu_quota
        self.q_max = profile.embb_max_cpu_quota
        self.r_min = profile.embb_min_mbps
        self.r_max = profile.embb_max_mbps
        self.l_sla = profile.urllc_target_p99_ms

        # Online state
        self.q_prev = self.q_max
        self.r_prev = self.r_max
        self.dual_lambda = 0.0
        self.alpha_cpu = 6.0   # sensitivity of URLLC P99 (ms) to eMBB CPU fraction
        self.beta_rate = 12.0  # sensitivity of URLLC P99 (ms) to normalized eMBB rate
        self.l_base = 1.2
        self.violation_streak = 0
        self.recovery_streak = 0
        self.migrated = False
        self.residual_ema = 0.0

    def step(self, snap: ObservationSnapshot) -> ControlAction:
        t_solve_start = time.perf_counter()

        # Effective latency incorporates packet drops and kernel interference early-warning
        drop_penalty_ms = 5.0 * min(snap.urllc_drops, 6)
        kernel_interference_ms = 0.0
        if snap.embb_cpu_pct > 75.0:
            if snap.urllc_cache_misses > 1500:
                kernel_interference_ms += 2.0
            if 0.0 < snap.urllc_ipc < 0.36:
                kernel_interference_ms += 1.5
            if snap.urllc_cpu_psi_avg10 > 5.0:
                kernel_interference_ms += 2.0

        l_obs = snap.urllc_p99_ms + drop_penalty_ms + kernel_interference_ms
        embb_active = snap.embb_cpu_pct >= 5.0
        is_violating = embb_active and ((snap.urllc_p99_ms > self.l_sla) or (snap.urllc_drops > 0))

        # Update dual variable lambda (primal-dual ascent on SLA violation, decay on recovery)
        if is_violating or (embb_active and l_obs > self.l_sla):
            excess = max(0.5, l_obs - self.l_sla)
            self.dual_lambda = min(self.dual_max, self.dual_lambda + self.eta_up * min(excess, 15.0))
            self.violation_streak += 1
            self.recovery_streak = 0
        else:
            decay = self.eta_down * (3.0 if snap.embb_cpu_pct < 35.0 else 1.0)
            self.dual_lambda = max(0.0, self.dual_lambda - decay)
            self.violation_streak = 0
            if snap.urllc_p99_ms < 0.75 * self.l_sla and snap.urllc_drops == 0:
                self.recovery_streak += 1

        # Escalation check BEFORE convex solve so migrated state informs CPU sensitivity
        reason = "steady"
        just_migrated = False
        if not self.migrated and embb_active and (
            self.violation_streak >= self.mig_viol_streak
            or (self.dual_lambda >= self.mig_lambda_trig and snap.embb_cpu_pct >= 25.0)
        ):
            self.migrated = True
            just_migrated = True
            # Reset excessive CPU penalty once URLLC is isolated on dedicated core
            self.dual_lambda = min(self.dual_lambda, 10.0)
            reason = "migrate_urllc_upf_and_throttle"
        elif self.migrated and self.recovery_streak >= self.mig_rec_streak and snap.embb_cpu_pct < 30.0:
            self.migrated = False
            reason = "consolidate_upfs"

        # Online recursive update of linear latency sensitivity (bounded)
        # Once URLLC UPF is migrated off the shared core, CPU contention sensitivity drops sharply,
        # allowing higher eMBB CPU quota while tc HFSC/FQ-CoDel bounds network queue latency.
        eff_alpha = 1.0 if self.migrated else self.alpha_cpu
        eff_beta = (0.85 * self.beta_rate) if self.migrated else self.beta_rate
        pred_prev = self.l_base + eff_alpha * self.q_prev + eff_beta * (self.r_prev / self.r_max)
        raw_res = max(0.0, min(18.0, l_obs - pred_prev)) if embb_active else 0.0
        self.residual_ema = 0.45 * raw_res + 0.55 * self.residual_ema
        residual = self.residual_ema
        if is_violating and snap.embb_cpu_pct > 45.0:
            if not self.migrated:
                self.alpha_cpu = min(15.0, self.alpha_cpu + 0.15)
            self.beta_rate = min(22.0, self.beta_rate + 0.25)
        elif self.recovery_streak >= 4:
            self.alpha_cpu = max(4.0, self.alpha_cpu * 0.96)
            self.beta_rate = max(6.5, self.beta_rate * 0.96)

        # Solve strictly convex 2D optimization over x = [q, r_norm]
        r_min_n = self.r_min / self.r_max
        r_prev_n = self.r_prev / self.r_max
        lam = self.dual_lambda
        alpha = eff_alpha
        beta = eff_beta
        l_base = self.l_base
        l_sla = self.l_sla
        q_prev = self.q_prev
        w_r, w_q, w_s = self.w_rate, self.w_cpu, self.w_smooth

        def objective(x: np.ndarray) -> float:
            q, r_n = float(x[0]), float(x[1])
            l_hat = l_base + alpha * q + beta * r_n + residual
            sla_excess = max(0.0, l_hat - l_sla)
            cost_throughput = w_r * (1.0 - r_n) ** 2
            cost_cpu = w_q * (1.0 - q) ** 2
            cost_sla = lam * (sla_excess ** 2)
            cost_smooth = w_s * ((q - q_prev) ** 2 + (r_n - r_prev_n) ** 2)
            return cost_throughput + cost_cpu + cost_sla + cost_smooth

        res = minimize(
            objective,
            x0=np.array([q_prev, r_prev_n], dtype=float),
            method="L-BFGS-B",
            bounds=[(self.q_min, self.q_max), (r_min_n, 1.0)],
            options={"maxiter": 30, "ftol": 1e-6},
        )
        q_opt = float(np.clip(res.x[0], self.q_min, self.q_max))
        r_opt = float(np.clip(res.x[1] * self.r_max, self.r_min, self.r_max))

        if not just_migrated and reason == "steady":
            if is_violating or lam > 1.0:
                reason = "convex_throttle"
            elif lam == 0.0 and (q_opt > self.q_prev + 0.01 or r_opt > self.r_prev + 5.0):
                reason = "recover_embb"

        self.q_prev = q_opt
        self.r_prev = r_opt

        urllc_cpuset = self.p.urllc_migration_cpuset if self.migrated else self.p.shared_upf_cpuset
        embb_cpuset = self.p.shared_upf_cpuset
        urllc_prio = self.p.urllc_ovs_prio_boosted if (lam > 1.0 or self.migrated) else self.p.urllc_ovs_prio_normal
        embb_prio = self.p.embb_ovs_prio_throttled if lam > 1.0 else self.p.embb_ovs_prio_normal

        solve_ms = round((time.perf_counter() - t_solve_start) * 1000.0, 3)
        return ControlAction(
            embb_cpu_quota=round(q_opt, 3),
            embb_tc_rate_mbps=round(r_opt, 1),
            urllc_cpuset=urllc_cpuset,
            embb_cpuset=embb_cpuset,
            urllc_ovs_prio=urllc_prio,
            embb_ovs_prio=embb_prio,
            migrated=self.migrated,
            dual_lambda=round(self.dual_lambda, 3),
            solve_time_ms=solve_ms,
            reason=reason,
        )


class RuleBasedMitigator:
    """Fixed-threshold comparison baseline (rule-based throttling, no convex opt or migration)."""

    def __init__(self, profile: CompiledIntentProfile):
        self.p = profile
        m = profile.mitigation_cfg
        self.p99_trig = float(m.get("rule_based_p99_trigger_ms", 5.0))
        self.p99_rec = float(m.get("rule_based_p99_recover_ms", 2.8))
        self.rec_streak_target = int(m.get("rule_based_recover_streak", 10))
        self.thr_mbps = float(m.get("rule_based_throttle_mbps", 300.0))
        self.thr_cpu = float(m.get("rule_based_throttle_cpu", 0.35))

        self.throttled = False
        self.clean_streak = 0

    def step(self, snap: ObservationSnapshot) -> ControlAction:
        t0 = time.perf_counter()
        reason = "steady"
        if snap.urllc_p99_ms > self.p99_trig or snap.urllc_drops > 0:
            self.throttled = True
            self.clean_streak = 0
            reason = "rule_trigger_throttle"
        elif self.throttled:
            if snap.urllc_p99_ms < self.p99_rec and snap.urllc_drops == 0:
                self.clean_streak += 1
                if self.clean_streak >= self.rec_streak_target:
                    self.throttled = False
                    self.clean_streak = 0
                    reason = "rule_recover"
            else:
                self.clean_streak = 0

        q = self.thr_cpu if self.throttled else self.p.embb_max_cpu_quota
        r = self.thr_mbps if self.throttled else self.p.embb_max_mbps
        u_prio = self.p.urllc_ovs_prio_boosted if self.throttled else self.p.urllc_ovs_prio_normal
        e_prio = self.p.embb_ovs_prio_throttled if self.throttled else self.p.embb_ovs_prio_normal

        return ControlAction(
            embb_cpu_quota=q,
            embb_tc_rate_mbps=r,
            urllc_cpuset=self.p.shared_upf_cpuset,
            embb_cpuset=self.p.shared_upf_cpuset,
            urllc_ovs_prio=u_prio,
            embb_ovs_prio=e_prio,
            migrated=False,
            dual_lambda=1.0 if self.throttled else 0.0,
            solve_time_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            reason=reason,
        )


def pin_process_to_cpuset(cpuset_str: str) -> None:
    try:
        cpus = set()
        for part in cpuset_str.split(","):
            if "-" in part:
                a, b = part.split("-", 1)
                cpus.update(range(int(a), int(b) + 1))
            else:
                cpus.add(int(part))
        os.sched_setaffinity(0, cpus)
    except Exception:
        pass


class MitigationAgentRunner:
    def __init__(
        self,
        intent_path: Path,
        state_path: Path,
        strategy: str = "agentic",
        enable_prometheus: bool = True,
    ):
        self.strategy = strategy
        self.engine = SliceIntentEngine(intent_path)
        self.profile = self.engine.profile
        self.state = json.loads(state_path.read_text())

        cgroup_paths = {
            cname: info.get("cgroup_v2_path", "")
            for cname, info in self.state["containers"].items()
        }
        self.actuators = SliceActuators(
            cgroup_paths=cgroup_paths,
            ran_bridge=self.profile.ran_bridge,
            ran_uplink_if=self.profile.ran_uplink_if,
            urllc_port=self.profile.urllc_ovs_port,
            embb_port=self.profile.embb_ovs_port,
            urllc_n3_ip=self.profile.urllc_n3_ip,
            embb_n3_ip=self.profile.embb_n3_ip,
        )
        self.observer = InterferenceObserver(
            state=self.state,
            interval_ms=int(round(self.profile.observation_interval_s * 1000)),
            latency_bind=self.profile.latency_push_bind,
            latency_port=self.profile.latency_push_port,
            prometheus_port=self.profile.prometheus_port,
            enable_prometheus=enable_prometheus,
            urllc_port_if=self.profile.urllc_ovs_port,
            embb_port_if=self.profile.embb_ovs_port,
        )

        self.mitigator = None
        if strategy == "agentic":
            self.mitigator = OnlineConvexMitigator(self.profile)
        elif strategy == "rule_based":
            self.mitigator = RuleBasedMitigator(self.profile)

        self._stop_flag = False
        self.history: List[Dict[str, Any]] = []

    def stop(self) -> None:
        self._stop_flag = True

    def run(self, duration_s: float = 26.0) -> Dict[str, Any]:
        pin_process_to_cpuset(self.profile.observer_cpuset)
        init_info = self.engine.apply_initial_strategy(self.actuators, self.strategy)
        self.observer.start()

        interval = self.profile.observation_interval_s
        t_start = time.perf_counter()
        step_idx = 0

        first_violation_t: Optional[float] = None
        restored_t: Optional[float] = None
        clean_after_viol = 0
        reaction_times_ms: List[float] = []

        try:
            while not self._stop_flag:
                elapsed = time.perf_counter() - t_start
                if duration_s > 0 and elapsed >= duration_s:
                    break

                next_tick = t_start + (step_idx + 1) * interval
                now = time.perf_counter()
                if next_tick > now:
                    time.sleep(next_tick - now)

                t_loop_start = time.perf_counter()
                snap = self.observer.sample()
                step_idx += 1

                action_dict: Optional[Dict[str, Any]] = None
                reaction_ms = 0.0

                is_viol = (snap.urllc_p99_ms > self.profile.urllc_target_p99_ms) or (snap.urllc_drops > 0)
                if is_viol and first_violation_t is None:
                    first_violation_t = snap.t_s
                    clean_after_viol = 0
                elif first_violation_t is not None and restored_t is None:
                    if not is_viol and snap.urllc_p99_ms > 0.0:
                        clean_after_viol += 1
                        if clean_after_viol >= 2:
                            restored_t = snap.t_s
                    else:
                        clean_after_viol = 0

                if self.mitigator is not None:
                    act = self.mitigator.step(snap)
                    self.actuators.set_cpu_quota(self.profile.embb_container, act.embb_cpu_quota)
                    self.actuators.set_embb_tc_rate(act.embb_tc_rate_mbps)
                    self.actuators.set_cpuset(self.profile.urllc_container, act.urllc_cpuset)
                    self.actuators.set_cpuset(self.profile.embb_container, act.embb_cpuset)
                    self.actuators.apply_ovs_priorities(
                        urllc_prio=act.urllc_ovs_prio,
                        embb_prio=act.embb_ovs_prio,
                        mode="priority",
                    )
                    reaction_ms = round((time.perf_counter() - t_loop_start) * 1000.0, 2)
                    if act.reason not in ("steady",):
                        reaction_times_ms.append(reaction_ms)
                    self.observer.update_agent_metrics(
                        embb_tc_rate_mbps=act.embb_tc_rate_mbps,
                        embb_cpu_quota=act.embb_cpu_quota,
                        urllc_migrated=act.migrated,
                        dual_lambda=act.dual_lambda,
                        reaction_time_ms=reaction_ms,
                    )
                    action_dict = asdict(act)

                self.history.append(
                    {
                        "step": step_idx,
                        "obs": self.observer.snapshot_dict(snap),
                        "action": action_dict,
                        "reaction_ms": reaction_ms,
                    }
                )
        finally:
            self.observer.stop()
            self.actuators.reset_all(shared_cpuset=self.profile.shared_upf_cpuset)

        overheads = [h["obs"]["telemetry_cpu_overhead_pct"] for h in self.history if h["step"] > 1]
        t_restore_s = (
            round(restored_t - first_violation_t, 3)
            if (first_violation_t is not None and restored_t is not None)
            else None
        )
        return {
            "strategy": self.strategy,
            "initial_config": init_info,
            "steps": len(self.history),
            "first_violation_t_s": first_violation_t,
            "restored_t_s": restored_t,
            "time_to_restore_compliance_s": t_restore_s,
            "reaction_time_ms_avg": round(sum(reaction_times_ms) / len(reaction_times_ms), 2)
            if reaction_times_ms
            else 0.0,
            "reaction_time_ms_max": round(max(reaction_times_ms), 2) if reaction_times_ms else 0.0,
            "telemetry_cpu_overhead_pct_avg": round(sum(overheads) / len(overheads), 2)
            if overheads
            else 0.0,
            "migrations_triggered": sum(
                1
                for h in self.history
                if h["action"] and h["action"]["reason"] == "migrate_urllc_upf_and_throttle"
            ),
            "history": self.history,
        }


def main() -> int:
    import argparse

    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="5G Slice Isolation Mitigation Agent")
    parser.add_argument(
        "--strategy",
        choices=["best_effort", "static_reservation", "rule_based", "agentic"],
        default="agentic",
    )
    parser.add_argument("--intents", default=str(root / "configs" / "intents.yaml"))
    parser.add_argument("--state", default=str(root / "logs" / "testbed_state.json"))
    parser.add_argument("--duration", type=float, default=26.0)
    parser.add_argument("--out", default="")
    parser.add_argument("--no-prometheus", action="store_true")
    args = parser.parse_args()

    runner = MitigationAgentRunner(
        intent_path=Path(args.intents),
        state_path=Path(args.state),
        strategy=args.strategy,
        enable_prometheus=not args.no_prometheus,
    )

    def _sig(signum, frame):
        runner.stop()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    res = runner.run(duration_s=args.duration)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(res, indent=2))
    print(
        json.dumps(
            {k: v for k, v in res.items() if k != "history"},
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
