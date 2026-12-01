#!/usr/bin/env python3
"""Integrated 1-trial Strategy Runner (best_effort, static_reservation, rule_based, agentic).

Coordinates:
  - Host 1: InterferenceObserver + MitigationAgentRunner (200 ms loop + Prometheus :9100)
  - Host 2 (VM): URLLC 100 pkt/s probe (UE1 -> out-of-band push to 192.168.122.1:9105)
                 + eMBB UDP flood (UE2 -> dn-embb 10.60.2.10:5201)
"""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from control.agent import MitigationAgentRunner

STATE_FILE = ROOT_DIR / "logs" / "testbed_state.json"
INTENT_FILE = ROOT_DIR / "configs" / "intents.yaml"
OUT_DIR = ROOT_DIR / "results" / "trials"


def run(cmd: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, text=True, capture_output=True, check=check)


def read_net_bytes(ifname: str) -> tuple:
    base = Path(f"/sys/class/net/{ifname}/statistics")
    if not base.exists():
        return 0, 0
    return int((base / "rx_bytes").read_text().strip()), int((base / "tx_bytes").read_text().strip())


def detect_separated_ue_ips(base_ssh: str) -> tuple:
    """Select URLLC IP from the FIRST UE and eMBB IP from the LAST UE (separated processes)."""
    res = run(f'{base_ssh} "ip -4 -br addr show | grep uesimtun"')
    urllc_ips, embb_ips = [], []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            ip = parts[2].split("/")[0]
            if ip.startswith("10.45."):
                urllc_ips.append(ip)
            elif ip.startswith("10.46."):
                embb_ips.append(ip)
    if not urllc_ips or not embb_ips:
        raise RuntimeError(f"Missing uesimtun tunnels on VM:\n{res.stdout}")
    return urllc_ips[0], embb_ips[-1]


