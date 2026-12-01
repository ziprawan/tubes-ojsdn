#!/usr/bin/env python3
"""Slice Intent Engine for 5G Slice Isolation (Topic 06).

Translates declarative business intents (configs/intents.yaml) into:
  - cgroup v2 CPU quotas, weights, and cpuset placement
  - Linux tc HFSC / FQ-CoDel queue disciplines & ingress policing
  - OpenFlow 1.3 OVS flow priorities on s_ran
  - Open5GS SMF policy validation (DNN -> UPF mapping)
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Tuple
import yaml

from control.actuators import SliceActuators


@dataclass
class CompiledIntentProfile:
    observation_interval_s: float
    shared_upf_cpuset: str
    urllc_migration_cpuset: str
    embb_split_cpuset: str
    observer_cpuset: str
    ran_bridge: str
    ran_uplink_if: str
    prometheus_port: int
    latency_push_bind: str
    latency_push_port: int

    urllc_container: str
    urllc_n3_ip: str
    urllc_ovs_port: str
    urllc_target_p99_ms: float
    urllc_zero_load_ms: float
    urllc_guaranteed_mbps: float
    urllc_weight_high: int
    urllc_ovs_prio_normal: int
    urllc_ovs_prio_boosted: int
    urllc_dnn: str

    embb_container: str
    embb_n3_ip: str
    embb_ovs_port: str
    embb_min_mbps: float
    embb_max_mbps: float
    embb_min_cpu_quota: float
    embb_max_cpu_quota: float
    embb_weight_best_effort: int
    embb_ovs_prio_normal: int
    embb_ovs_prio_throttled: int
    embb_dnn: str

    mitigation_cfg: Dict[str, Any]


class SliceIntentEngine:
    def __init__(self, intent_path: Path):
        self.intent_path = Path(intent_path)
        self.raw: Dict[str, Any] = yaml.safe_load(self.intent_path.read_text())
        self.profile = self._compile(self.raw)

    def _compile(self, cfg: Dict[str, Any]) -> CompiledIntentProfile:
        sys_cfg = cfg["system"]
        u = cfg["slices"]["urllc"]
        e = cfg["slices"]["embb"]
        m = cfg["mitigation"]

        return CompiledIntentProfile(
            observation_interval_s=float(sys_cfg["observation_interval_ms"]) / 1000.0,
            shared_upf_cpuset=str(sys_cfg["shared_upf_cpuset"]),
            urllc_migration_cpuset=str(sys_cfg["urllc_migration_cpuset"]),
            embb_split_cpuset=str(sys_cfg["embb_split_cpuset"]),
            observer_cpuset=str(sys_cfg["observer_cpuset"]),
            ran_bridge=str(sys_cfg["ran_bridge"]),
            ran_uplink_if=str(sys_cfg["ran_uplink_if"]),
            prometheus_port=int(sys_cfg["prometheus_exporter_port"]),
            latency_push_bind=str(sys_cfg["latency_push_bind"]),
            latency_push_port=int(sys_cfg["latency_push_port"]),
            urllc_container=str(u["container"]),
            urllc_n3_ip=str(u["n3_ip"]),
            urllc_ovs_port=str(u["ovs_port"]),
            urllc_target_p99_ms=float(u["sla"]["target_p99_latency_ms"]),
            urllc_zero_load_ms=float(u["sla"]["zero_load_latency_ms"]),
            urllc_guaranteed_mbps=float(u["sla"]["guaranteed_bw_mbps"]),
            urllc_weight_high=int(u["resources"]["cpu_weight_high"]),
            urllc_ovs_prio_normal=int(u["network"]["ovs_priority_normal"]),
            urllc_ovs_prio_boosted=int(u["network"]["ovs_priority_boosted"]),
            urllc_dnn=str(u["dnn"]),
            embb_container=str(e["container"]),
            embb_n3_ip=str(e["n3_ip"]),
            embb_ovs_port=str(e["ovs_port"]),
            embb_min_mbps=float(e["sla"]["min_bw_mbps"]),
            embb_max_mbps=float(e["sla"]["max_bw_mbps"]),
            embb_min_cpu_quota=float(e["resources"]["min_cpu_quota"]),
            embb_max_cpu_quota=float(e["resources"]["max_cpu_quota"]),
            embb_weight_best_effort=int(e["resources"]["cpu_weight_best_effort"]),
            embb_ovs_prio_normal=int(e["network"]["ovs_priority_normal"]),
            embb_ovs_prio_throttled=int(e["network"]["ovs_priority_throttled"]),
            embb_dnn=str(e["dnn"]),
            mitigation_cfg=dict(m),
        )

    def verify_smf_policy(self, smf_yaml_path: Path) -> Tuple[bool, List[str]]:
        """Validate Open5GS smf.yaml DNN->UPF mapping against declared slice intents."""
        issues: List[str] = []
        if not smf_yaml_path.exists():
            return False, [f"SMF config missing: {smf_yaml_path}"]
        smf_cfg = yaml.safe_load(smf_yaml_path.read_text())
        upfs = smf_cfg.get("smf", {}).get("pfcp", {}).get("client", {}).get("upf", [])
        mapped_dnns = {entry.get("dnn"): entry.get("address") for entry in upfs}
        if self.profile.urllc_dnn not in mapped_dnns:
            issues.append(f"URLLC DNN '{self.profile.urllc_dnn}' not mapped in smf.yaml")
        if self.profile.embb_dnn not in mapped_dnns:
            issues.append(f"eMBB DNN '{self.profile.embb_dnn}' not mapped in smf.yaml")
        return (len(issues) == 0), issues

    def apply_initial_strategy(self, actuators: SliceActuators, strategy: str) -> Dict[str, Any]:
        """Translate intent + strategy into initial cgroup v2, tc, and OVS configuration."""
        p = self.profile
        actuators.reset_all(shared_cpuset=p.shared_upf_cpuset)

        if strategy == "best_effort":
            # Unthrottled cgroups, equal weight, flat OVS dispatch, no tc shaping
            actuators.set_cpu_weight(p.urllc_container, 100)
            actuators.set_cpu_weight(p.embb_container, 100)
            actuators.set_cpu_quota(p.urllc_container, 1.0)
            actuators.set_cpu_quota(p.embb_container, 1.0)
            actuators.apply_ovs_priorities(mode="round_robin")
            return {"strategy": strategy, "tc": "none", "ovs": "round_robin", "cpuset": p.shared_upf_cpuset}

        if strategy == "static_reservation":
            # Static slicing with unthrottled cgroups & high URLLC weight + static OVS priority
            actuators.set_cpu_weight(p.urllc_container, p.urllc_weight_high)
            actuators.set_cpu_weight(p.embb_container, p.embb_weight_best_effort)
            actuators.set_cpu_quota(p.urllc_container, 1.0)
            actuators.set_cpu_quota(p.embb_container, 1.0)
            actuators.apply_ovs_priorities(
                urllc_prio=p.urllc_ovs_prio_normal,
                embb_prio=p.embb_ovs_prio_normal,
                mode="priority",
            )
            return {
                "strategy": strategy,
                "tc": "none",
                "ovs": "static_priority",
                "weights": (p.urllc_weight_high, p.embb_weight_best_effort),
            }

        if strategy in ("rule_based", "agentic"):
            # Intent-driven HFSC + FQ-CoDel baseline + prioritized OVS + weighted cgroup v2
            actuators.set_cpu_weight(p.urllc_container, p.urllc_weight_high)
            actuators.set_cpu_weight(p.embb_container, p.embb_weight_best_effort)
            actuators.set_cpu_quota(p.urllc_container, 1.0)
            actuators.set_cpu_quota(p.embb_container, p.embb_max_cpu_quota)
            actuators.init_tc_hfsc_fqcodel(
                embb_rate_mbps=p.embb_max_mbps,
                urllc_guarantee_mbps=p.urllc_guaranteed_mbps,
            )
            actuators.apply_ovs_priorities(
                urllc_prio=p.urllc_ovs_prio_normal,
                embb_prio=p.embb_ovs_prio_normal,
                mode="priority",
            )
            return {
                "strategy": strategy,
                "tc": "hfsc+fq_codel",
                "embb_initial_mbps": p.embb_max_mbps,
                "ovs": "priority",
                "cpuset": p.shared_upf_cpuset,
            }

        raise ValueError(f"Unknown strategy: {strategy}")
