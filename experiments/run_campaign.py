#!/usr/bin/env python3
"""Self-healing, resumable 30-trial/strategy experimental campaign orchestrator.

Features:
  - Interleaved execution order across reps, burst volumes, and strategies
  - Automatic testbed lifecycle management (topology.py --mode daemon + VM UERANSIM)
  - OVS watchdog & auto-recovery if an external session runs `mn -c`
  - Checkpoint/resume per trial JSON + incremental summary_trials.csv
"""

import argparse
import csv
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
PYTHON_BIN = "/home/telmat/.venvs/ear-ubuntu24/bin/python"
TOPO_SCRIPT = ROOT_DIR / "testbed" / "topology.py"
TRIAL_SCRIPT = ROOT_DIR / "experiments" / "run_strategy_trial.py"
PROBE_SCRIPT = ROOT_DIR / "experiments" / "urllc_probe.py"
STATE_FILE = ROOT_DIR / "logs" / "testbed_state.json"
TOPO_LOG = ROOT_DIR / "logs" / "campaign_topology.log"


CSV_FIELDS = [
    "tag",
    "rep",
    "strategy",
    "burst_mbps",
    "urllc_avg_ms",
    "urllc_p95_ms",
    "urllc_p99_ms",
    "urllc_max_ms",
    "urllc_jitter_ms",
    "urllc_drops",
    "urllc_viol_pct",
    "embb_delivered_mbps",
    "embb_loss_pct",
    "reaction_ms_avg",
    "restore_s",
    "migrations",
    "ctx_sw_avg",
    "tel_cpu_pct",
    "prom_ok",
]


def sh(cmd: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, text=True, capture_output=True, check=check)


