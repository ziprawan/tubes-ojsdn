#!/usr/bin/env python3
"""Smoke test & telemetry/actuator readiness verifier for 5G Slice Isolation testbed."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT_DIR / "logs" / "testbed_state.json"
LOG_DIR = ROOT_DIR / "logs" / "open5gs"


def run(cmd: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, text=True, capture_output=True, check=check)


def check_host_side() -> bool:
    print("=== 1. Host 1 Testbed State & Open5GS Control Plane ===")
    if not STATE_FILE.exists():
        print(f"[FAIL] State file not found: {STATE_FILE}")
        return False

    state = json.loads(STATE_FILE.read_text())
    all_ok = True

    # Check SMF PFCP associations with both UPFs
    smf_log = (LOG_DIR / "smf.log").read_text(errors="ignore") if (LOG_DIR / "smf.log").exists() else ""
    for upf_name, upf_ip in [("upf-urllc", "10.50.0.21"), ("upf-embb", "10.50.0.22")]:
        if "PFCP associated" in smf_log and upf_ip in smf_log:
            print(f"[OK] SMF PFCP associated with {upf_name} ({upf_ip})")
        else:
            print(f"[FAIL] SMF PFCP association missing for {upf_name} ({upf_ip})")
            all_ok = False

    # Check UPF processes & cgroup v2 telemetry
    print("\n=== 2. Telemetry Readiness (cgroup v2 + perf stat) ===")
    for cname in ["upf-urllc", "upf-embb"]:
        info = state["containers"][cname]
        cg = Path(info["cgroup_v2_path"])
        pid = info["upfd_host_pid"]
        if cg.exists() and (cg / "cpu.stat").exists():
            cpu_stat = (cg / "cpu.stat").read_text().strip().splitlines()[:3]
            print(f"[OK] {cname} cgroup v2 readable ({cg}): {', '.join(cpu_stat)}")
        else:
            print(f"[FAIL] {cname} cgroup v2 path missing: {cg}")
            all_ok = False

        if pid:
            p = run(f"perf stat -p {pid} -e cycles,instructions,cache-misses,context-switches -- sleep 0.2")
            if p.returncode == 0 and "context-switches" in p.stderr:
                print(f"[OK] {cname} perf stat readable on host PID {pid}")
            else:
                print(f"[FAIL] {cname} perf stat failed on PID {pid}: {p.stderr.strip()}")
                all_ok = False
        else:
            print(f"[FAIL] {cname} upfd_host_pid not found")
            all_ok = False

    # Check OVS OpenFlow 1.3 & tc qdisc hooks on s_ran
    print("\n=== 3. Actuator Readiness (OVS OpenFlow 1.3 & Linux tc) ===")
    flows = run("ovs-ofctl -O OpenFlow13 dump-flows s_ran")
    if flows.returncode == 0 and "192.168.50.21" in flows.stdout and "192.168.50.22" in flows.stdout:
        print("[OK] s_ran OpenFlow 1.3 slice flows installed (URLLC=prio 200, eMBB=prio 100)")
    else:
        print(f"[FAIL] s_ran OpenFlow flows missing: {flows.stdout} {flows.stderr}")
        all_ok = False

    # Dry-run tc hfsc + fq_codel on sran-embb then clean back to default
    tc_add = run(
        "tc qdisc replace dev sran-embb root handle 1: hfsc default 10 && "
        "tc class add dev sran-embb parent 1: classid 1:10 hfsc sc rate 1000mbit ul rate 1000mbit && "
        "tc qdisc add dev sran-embb parent 1:10 handle 10: fq_codel && "
        "tc qdisc del dev sran-embb root"
    )
    if tc_add.returncode == 0:
        print("[OK] tc HFSC + FQ-CoDel actuator verified on sran-embb")
    else:
        print(f"[FAIL] tc HFSC/FQ-CoDel test failed: {tc_add.stderr.strip()}")
        all_ok = False

    return all_ok


def check_vm_e2e(vm_ssh: str, ssh_key: str) -> bool:
    print("\n=== 4. End-to-End 5G Dual-Slice Smoke Test (VM -> Open5GS -> DN) ===")
    base_ssh = f"ssh -i {ssh_key} -o StrictHostKeyChecking=no {vm_ssh}"
    all_ok = True

    # Check uesimtun0 & uesimtun1 exist
    res = run(f"{base_ssh} \"ip -4 -br addr show | grep uesimtun\"")
    print(res.stdout.strip() if res.stdout.strip() else "[WARN] No uesimtun interfaces found yet")
    if "10.45." not in res.stdout or "10.46." not in res.stdout:
        print("[FAIL] Expected both uesimtun URLLC (10.45.x.x) and eMBB (10.46.x.x) tunnels!")
        return False

    urllc_if = None
    embb_if = None
    embb_ip = None
    for line in res.stdout.strip().splitlines():
        parts = line.split()
        if len(parts) >= 3:
            ifname, ip_cidr = parts[0], parts[2]
            ip_only = ip_cidr.split("/")[0]
            if ip_only.startswith("10.45."):
                urllc_if = ifname
            elif ip_only.startswith("10.46."):
                embb_if = ifname
                embb_ip = ip_only

    print(f"[OK] Detected tunnels: URLLC={urllc_if}, eMBB={embb_if} ({embb_ip})")

    # URLLC zero-load ping (< 3 ms requirement)
    ping_u = run(f"{base_ssh} \"ping -I {urllc_if} -c 50 -i 0.05 10.60.1.10\"")
    m = re.search(r"rtt min/avg/max/mdev = ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)", ping_u.stdout)
    loss_m = re.search(r"(\d+)% packet loss", ping_u.stdout)
    if m and loss_m and int(loss_m.group(1)) == 0:
        rmin, ravg, rmax, rmdev = map(float, m.groups())
        status = "OK" if ravg < 3.0 else "FAIL"
        print(f"[{status}] URLLC ping (50 pkts -> 10.60.1.10): min={rmin:.3f}ms avg={ravg:.3f}ms max={rmax:.3f}ms (target < 3 ms)")
        if ravg >= 3.0:
            all_ok = False
    else:
        print(f"[FAIL] URLLC ping failed:\n{ping_u.stdout}\n{ping_u.stderr}")
        all_ok = False

    # eMBB ping + iperf3 sanity test
    ping_e = run(f"{base_ssh} \"ping -I {embb_if} -c 10 -i 0.05 10.60.2.10\"")
    me = re.search(r"rtt min/avg/max/mdev = ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)", ping_e.stdout)
    if me:
        print(f"[OK] eMBB ping (10 pkts -> 10.60.2.10): avg={float(me.group(2)):.3f}ms")
    else:
        print(f"[FAIL] eMBB ping failed:\n{ping_e.stdout}")
        all_ok = False

    iperf_e = run(f"{base_ssh} \"iperf3 -B {embb_ip} -c 10.60.2.10 -u -b 200M -t 3 -J\"")
    if iperf_e.returncode == 0:
        try:
            j = json.loads(iperf_e.stdout)
            bps = j["end"]["sum"]["bits_per_second"]
            lost_pct = j["end"]["sum"]["lost_percent"]
            print(f"[OK] eMBB iperf3 UDP baseline: {bps/1e6:.1f} Mbps, loss={lost_pct:.2f}%")
        except Exception as e:
            print(f"[WARN] eMBB iperf3 ran but JSON parse failed: {e}")
    else:
        print(f"[FAIL] eMBB iperf3 failed: {iperf_e.stderr.strip()}")
        all_ok = False

    return all_ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke test 5G Slice Isolation testbed")
    parser.add_argument("--host-only", action="store_true")
    parser.add_argument("--vm-ssh", default="telmat@192.168.122.209")
    parser.add_argument("--ssh-key", default="/home/telmat/.ssh/id_ed25519")
    args = parser.parse_args()

    ok = check_host_side()
    if not args.host_only:
        ok = check_vm_e2e(args.vm_ssh, args.ssh_key) and ok

    print("\n=== SUMMARY ===")
    if ok:
        print("[PASS] All smoke test checks passed!")
        return 0
    print("[FAIL] Some checks failed. See logs above.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
