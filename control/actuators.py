#!/usr/bin/env python3
"""Low-latency Actuator Layer for 5G Slice Isolation.

Executes direct kernel controls:
  - cgroup v2: cpu.max (CPU quota), cpu.weight (shares), cpuset.cpus (UPF migration/split)
  - Linux tc: HFSC + FQ-CoDel shaping on sran-embb & veth-ran-ovs + ingress u32 policer
  - Open vSwitch: OpenFlow 1.3 flow priorities on s_ran
"""

from pathlib import Path
import subprocess
from typing import Dict, Optional


class SliceActuators:
    def __init__(
        self,
        cgroup_paths: Dict[str, str],
        ran_bridge: str = "s_ran",
        ran_uplink_if: str = "veth-ran-ovs",
        urllc_port: str = "sran-urllc",
        embb_port: str = "sran-embb",
        embb_n6_port: str = "sdn-embb",
        urllc_n3_ip: str = "192.168.50.21",
        embb_n3_ip: str = "192.168.50.22",
        dry_run: bool = False,
    ):
        self.cgroup_paths = {k: Path(v) for k, v in cgroup_paths.items() if v}
        self.ran_bridge = ran_bridge
        self.ran_uplink_if = ran_uplink_if
        self.urllc_port = urllc_port
        self.embb_port = embb_port
        self.embb_n6_port = embb_n6_port
        self.urllc_n3_ip = urllc_n3_ip
        self.embb_n3_ip = embb_n3_ip
        self.dry_run = dry_run

        self._tc_initialized = False
        self._last_embb_rate_mbps: Optional[float] = None
        self._last_cpu_quota: Dict[str, Optional[float]] = {}
        self._last_cpuset: Dict[str, Optional[str]] = {}
        self._last_ovs_prios: Optional[tuple] = None

    def _sh(self, cmd: str, check: bool = False) -> subprocess.CompletedProcess:
        if self.dry_run:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.run(cmd, shell=True, text=True, capture_output=True, check=check)

    def _write_cg(self, container: str, filename: str, value: str) -> bool:
        if self.dry_run:
            return True
        cg = self.cgroup_paths.get(container)
        if not cg:
            return False
        target = cg / filename
        if not target.exists():
            return False
        target.write_text(f"{value}\n")
        return True

    # ---- cgroup v2 CPU Controls (< 0.2 ms) ----

    def set_cpu_quota(self, container: str, quota_frac: float, period_us: int = 100000) -> bool:
        """Set cgroup v2 cpu.max as fraction of 1 core (e.g., 0.35 -> '35000 100000', >=1.0 -> 'max 100000')."""
        q_rounded = round(max(0.05, min(2.0, quota_frac)), 3)
        if self._last_cpu_quota.get(container) == q_rounded:
            return True
        if q_rounded >= 0.995:
            val = f"max {period_us}"
        else:
            quota_us = max(5000, int(round(q_rounded * period_us)))
            val = f"{quota_us} {period_us}"
        ok = self._write_cg(container, "cpu.max", val)
        if ok:
            self._last_cpu_quota[container] = q_rounded
        return ok

    def set_cpu_weight(self, container: str, weight: int) -> bool:
        """Set cgroup v2 cpu.weight (1..10000, default 100)."""
        w = max(1, min(10000, int(weight)))
        return self._write_cg(container, "cpu.weight", str(w))

    def set_cpuset(self, container: str, cpuset_str: str) -> bool:
        """Live migrate or co-locate a UPF container by updating cgroup v2 cpuset.cpus."""
        if self._last_cpuset.get(container) == cpuset_str:
            return True
        ok = self._write_cg(container, "cpuset.cpus", cpuset_str)
        if ok:
            self._last_cpuset[container] = cpuset_str
        return ok

    # ---- Linux tc Queue Disciplines (HFSC + FQ-CoDel + Ingress Policer) ----

    def init_tc_hfsc_fqcodel(self, embb_rate_mbps: float = 950.0, urllc_guarantee_mbps: float = 100.0) -> bool:
        """Initialize HFSC + FQ-CoDel trees on sran-embb (uplink to UPF) and veth-ran-ovs (downlink to VM)."""
        r_int = max(20, int(round(embb_rate_mbps)))
        u_int = max(20, int(round(urllc_guarantee_mbps)))

        # 1. Uplink egress on sran-embb (shapes eMBB traffic entering upf-embb)
        cmd_embb = (
            f"tc qdisc replace dev {self.embb_port} root handle 1: hfsc default 10 && "
            f"tc class replace dev {self.embb_port} parent 1: classid 1:1 hfsc sc rate 1000mbit ul rate 1000mbit && "
            f"tc class replace dev {self.embb_port} parent 1:1 classid 1:10 hfsc sc rate {r_int}mbit ul rate {r_int}mbit && "
            f"tc qdisc replace dev {self.embb_port} parent 1:10 handle 10: fq_codel target 2ms interval 20ms limit 256"
        )
        r1 = self._sh(cmd_embb)

        # 1b. Downlink N6 egress on sdn-embb (shapes eMBB traffic entering upf-embb from dn-embb)
        cmd_embb_n6 = (
            f"tc qdisc replace dev {self.embb_n6_port} root handle 1: hfsc default 10 && "
            f"tc class replace dev {self.embb_n6_port} parent 1: classid 1:1 hfsc sc rate 1000mbit ul rate 1000mbit && "
            f"tc class replace dev {self.embb_n6_port} parent 1:1 classid 1:10 hfsc sc rate {r_int}mbit ul rate {r_int}mbit && "
            f"tc qdisc replace dev {self.embb_n6_port} parent 1:10 handle 10: fq_codel target 2ms interval 20ms limit 256"
        )
        self._sh(cmd_embb_n6)

        # 2. Downlink egress on veth-ran-ovs (protects URLLC returning to VM virbr1)
        cmd_dl = (
            f"tc qdisc replace dev {self.ran_uplink_if} root handle 1: hfsc default 20 && "
            f"tc class replace dev {self.ran_uplink_if} parent 1: classid 1:1 hfsc sc rate 1000mbit ul rate 1000mbit && "
            f"tc class replace dev {self.ran_uplink_if} parent 1:1 classid 1:10 hfsc rt rate {u_int}mbit ls rate 200mbit && "
            f"tc class replace dev {self.ran_uplink_if} parent 1:1 classid 1:20 hfsc ls rate {r_int}mbit ul rate {r_int}mbit && "
            f"tc qdisc replace dev {self.ran_uplink_if} parent 1:10 handle 10: fq_codel target 1ms interval 10ms && "
            f"tc qdisc replace dev {self.ran_uplink_if} parent 1:20 handle 20: fq_codel target 5ms interval 50ms limit 512 && "
            f"tc filter replace dev {self.ran_uplink_if} protocol ip parent 1: prio 1 u32 match ip src {self.urllc_n3_ip}/32 flowid 1:10 && "
            f"tc filter replace dev {self.ran_uplink_if} protocol ip parent 1: prio 2 u32 match ip src {self.embb_n3_ip}/32 flowid 1:20"
        )
        r2 = self._sh(cmd_dl)

        # 3. Ingress qdisc on veth-ran-ovs for early eMBB flood policing before OVS
        self._sh(f"tc qdisc replace dev {self.ran_uplink_if} handle ffff: ingress")
        self._apply_ingress_policer(r_int)

        self._tc_initialized = (r1.returncode == 0 and r2.returncode == 0)
        if self._tc_initialized:
            self._last_embb_rate_mbps = float(r_int)
        return self._tc_initialized

    def _apply_ingress_policer(self, rate_mbps: int) -> None:
        self._sh(f"tc filter del dev {self.ran_uplink_if} parent ffff: prio 1 2>/dev/null || true")
        if rate_mbps < 940:
            burst_kb = max(128, min(512, rate_mbps))
            self._sh(
                f"tc filter add dev {self.ran_uplink_if} parent ffff: protocol ip prio 1 u32 "
                f"match ip dst {self.embb_n3_ip}/32 "
                f"police rate {rate_mbps}mbit burst {burst_kb}k drop flowid :1"
            )

    def set_embb_tc_rate(self, rate_mbps: float) -> bool:
        """Fast in-place HFSC class + ingress policer update for eMBB slice."""
        r_int = max(20, min(1000, int(round(rate_mbps))))
        if not self._tc_initialized:
            return self.init_tc_hfsc_fqcodel(embb_rate_mbps=r_int)
        if self._last_embb_rate_mbps is not None and abs(self._last_embb_rate_mbps - r_int) < 5:
            return True

        r1 = self._sh(
            f"tc class change dev {self.embb_port} parent 1:1 classid 1:10 "
            f"hfsc sc rate {r_int}mbit ul rate {r_int}mbit"
        )
        self._sh(
            f"tc class change dev {self.embb_n6_port} parent 1:1 classid 1:10 "
            f"hfsc sc rate {r_int}mbit ul rate {r_int}mbit"
        )
        r2 = self._sh(
            f"tc class change dev {self.ran_uplink_if} parent 1:1 classid 1:20 "
            f"hfsc ls rate {r_int}mbit ul rate {r_int}mbit"
        )
        self._apply_ingress_policer(r_int)
        if r1.returncode == 0 and r2.returncode == 0:
            self._last_embb_rate_mbps = float(r_int)
            return True
        return False

    def clear_tc(self) -> None:
        for dev in [self.embb_port, self.embb_n6_port, self.urllc_port, self.ran_uplink_if]:
            self._sh(f"tc qdisc del dev {dev} root 2>/dev/null || true")
            self._sh(f"tc qdisc del dev {dev} ingress 2>/dev/null || true")
        self._tc_initialized = False
        self._last_embb_rate_mbps = None

    # ---- OpenFlow 1.3 OVS Flow Priorities ----

    def apply_ovs_priorities(
        self, urllc_prio: int = 300, embb_prio: int = 100, mode: str = "priority"
    ) -> bool:
        key = (mode, urllc_prio, embb_prio)
        if self._last_ovs_prios == key:
            return True

        self._sh(f"ovs-ofctl -O OpenFlow13 del-flows {self.ran_bridge}")
        r0 = self._sh(f"ovs-ofctl -O OpenFlow13 add-flow {self.ran_bridge} 'priority=0,actions=normal'")
        if mode == "priority":
            self._sh(
                f"ovs-ofctl -O OpenFlow13 add-flow {self.ran_bridge} "
                f"'priority={urllc_prio},ip,nw_dst={self.urllc_n3_ip},actions=normal'"
            )
            self._sh(
                f"ovs-ofctl -O OpenFlow13 add-flow {self.ran_bridge} "
                f"'priority={urllc_prio},ip,nw_src={self.urllc_n3_ip},actions=normal'"
            )
            self._sh(
                f"ovs-ofctl -O OpenFlow13 add-flow {self.ran_bridge} "
                f"'priority={embb_prio},ip,nw_dst={self.embb_n3_ip},actions=normal'"
            )
            self._sh(
                f"ovs-ofctl -O OpenFlow13 add-flow {self.ran_bridge} "
                f"'priority={embb_prio},ip,nw_src={self.embb_n3_ip},actions=normal'"
            )
        self._last_ovs_prios = key
        return r0.returncode == 0

    def reset_all(self, shared_cpuset: str = "4") -> None:
        """Reset all actuators back to clean unthrottled best-effort baseline."""
        self.clear_tc()
        for cname in ["upf-urllc", "upf-embb"]:
            self.set_cpu_quota(cname, 1.0)
            self.set_cpu_weight(cname, 100)
            self.set_cpuset(cname, shared_cpuset)
        self.apply_ovs_priorities(mode="round_robin")