def is_valid_trial_file(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        d = json.loads(path.read_text())
        post_drop = d["urllc_phases"]["post_burst"]["drop_pct"]
        pre_drop = d["urllc_phases"]["pre_burst"]["drop_pct"]
        embb = d.get("embb_flood", {})
        return (
            post_drop < 80.0
            and pre_drop < 80.0
            and embb.get("iperf_rc", 0) == 0
            and embb.get("dn_delivered_mbps", 0.0) >= 5.0
            and len(d.get("burst_rtts_ms", [])) > 0
        )
    except Exception:
        return False


def extract_csv_row(d: dict, rep: int) -> dict:
    b = d["urllc_phases"]["burst"]
    embb = d["embb_flood"]
    ag = d.get("agent_summary", {})
    hist = d.get("agent_history", [])
    ctx_vals = [h["obs"]["urllc_ctx_switches"] for h in hist if h.get("obs")]
    ctx_avg = round(sum(ctx_vals) / len(ctx_vals), 2) if ctx_vals else 0.0
    return {
        "tag": d["tag"],
        "rep": rep,
        "strategy": d["strategy"],
        "burst_mbps": d.get("burst_volume_mbps", embb.get("target_mbps", 0.0)),
        "urllc_avg_ms": b["avg_ms"],
        "urllc_p95_ms": b["p95_ms"],
        "urllc_p99_ms": b["p99_ms"],
        "urllc_max_ms": b["max_ms"],
        "urllc_jitter_ms": b["jitter_ms"],
        "urllc_drops": b["drops"],
        "urllc_viol_pct": b["sla_violation_rate_pct"],
        "embb_delivered_mbps": embb.get("dn_delivered_mbps", 0.0),
        "embb_loss_pct": embb.get("throughput_loss_pct", 0.0),
        "reaction_ms_avg": ag.get("reaction_time_ms_avg", 0.0),
        "restore_s": ag.get("time_to_restore_compliance_s", ""),
        "migrations": ag.get("migrations_triggered", 0),
        "ctx_sw_avg": ctx_avg,
        "tel_cpu_pct": ag.get("telemetry_cpu_overhead_pct_avg", 0.0),
        "prom_ok": d.get("prometheus_verified", False),
    }


class CampaignManager:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.out_dir = Path(args.out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.base_ssh = f"ssh -i {args.ssh_key} -o StrictHostKeyChecking=no {args.vm_ssh}"
        self.base_scp = f"scp -i {args.ssh_key} -o StrictHostKeyChecking=no"
        self.topo_proc: Optional[subprocess.Popen] = None
        self.urllc_ip: str = ""
        self.embb_ip: str = ""
        self.recoveries: int = 0
        self.stop_requested = False

    def stop_testbed(self) -> None:
        if self.topo_proc is not None:
            print("[*] Stopping topology daemon cleanly...", flush=True)
            try:
                self.topo_proc.send_signal(signal.SIGTERM)
                self.topo_proc.wait(timeout=15)
            except Exception:
                try:
                    self.topo_proc.kill()
                    self.topo_proc.wait(timeout=5)
                except Exception:
                    pass
            self.topo_proc = None
        # Ensure VM UEs/gNB are stopped cleanly at campaign end
        sh(f'{self.base_ssh} "echo telmat123 | sudo -S pkill -x nr-ue 2>/dev/null || true; '
           f'echo telmat123 | sudo -S pkill -x nr-gnb 2>/dev/null || true"')

    def _get_vm_tunnel_ips(self) -> Tuple[List[str], List[str]]:
        res = sh(f'{self.base_ssh} "ip -4 -br addr show | grep uesimtun"')
        u_ips, e_ips = [], []
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                ip = parts[2].split("/")[0]
                if ip.startswith("10.45."):
                    u_ips.append(ip)
                elif ip.startswith("10.46."):
                    e_ips.append(ip)
        return u_ips, e_ips

    def start_testbed(self) -> None:
        self.stop_testbed()
        STATE_FILE.unlink(missing_ok=True)
        TOPO_LOG.parent.mkdir(parents=True, exist_ok=True)
        log_fh = open(TOPO_LOG, "w")
        print("[*] Starting ComNetsEmu Open5GS testbed (upf-cpus=4)...", flush=True)
        self.topo_proc = subprocess.Popen(
            [PYTHON_BIN, str(TOPO_SCRIPT), "--mode", "daemon", "--upf-cpus", "4"],
            stdout=log_fh,
            stderr=subprocess.STDOUT,
        )

        deadline = time.time() + 60.0
        while time.time() < deadline:
            if STATE_FILE.exists() and sh("ovs-vsctl br-exists s_ran").returncode == 0:
                break
            if self.topo_proc.poll() is not None:
                raise RuntimeError(f"topology.py exited prematurely! See {TOPO_LOG}")
            time.sleep(0.5)
        else:
            raise RuntimeError(f"Timed out waiting for testbed readiness. See {TOPO_LOG}")

        # Deploy probe & servers once per testbed startup
        sh(f"docker cp {PROBE_SCRIPT} dn-urllc:/tmp/urllc_probe.py", check=True)
        sh("docker exec -d dn-urllc python3 /tmp/urllc_probe.py --mode server --bind 10.60.1.10 --port 9000", check=True)
        sh(f"{self.base_scp} {PROBE_SCRIPT} {self.args.vm_ssh}:~/5g-slice-isolation/urllc_probe.py", check=True)
        sh("docker exec -d dn-embb iperf3 -s -p 5201", check=True)

        # Start VM gNB + separated UE1 (URLLC) + UE2 (eMBB) + optional background UEs
        print(f"[*] Starting VM UERANSIM (bg_ues={self.args.bg_ues})...", flush=True)
        sh(
            f'{self.base_ssh} "echo telmat123 | sudo -S bash -c \''
            f'pkill -x nr-ue 2>/dev/null || true; '
            f'pkill -x nr-gnb 2>/dev/null || true; '
            f'sleep 1; '
            f'nohup /home/telmat/UERANSIM/build/nr-gnb -c /home/telmat/5g-slice-isolation/configs/gnb.yaml >/home/telmat/5g-slice-isolation/gnb.log 2>&1 & '
            f'sleep 2; '
            f'nohup /home/telmat/UERANSIM/build/nr-ue -c /home/telmat/5g-slice-isolation/configs/ue-dual-slice.yaml >/home/telmat/5g-slice-isolation/ue1.log 2>&1 & '
            f'sleep 2\'"',
            check=True,
        )
        u1, _ = self._get_vm_tunnel_ips()
        if not u1:
            raise RuntimeError("UE1 failed to establish URLLC tunnel")
        self.urllc_ip = u1[0]

        sh(
            f'{self.base_ssh} "echo telmat123 | sudo -S bash -c \''
            f'nohup /home/telmat/UERANSIM/build/nr-ue -c /home/telmat/5g-slice-isolation/configs/ue2.yaml >/home/telmat/5g-slice-isolation/ue2.log 2>&1 & '
            f'sleep 2\'"',
            check=True,
        )
        _, e2 = self._get_vm_tunnel_ips()
        if len(e2) < 2:
            raise RuntimeError(f"UE2 failed to establish separate eMBB tunnel (got {e2})")
        self.embb_ip = e2[-1]

        if self.args.bg_ues > 0:
            sh(
                f'{self.base_ssh} "echo telmat123 | sudo -S bash -c \''
                f'sed s/imsi-999700000000001/imsi-999700000000003/ /home/telmat/5g-slice-isolation/configs/ue-dual-slice.yaml > /home/telmat/5g-slice-isolation/configs/ue-bg.yaml; '
                f'nohup /home/telmat/UERANSIM/build/nr-ue -c /home/telmat/5g-slice-isolation/configs/ue-bg.yaml -n {self.args.bg_ues} >/home/telmat/5g-slice-isolation/ue-bg.log 2>&1 & '
                f'sleep 6\'"',
                check=True,
            )

        # Verify pre-flight connectivity (retry briefly while bg UEs finish ip-rule setup)
        pf = None
        for _ in range(6):
            pf = sh(f'{self.base_ssh} "ping -I {self.urllc_ip} -c 2 -W 1 10.60.1.10"')
            if pf.returncode == 0:
                break
            time.sleep(1.0)
        if pf is None or pf.returncode != 0:
            out_s = pf.stdout if pf else ""
            err_s = pf.stderr if pf else ""
            raise RuntimeError(f"Testbed startup ping check failed:\n{out_s}\n{err_s}")
        print(f"[OK] Testbed ready! URLLC_UE={self.urllc_ip}, eMBB_UE={self.embb_ip}", flush=True)

    def recover_testbed(self) -> None:
        self.recoveries += 1
        print(f"[WATCHDOG] Triggering testbed recovery #{self.recoveries}...", flush=True)
        time.sleep(2.0)
        self.start_testbed()

    def write_csv_summary(self, rows: List[dict]) -> None:
        csv_path = self.out_dir / "summary_trials.csv"
        with open(csv_path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            writer.writeheader()
            writer.writerows(rows)

    def run(self) -> int:
        schedule = []
        for rep in range(1, self.args.reps + 1):
            for vol in self.args.volumes:
                for strat in self.args.strategies:
                    schedule.append((rep, vol, strat, f"{strat}_{vol}_r{rep:02d}"))

        total = len(schedule)
        rows: List[dict] = []
        pending = []
        for rep, vol, strat, tag in schedule:
            fpath = self.out_dir / f"{tag}.json"
            if is_valid_trial_file(fpath):
                rows.append(extract_csv_row(json.loads(fpath.read_text()), rep))
            else:
                if fpath.exists():
                    fpath.unlink(missing_ok=True)
                pending.append((rep, vol, strat, tag))

        self.write_csv_summary(rows)
        print(f"[*] Campaign schedule: {total} total | {len(rows)} cached | {len(pending)} pending", flush=True)
        if not pending:
            print("[OK] All scheduled trials already completed!", flush=True)
            return 0

        try:
            for boot_try in range(1, 4):
                try:
                    self.start_testbed()
                    break
                except Exception as exc:
                    print(f"[WARN] start_testbed attempt {boot_try}/3 failed: {exc}", flush=True)
                    if boot_try == 3:
                        raise
                    time.sleep(3.0)
            done_count = len(rows)

            for rep, vol, strat, tag in pending:
                if self.stop_requested:
                    break
                fpath = self.out_dir / f"{tag}.json"
                for attempt in range(1, self.args.max_retries + 1):
                    if sh("ovs-vsctl br-exists s_ran").returncode != 0:
                        self.recover_testbed()

                    cmd = [
                        PYTHON_BIN,
                        str(TRIAL_SCRIPT),
                        "--strategy", strat,
                        "--direction", self.args.direction,
                        "--embb-rate", vol,
                        "--embb-parallel", "4",
                        "--duration", str(self.args.duration),
                        "--burst-start", str(self.args.burst_start),
                        "--burst-end", str(self.args.burst_end),
                        "--sla-ms", str(self.args.sla_ms),
                        "--urllc-ip", self.urllc_ip,
                        "--embb-ip", self.embb_ip,
                        "--skip-deploy",
                        "--out-dir", str(self.out_dir),
                        "--tag", tag,
                    ]
                    proc = subprocess.run(cmd, text=True)
                    if proc.returncode == 0 and is_valid_trial_file(fpath):
                        rows.append(extract_csv_row(json.loads(fpath.read_text()), rep))
                        self.write_csv_summary(rows)
                        done_count += 1
                        print(f"[PROGRESS {done_count}/{total}] Completed {tag} (recoveries={self.recoveries})", flush=True)
                        time.sleep(1.0)
                        break

                    print(f"[WARN] Trial {tag} attempt {attempt}/{self.args.max_retries} failed (rc={proc.returncode})", flush=True)
                    fpath.unlink(missing_ok=True)
                    if attempt == self.args.max_retries:
                        raise RuntimeError(f"Trial {tag} failed after {self.args.max_retries} attempts")
                    ovs_ok = sh("ovs-vsctl br-exists s_ran").returncode == 0
                    u_ok = sh(f'{self.base_ssh} "ping -I {self.urllc_ip} -c 1 -W 1 10.60.1.10"').returncode == 0
                    e_ok = sh(f'{self.base_ssh} "ping -I {self.embb_ip} -c 1 -W 1 10.60.2.10"').returncode == 0
                    if (not ovs_ok) or (not u_ok) or (not e_ok) or attempt >= 2:
                        self.recover_testbed()
                    else:
                        print("[*] OVS & both UE slices healthy; retrying trial cleanly in 2s...", flush=True)
                        time.sleep(2.0)

        finally:
            self.stop_testbed()
            # Ensure output directory & files are readable/writable by the invoking user
            suid = os.environ.get("SUDO_UID")
            sgid = os.environ.get("SUDO_GID")
            if suid and sgid:
                sh(f"chown -R {suid}:{sgid} {self.out_dir.parent}", check=False)

        print(f"[DONE] Campaign finished: {len(rows)}/{total} trials saved in {self.out_dir} (recoveries={self.recoveries})")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run full multi-trial 5G Slice Isolation campaign")
    parser.add_argument(
        "--strategies",
        nargs="+",
        default=["best_effort", "static_reservation", "rule_based", "agentic"],
    )
    parser.add_argument("--volumes", nargs="+", default=["500M", "700M", "900M"])
    parser.add_argument("--reps", type=int, default=10)
    parser.add_argument("--duration", type=float, default=16.0)
    parser.add_argument("--burst-start", type=float, default=3.0)
    parser.add_argument("--burst-end", type=float, default=13.0)
    parser.add_argument("--sla-ms", type=float, default=5.0)
    parser.add_argument("--direction", default="downlink")
    parser.add_argument("--bg-ues", type=int, default=0)
    parser.add_argument("--max-retries", type=int, default=4)
    parser.add_argument("--vm-ssh", default="telmat@192.168.122.209")
    parser.add_argument("--ssh-key", default="/home/telmat/.ssh/id_ed25519")
    parser.add_argument("--out-dir", default=str(ROOT_DIR / "results" / "campaign"))
    args = parser.parse_args()

    mgr = CampaignManager(args)

    def _sig(signum, frame):
        mgr.stop_requested = True
        mgr.stop_testbed()
        sys.exit(1)

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    return mgr.run()


if __name__ == "__main__":
    sys.exit(main())
