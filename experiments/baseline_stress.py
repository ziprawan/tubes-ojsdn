#!/usr/bin/env python3
"""Baseline Best-Effort Cross-Slice Stress Test Runner.

Timeline (default 25 s):
  0-5 s   : Pre-burst (100 pkt/s URLLC only)
  5-20 s  : Burst (100 pkt/s URLLC + 900 Mbps UDP flood on eMBB)
  20-25 s : Post-burst recovery (100 pkt/s URLLC only)

Collects simultaneous 200 ms telemetry from Host 1 (cgroup v2 + perf stat + interface drops).
"""

import argparse
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT_DIR / "logs" / "testbed_state.json"
OUT_DIR = ROOT_DIR / "results" / "baseline"


def run(cmd: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, text=True, capture_output=True, check=check)


def read_cgroup_cpu_stat(cg_path: Path) -> dict:
    out = {}
    p = cg_path / "cpu.stat"
    if p.exists():
        for line in p.read_text().splitlines():
            parts = line.split()
            if len(parts) == 2:
                out[parts[0]] = int(parts[1])
    return out


def read_net_drops(ifname: str) -> dict:
    base = Path(f"/sys/class/net/{ifname}/statistics")
    if not base.exists():
        return {
            "rx_dropped": 0,
            "tx_dropped": 0,
            "rx_packets": 0,
            "tx_packets": 0,
            "rx_bytes": 0,
            "tx_bytes": 0,
        }
    return {
        "rx_dropped": int((base / "rx_dropped").read_text().strip()),
        "tx_dropped": int((base / "tx_dropped").read_text().strip()),
        "rx_packets": int((base / "rx_packets").read_text().strip()),
        "tx_packets": int((base / "tx_packets").read_text().strip()),
        "rx_bytes": int((base / "rx_bytes").read_text().strip()),
        "tx_bytes": int((base / "tx_bytes").read_text().strip()),
    }


def parse_perf_csv(stderr: str) -> dict:
    metrics = {}
    for line in stderr.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 3:
            val_str, _, event = parts[0], parts[1], parts[2]
            try:
                metrics[event] = float(val_str)
            except ValueError:
                pass
    cycles = metrics.get("cycles", 0.0)
    insns = metrics.get("instructions", 0.0)
    metrics["ipc"] = round(insns / cycles, 4) if cycles > 0 else 0.0
    return metrics


def telemetry_collector(state: dict, duration_s: float, samples: list) -> None:
    """Sample cgroup v2, perf stat, and interface drop counters every 200 ms."""
    u_info = state["containers"]["upf-urllc"]
    e_info = state["containers"]["upf-embb"]
    u_cg = Path(u_info["cgroup_v2_path"])
    e_cg = Path(e_info["cgroup_v2_path"])
    u_pid = u_info["upfd_host_pid"]
    e_pid = e_info["upfd_host_pid"]

    prev_u_cg = read_cgroup_cpu_stat(u_cg)
    prev_e_cg = read_cgroup_cpu_stat(e_cg)
    prev_u_net = read_net_drops("sran-urllc")
    prev_e_net = read_net_drops("sran-embb")

    t0 = time.perf_counter()
    while True:
        elapsed = time.perf_counter() - t0
        if elapsed >= duration_s:
            break
        # Run perf stat for 200 ms on upf-urllc (fast, low overhead)
        p_u = run(
            f"perf stat -x, -p {u_pid} -e cycles,instructions,cache-misses,context-switches -- sleep 0.2"
        )
        t_now = round(time.perf_counter() - t0, 2)
        cur_u_cg = read_cgroup_cpu_stat(u_cg)
        cur_e_cg = read_cgroup_cpu_stat(e_cg)
        cur_u_net = read_net_drops("sran-urllc")
        cur_e_net = read_net_drops("sran-embb")

        du_us = cur_u_cg.get("usage_usec", 0) - prev_u_cg.get("usage_usec", 0)
        de_us = cur_e_cg.get("usage_usec", 0) - prev_e_cg.get("usage_usec", 0)

        samples.append(
            {
                "t_s": t_now,
                "upf_urllc_cpu_pct": round(du_us / 2000.0, 2),  # % of 1 core over 200ms
                "upf_embb_cpu_pct": round(de_us / 2000.0, 2),
                "upf_urllc_perf": parse_perf_csv(p_u.stderr),
                "sran_urllc_drops_delta": (cur_u_net["rx_dropped"] - prev_u_net["rx_dropped"])
                + (cur_u_net["tx_dropped"] - prev_u_net["tx_dropped"]),
                "sran_embb_drops_delta": (cur_e_net["rx_dropped"] - prev_e_net["rx_dropped"])
                + (cur_e_net["tx_dropped"] - prev_e_net["tx_dropped"]),
            }
        )
        prev_u_cg, prev_e_cg = cur_u_cg, cur_e_cg
        prev_u_net, prev_e_net = cur_u_net, cur_e_net