def main() -> int:
    parser = argparse.ArgumentParser(description="Run single strategy trial with live Observer + Agent")
    parser.add_argument(
        "--strategy",
        choices=["best_effort", "static_reservation", "rule_based", "agentic"],
        required=True,
    )
    parser.add_argument("--tag", default="")
    parser.add_argument("--embb-rate", default="900M")
    parser.add_argument("--embb-parallel", type=int, default=4)
    parser.add_argument("--direction", choices=["downlink", "uplink"], default="downlink")
    parser.add_argument("--duration", type=float, default=25.0)
    parser.add_argument("--burst-start", type=float, default=5.0)
    parser.add_argument("--burst-end", type=float, default=20.0)
    parser.add_argument("--sla-ms", type=float, default=5.0)
    parser.add_argument("--vm-ssh", default="telmat@192.168.122.209")
    parser.add_argument("--ssh-key", default="/home/telmat/.ssh/id_ed25519")
    parser.add_argument("--telemetry-host", default="192.168.122.1")
    parser.add_argument("--urllc-ip", default="", help="Pin explicit URLLC UE IP")
    parser.add_argument("--embb-ip", default="", help="Pin explicit eMBB UE IP")
    parser.add_argument("--skip-deploy", action="store_true", help="Skip copying urllc_probe.py and restarting servers")
    parser.add_argument("--out-dir", default=str(OUT_DIR))
    args = parser.parse_args()

    tag = args.tag or f"trial_{args.strategy}"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base_ssh = f"ssh -i {args.ssh_key} -o StrictHostKeyChecking=no {args.vm_ssh}"
    base_scp = f"scp -i {args.ssh_key} -o StrictHostKeyChecking=no"

    # Pre-flight checks
    if run("ovs-vsctl br-exists s_ran").returncode != 0:
        print("[DISRUPTED] OVS bridge s_ran missing. Needs testbed recovery.", file=sys.stderr)
        return 42

    if not args.skip_deploy:
        probe_local = ROOT_DIR / "experiments" / "urllc_probe.py"
        run(f"docker cp {probe_local} dn-urllc:/tmp/urllc_probe.py", check=True)
        run("docker exec dn-urllc pkill -f urllc_probe.py", check=False)
        run("docker exec -d dn-urllc python3 /tmp/urllc_probe.py --mode server --bind 10.60.1.10 --port 9000", check=True)
        run(f"{base_scp} {probe_local} {args.vm_ssh}:~/5g-slice-isolation/urllc_probe.py", check=True)
        run("docker exec dn-embb pkill -9 -x iperf3", check=False)
        run(f'{base_ssh} "pkill -9 -x iperf3 2>/dev/null || true"', check=False)
        run("docker exec -d dn-embb iperf3 -s -p 5201", check=True)
        time.sleep(0.4)
    else:
        # Ensure probe server alive; always refresh iperf3 -s to avoid "server busy" between rapid trials
        if run("docker exec dn-urllc pgrep -f urllc_probe.py").returncode != 0:
            run("docker exec -d dn-urllc python3 /tmp/urllc_probe.py --mode server --bind 10.60.1.10 --port 9000", check=True)
        run("docker exec dn-embb pkill -9 -x iperf3", check=False)
        run(f'{base_ssh} "pkill -9 -x iperf3 2>/dev/null || true"', check=False)
        run("docker exec -d dn-embb iperf3 -s -p 5201", check=True)
        time.sleep(0.3)

    if args.urllc_ip and args.embb_ip:
        urllc_ip, embb_ip = args.urllc_ip, args.embb_ip
    else:
        auto_u, auto_e = detect_separated_ue_ips(base_ssh)
        urllc_ip = args.urllc_ip or auto_u
        embb_ip = args.embb_ip or auto_e
    print(f"[*] Strategy={args.strategy} | Tag={tag} | URLLC={urllc_ip} | eMBB={embb_ip}")

    pf = run(f'{base_ssh} "ping -I {urllc_ip} -c 2 -W 1 10.60.1.10"')
    if pf.returncode != 0:
        print(f"[DISRUPTED] Pre-flight ping failed:\n{pf.stdout}\n{pf.stderr}", file=sys.stderr)
        return 42

    # Start Observer + Agent in background thread on Host 1
    agent_runner = MitigationAgentRunner(
        intent_path=INTENT_FILE,
        state_path=STATE_FILE,
        strategy=args.strategy,
        enable_prometheus=True,
    )
    agent_result = {}

    def run_agent():
        agent_result.update(agent_runner.run(duration_s=args.duration + 1.5))

    t_agent = threading.Thread(target=run_agent, daemon=True)
    t_agent.start()
    time.sleep(0.6)  # Allow Observer UDP listener & Prometheus exporter to bind

    # Quick Prometheus check
    prom_ok = run("curl -sf http://127.0.0.1:9100/metrics | grep -q slice_urllc_latency_p99_ms").returncode == 0

    # Launch URLLC 100 pkt/s probe on VM with live 200 ms telemetry push
    vm_probe_json = f"/tmp/urllc_{tag}.json"
    probe_proc = subprocess.Popen(
        f'{base_ssh} "python3 ~/5g-slice-isolation/urllc_probe.py --mode client '
        f'--server 10.60.1.10 --port 9000 --bind {urllc_ip} --rate 100 '
        f'--duration {args.duration} --sla-ms {args.sla_ms} '
        f'--burst-start {args.burst_start} --burst-end {args.burst_end} '
        f'--telemetry-host {args.telemetry_host} --telemetry-port 9105 --out {vm_probe_json}"',
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    time.sleep(args.burst_start)
    burst_dur = int(args.burst_end - args.burst_start)
    total_mbps = float(args.embb_rate.rstrip("Mm"))
    per_stream = total_mbps / args.embb_parallel
    rev_flag = "-R" if args.direction == "downlink" else ""
    # For downlink, measure GTP-U bytes exiting upf-embb into s_ran (sran-embb rx_bytes);
    # for uplink, measure bytes entering dn-embb (sdn-dnem tx_bytes).
    sran_e_rx0, _ = read_net_bytes("sran-embb")
    _, sdn_tx0 = read_net_bytes("sdn-dnem")
    print(
        f"[*] Firing eMBB {args.direction.upper()} UDP flood: "
        f"{total_mbps:.0f}M ({args.embb_parallel}x{per_stream:.1f}M) for {burst_dur}s..."
    )
    iperf_res = run(
        f'{base_ssh} "timeout {burst_dur + 6} iperf3 -B {embb_ip} -c 10.60.2.10 -u {rev_flag} '
        f'-P {args.embb_parallel} -b {per_stream:.1f}M -l 1200 -t {burst_dur} --connect-timeout 3000 -J"'
    )
    sran_e_rx1, _ = read_net_bytes("sran-embb")
    _, sdn_tx1 = read_net_bytes("sdn-dnem")
    if args.direction == "downlink":
        dn_delivered_mbps = round(((sran_e_rx1 - sran_e_rx0) * 8.0) / (burst_dur * 1e6), 2)
    else:
        dn_delivered_mbps = round(((sdn_tx1 - sdn_tx0) * 8.0) / (burst_dur * 1e6), 2)

    _, probe_err = probe_proc.communicate(timeout=args.duration + 15)
    t_agent.join(timeout=10.0)

    if probe_proc.returncode != 0:
        print(f"[ERROR] URLLC probe failed:\n{probe_err}", file=sys.stderr)
        return 1

    local_probe = Path(f"/tmp/urllc_{tag}.json")
    run(f"{base_scp} {args.vm_ssh}:{vm_probe_json} {local_probe}", check=True)
    probe_data = json.loads(local_probe.read_text())
    local_probe.unlink(missing_ok=True)
    run(f'{base_ssh} "rm -f {vm_probe_json}"', check=False)

    # Post-trial integrity validation (detect external OVS wipe or iperf3 server failure)
    s_ran_ok = run("ovs-vsctl br-exists s_ran").returncode == 0
    post_drop = probe_data["phases"]["post_burst"]["drop_pct"]
    pre_drop = probe_data["phases"]["pre_burst"]["drop_pct"]
    if (not s_ran_ok) or post_drop >= 80.0 or pre_drop >= 80.0:
        print(
            f"[DISRUPTED] External disruption detected (s_ran={s_ran_ok}, pre_drop={pre_drop}%, post_drop={post_drop}%)",
            file=sys.stderr,
        )
        return 42
    if iperf_res.returncode != 0 or dn_delivered_mbps < 5.0:
        print(
            f"[DISRUPTED] iperf3 failed (rc={iperf_res.returncode}, delivered={dn_delivered_mbps} Mbps): {iperf_res.stderr.strip()}",
            file=sys.stderr,
        )
        return 42

    embb_summary = {
        "target_mbps": total_mbps,
        "dn_delivered_mbps": dn_delivered_mbps,
        "throughput_loss_pct": round(max(0.0, (total_mbps - dn_delivered_mbps) / total_mbps * 100.0), 2),
        "iperf_rc": iperf_res.returncode,
    }
    if iperf_res.returncode == 0 and iperf_res.stdout.strip():
        try:
            s = json.loads(iperf_res.stdout)["end"]["sum"]
            embb_summary["iperf_sent_mbps"] = round(s["bits_per_second"] / 1e6, 2)
            embb_summary["lost_percent"] = round(s.get("lost_percent", 0.0), 3)
        except Exception:
            pass

    combined = {
        "tag": tag,
        "strategy": args.strategy,
        "burst_volume_mbps": total_mbps,
        "direction": args.direction,
        "sla_ms": args.sla_ms,
        "prometheus_verified": prom_ok,
        "urllc_phases": probe_data["phases"],
        "urllc_overall": probe_data["overall"],
        "burst_rtts_ms": probe_data.get("burst_rtts_ms", []),
        "urllc_windows_200ms": probe_data["windows_200ms"],
        "embb_flood": embb_summary,
        "agent_summary": {k: v for k, v in agent_result.items() if k != "history"},
        "agent_history": agent_result.get("history", []),
    }
    out_path = out_dir / f"{tag}.json"
    out_path.write_text(json.dumps(combined, indent=2))

    b = probe_data["phases"]["burst"]
    ag = combined["agent_summary"]
    print(
        f"==> [{args.strategy:18s}] BURST URLLC: avg={b['avg_ms']:5.2f}ms p99={b['p99_ms']:6.2f}ms "
        f"drops={b['drops']:3d} viol(>{args.sla_ms}ms)={b['sla_violation_rate_pct']:5.1f}% | "
        f"eMBB={dn_delivered_mbps:6.1f}Mbps (loss={embb_summary['throughput_loss_pct']:4.1f}%) | "
        f"react={ag.get('reaction_time_ms_avg',0):4.1f}ms restore={ag.get('time_to_restore_compliance_s')}s "
        f"mig={ag.get('migrations_triggered',0)} tel_cpu={ag.get('telemetry_cpu_overhead_pct_avg',0):4.2f}% "
        f"prom={'OK' if prom_ok else 'FAIL'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