def get_vm_tunnel_ips(base_ssh: str) -> tuple:
    res = run(f'{base_ssh} "ip -4 -br addr show | grep uesimtun"')
    urllc_ip, embb_ip = None, None
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            ip = parts[2].split("/")[0]
            if ip.startswith("10.45."):
                urllc_ip = ip
            elif ip.startswith("10.46."):
                embb_ip = ip
    if not urllc_ip or not embb_ip:
        raise RuntimeError(f"Could not detect both URLLC and eMBB tunnel IPs:\n{res.stdout}")
    return urllc_ip, embb_ip


def set_upf_cpuset(cpuset: str, urllc_shares: int, embb_shares: int) -> None:
    run(f"docker update --cpuset-cpus={cpuset} --cpu-shares={urllc_shares} upf-urllc", check=True)
    run(f"docker update --cpuset-cpus={cpuset} --cpu-shares={embb_shares} upf-embb", check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run baseline best-effort stress test")
    parser.add_argument("--tag", default="best-effort")
    parser.add_argument("--upf-cpuset", default="", help="Optional runtime docker update cpuset (e.g. '4' or '4-5')")
    parser.add_argument("--urllc-shares", type=int, default=1024, help="CPU shares for upf-urllc (1024=equal best-effort)")
    parser.add_argument("--embb-shares", type=int, default=1024, help="CPU shares for upf-embb (1024=equal best-effort)")
    parser.add_argument("--embb-rate", default="900M", help="Total eMBB UDP flood bitrate")
    parser.add_argument("--embb-parallel", type=int, default=4, help="iperf3 -P parallel UDP streams")
    parser.add_argument("--duration", type=float, default=25.0)
    parser.add_argument("--burst-start", type=float, default=5.0)
    parser.add_argument("--burst-end", type=float, default=20.0)
    parser.add_argument("--sla-ms", type=float, default=3.0)
    parser.add_argument("--urllc-ip", default="", help="Override VM URLLC UE IP (e.g. 10.45.0.3)")
    parser.add_argument("--embb-ip", default="", help="Override VM eMBB UE IP (e.g. 10.46.0.4)")
    parser.add_argument("--vm-ssh", default="telmat@192.168.122.209")
    parser.add_argument("--ssh-key", default="/home/telmat/.ssh/id_ed25519")
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    state = json.loads(STATE_FILE.read_text())
    base_ssh = f"ssh -i {args.ssh_key} -o StrictHostKeyChecking=no {args.vm_ssh}"
    base_scp = f"scp -i {args.ssh_key} -o StrictHostKeyChecking=no"

    if args.upf_cpuset:
        print(f"[*] Updating UPFs: cpuset={args.upf_cpuset}, urllc_shares={args.urllc_shares}, embb_shares={args.embb_shares}")
        set_upf_cpuset(args.upf_cpuset, args.urllc_shares, args.embb_shares)

    # Deploy urllc_probe.py to dn-urllc and VM
    probe_local = ROOT_DIR / "experiments" / "urllc_probe.py"
    run(f"docker cp {probe_local} dn-urllc:/tmp/urllc_probe.py", check=True)
    run(f"docker exec dn-urllc pkill -f urllc_probe.py", check=False)
    run("docker exec -d dn-urllc python3 /tmp/urllc_probe.py --mode server --bind 10.60.1.10 --port 9000", check=True)
    run(f"{base_scp} {probe_local} {args.vm_ssh}:~/5g-slice-isolation/urllc_probe.py", check=True)

    # Ensure iperf3 server is fresh on dn-embb
    run("docker exec dn-embb pkill -x iperf3", check=False)
    run("docker exec -d dn-embb iperf3 -s -p 5201", check=True)
    time.sleep(0.5)

    auto_urllc_ip, auto_embb_ip = get_vm_tunnel_ips(base_ssh)
    urllc_ip = args.urllc_ip or auto_urllc_ip
    embb_ip = args.embb_ip or auto_embb_ip
    print(f"[*] Using VM UE tunnels: URLLC={urllc_ip}, eMBB={embb_ip}")

    # Pre-flight check: verify OVS bridges & end-to-end connectivity before starting
    if run("ovs-vsctl br-exists s_ran").returncode != 0:
        print("[ERROR] OVS bridge s_ran is missing! Restart topology.py first.", file=sys.stderr)
        return 1
    pf = run(f'{base_ssh} "ping -I {urllc_ip} -c 2 -W 1 10.60.1.10"')
    if pf.returncode != 0:
        print(f"[ERROR] Pre-flight URLLC ping failed:\n{pf.stdout}\n{pf.stderr}", file=sys.stderr)
        return 1

    # Start Host 1 200 ms telemetry collector thread
    telemetry_samples = []
    t_tel = threading.Thread(
        target=telemetry_collector, args=(state, args.duration + 0.5, telemetry_samples), daemon=True
    )
    t_tel.start()

    # Start URLLC 100 pkt/s probe on VM (runs full duration)
    vm_probe_json = f"/tmp/urllc_{args.tag}.json"
    probe_proc = subprocess.Popen(
        f'{base_ssh} "python3 ~/5g-slice-isolation/urllc_probe.py --mode client '
        f'--server 10.60.1.10 --port 9000 --bind {urllc_ip} --rate 100 '
        f'--duration {args.duration} --sla-ms {args.sla_ms} '
        f'--burst-start {args.burst_start} --burst-end {args.burst_end} --out {vm_probe_json}"',
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    # Wait until burst start, then fire eMBB UDP flood
    time.sleep(args.burst_start)
    burst_dur = int(args.burst_end - args.burst_start)
    total_mbps = float(args.embb_rate.rstrip("Mm"))
    per_stream_mbps = total_mbps / args.embb_parallel
    dn_embb_before = read_net_drops("sdn-dnem")
    t_flood_start = time.perf_counter()
    print(
        f"[*] Firing eMBB UDP flood: total={total_mbps:.0f}M ({args.embb_parallel}x{per_stream_mbps:.1f}M) for {burst_dur}s..."
    )
    iperf_res = run(
        f'{base_ssh} "timeout {burst_dur + 6} iperf3 -B {embb_ip} -c 10.60.2.10 -u -P {args.embb_parallel} '
        f'-b {per_stream_mbps:.1f}M -l 1200 -t {burst_dur} --connect-timeout 3000 -J"'
    )
    t_flood_elapsed = max(0.1, time.perf_counter() - t_flood_start)
    dn_embb_after = read_net_drops("sdn-dnem")
    dn_tx_bytes = dn_embb_after["tx_bytes"] - dn_embb_before["tx_bytes"]
    dn_delivered_mbps = round((dn_tx_bytes * 8.0) / (burst_dur * 1e6), 2)

    probe_out, probe_err = probe_proc.communicate(timeout=args.duration + 15)
    t_tel.join(timeout=5.0)

    if probe_proc.returncode != 0:
        print(f"[ERROR] URLLC probe failed:\n{probe_err}", file=sys.stderr)
        return 1

    local_probe_json = OUT_DIR / f"urllc_{args.tag}.json"
    run(f"{base_scp} {args.vm_ssh}:{vm_probe_json} {local_probe_json}", check=True)
    probe_data = json.loads(local_probe_json.read_text())

    # Parse iperf3 summary + always include host-side DN delivered Mbps
    embb_summary = {
        "target_mbps": total_mbps,
        "dn_delivered_mbps": dn_delivered_mbps,
        "iperf_rc": iperf_res.returncode,
    }
    if iperf_res.returncode == 0 and iperf_res.stdout.strip():
        try:
            j = json.loads(iperf_res.stdout)
            s = j["end"]["sum"]
            embb_summary.update(
                {
                    "achieved_mbps": round(s["bits_per_second"] / 1e6, 2),
                    "lost_percent": round(s.get("lost_percent", 0.0), 3),
                    "jitter_ms": round(s.get("jitter_ms", 0.0), 3),
                    "packets": s.get("packets", 0),
                    "lost_packets": s.get("lost_packets", 0),
                }
            )
        except Exception as e:
            embb_summary["parse_error"] = str(e)
    elif iperf_res.stderr.strip():
        embb_summary["error"] = iperf_res.stderr.strip()

    # Compute telemetry averages per phase
    def avg_tel(t_lo: float, t_hi: float) -> dict:
        sub = [x for x in telemetry_samples if t_lo <= x["t_s"] < t_hi]
        if not sub:
            return {}
        return {
            "samples": len(sub),
            "upf_urllc_cpu_pct_avg": round(sum(x["upf_urllc_cpu_pct"] for x in sub) / len(sub), 2),
            "upf_embb_cpu_pct_avg": round(sum(x["upf_embb_cpu_pct"] for x in sub) / len(sub), 2),
            "upf_urllc_ipc_avg": round(sum(x["upf_urllc_perf"].get("ipc", 0.0) for x in sub) / len(sub), 3),
            "upf_urllc_cache_misses_avg": round(
                sum(x["upf_urllc_perf"].get("cache-misses", 0.0) for x in sub) / len(sub), 1
            ),
            "upf_urllc_ctx_sw_avg": round(
                sum(x["upf_urllc_perf"].get("context-switches", 0.0) for x in sub) / len(sub), 1
            ),
        }

    report = {
        "tag": args.tag,
        "upf_cpuset": args.upf_cpuset or state.get("upf_cpuset"),
        "urllc_shares": args.urllc_shares,
        "embb_shares": args.embb_shares,
        "urllc_phases": probe_data["phases"],
        "urllc_overall": probe_data["overall"],
        "embb_flood": embb_summary,
        "telemetry_phases": {
            "pre_burst": avg_tel(0.0, args.burst_start),
            "burst": avg_tel(args.burst_start, args.burst_end),
            "post_burst": avg_tel(args.burst_end, args.duration + 1.0),
        },
        "telemetry_200ms": telemetry_samples,
        "urllc_windows_200ms": probe_data["windows_200ms"],
    }

    report_path = OUT_DIR / f"stress_{args.tag}.json"
    report_path.write_text(json.dumps(report, indent=2))

    print("\n================ BASELINE STRESS SUMMARY ================")
    print(f"Tag: {args.tag} | UPF cpuset: {report['upf_cpuset']} | shares URLLC/eMBB: {args.urllc_shares}/{args.embb_shares}")
    print(f"eMBB UDP Flood: {json.dumps(embb_summary)}")
    for ph in ["pre_burst", "burst", "post_burst"]:
        u = report["urllc_phases"][ph]
        t = report["telemetry_phases"][ph]
        print(
            f"  [{ph:10s}] URLLC avg={u['avg_ms']:5.2f}ms p99={u['p99_ms']:5.2f}ms max={u['max_ms']:6.2f}ms "
            f"jitter={u['jitter_ms']:4.2f}ms drops={u['drops']:3d} viol(>3ms)={u['sla_violation_rate_pct']:5.1f}% | "
            f"CPU(U/E)={t.get('upf_urllc_cpu_pct_avg',0):4.1f}%/{t.get('upf_embb_cpu_pct_avg',0):5.1f}% "
            f"IPC={t.get('upf_urllc_ipc_avg',0):.3f} cmiss={t.get('upf_urllc_cache_misses_avg',0):.0f} "
            f"ctx={t.get('upf_urllc_ctx_sw_avg',0):.0f}"
        )
    print(f"Saved full report to: {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
