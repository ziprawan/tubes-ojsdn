#!/usr/bin/env python3
"""200 ms Interference Observer with streaming perf stat, cgroup v2, socket drops & Prometheus.

Pinned to dedicated observer CPUs (default 6-7) so telemetry collection does not
contend with co-located UPFs and its own CPU overhead is cleanly measurable.
"""

from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
from typing import Dict, Optional


@dataclass
class ObservationSnapshot:
    t_s: float
    # URLLC slice latency (live 200 ms window)
    urllc_p99_ms: float
    urllc_avg_ms: float
    urllc_jitter_ms: float
    urllc_drops: int
    urllc_latency_age_ms: float
    # Kernel perf counters on upf-urllc (200 ms streaming)
    urllc_cycles: float
    urllc_instructions: float
    urllc_ipc: float
    urllc_cache_misses: float
    urllc_ctx_switches: float
    # cgroup v2 CPU & pressure
    urllc_cpu_pct: float
    embb_cpu_pct: float
    embb_throttled_pct: float
    urllc_cpu_psi_avg10: float
    # Socket & NIC drop deltas
    urllc_udp_socket_drops_delta: int
    embb_udp_socket_drops_delta: int
    sran_urllc_drops_delta: int
    sran_embb_drops_delta: int
    # Telemetry self-overhead (% of 1 CPU core)
    telemetry_cpu_overhead_pct: float


def _read_cgroup_cpu_stat(cg_path: Path) -> Dict[str, int]:
    out: Dict[str, int] = {}
    p = cg_path / "cpu.stat"
    if p.exists():
        for line in p.read_text().splitlines():
            parts = line.split()
            if len(parts) == 2:
                try:
                    out[parts[0]] = int(parts[1])
                except ValueError:
                    pass
    return out


def _read_cgroup_psi_avg10(cg_path: Path) -> float:
    p = cg_path / "cpu.pressure"
    if not p.exists():
        return 0.0
    for line in p.read_text().splitlines():
        if line.startswith("some "):
            for token in line.split():
                if token.startswith("avg10="):
                    try:
                        return float(token.split("=", 1)[1])
                    except ValueError:
                        return 0.0
    return 0.0


def _read_udp_socket_drops(host_pid: Optional[int]) -> int:
    """Read total UDP socket drops inside a container's network namespace directly from /proc."""
    if not host_pid:
        return 0
    p = Path(f"/proc/{host_pid}/net/udp")
    if not p.exists():
        return 0
    total = 0
    try:
        lines = p.read_text().splitlines()[1:]
        for line in lines:
            cols = line.split()
            if len(cols) >= 13:
                total += int(cols[-1])
    except (OSError, ValueError):
        pass
    return total


def _read_net_drops(ifname: str) -> int:
    base = Path(f"/sys/class/net/{ifname}/statistics")
    if not base.exists():
        return 0
    try:
        rx = int((base / "rx_dropped").read_text().strip())
        tx = int((base / "tx_dropped").read_text().strip())
        return rx + tx
    except (OSError, ValueError):
        return 0


def _read_proc_cpu_ticks(pid: int) -> int:
    p = Path(f"/proc/{pid}/stat")
    if not p.exists():
        return 0
    try:
        content = p.read_text()
        after_comm = content[content.rfind(")") + 2 :].split()
        # utime is index 11, stime is index 12 after ')'
        return int(after_comm[11]) + int(after_comm[12])
    except (OSError, ValueError, IndexError):
        return 0


class InterferenceObserver:
    def __init__(
        self,
        state: dict,
        interval_ms: int = 200,
        latency_bind: str = "0.0.0.0",
        latency_port: int = 9105,
        prometheus_port: int = 9100,
        enable_prometheus: bool = True,
        urllc_port_if: str = "sran-urllc",
        embb_port_if: str = "sran-embb",
    ):
        self.state = state
        self.interval_ms = interval_ms
        self.latency_bind = latency_bind
        self.latency_port = latency_port
        self.prometheus_port = prometheus_port
        self.enable_prometheus = enable_prometheus
        self.urllc_port_if = urllc_port_if
        self.embb_port_if = embb_port_if

        u_info = state["containers"]["upf-urllc"]
        e_info = state["containers"]["upf-embb"]
        self.u_cg = Path(u_info["cgroup_v2_path"])
        self.e_cg = Path(e_info["cgroup_v2_path"])
        self.u_pid: Optional[int] = u_info.get("upfd_host_pid")
        self.e_pid: Optional[int] = e_info.get("upfd_host_pid")
        self.u_init_pid: Optional[int] = u_info.get("init_pid")
        self.e_init_pid: Optional[int] = e_info.get("init_pid")

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._perf_proc: Optional[subprocess.Popen] = None
        self._perf_latest: Dict[str, float] = {
            "cycles": 0.0,
            "instructions": 0.0,
            "ipc": 0.0,
            "cache-misses": 0.0,
            "context-switches": 0.0,
        }
        self._lat_latest: Dict[str, float] = {
            "p99_ms": 0.0,
            "avg_ms": 0.0,
            "jitter_ms": 0.0,
            "drops": 0,
            "recv_mono": 0.0,
        }
        self._agent_metrics: Dict[str, float] = {
            "embb_tc_rate_mbps": 950.0,
            "embb_cpu_quota": 1.0,
            "urllc_migrated": 0.0,
            "dual_lambda": 0.0,
            "reaction_time_ms": 0.0,
        }
        self._latest_snapshot: Optional[ObservationSnapshot] = None

        self._http_server: Optional[ThreadingHTTPServer] = None
        self._udp_sock: Optional[socket.socket] = None
        self._threads = []

        self._t0 = time.perf_counter()
        self._clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        self._prev_u_cg = _read_cgroup_cpu_stat(self.u_cg)
        self._prev_e_cg = _read_cgroup_cpu_stat(self.e_cg)
        self._prev_u_udp_drops = _read_udp_socket_drops(self.u_init_pid)
        self._prev_e_udp_drops = _read_udp_socket_drops(self.e_init_pid)
        self._prev_u_net_drops = _read_net_drops(self.urllc_port_if)
        self._prev_e_net_drops = _read_net_drops(self.embb_port_if)
        self._prev_sample_mono = time.perf_counter()
        self._prev_self_ticks = _read_proc_cpu_ticks(os.getpid())
        self._prev_perf_ticks = 0
        self._last_lat_recv_mono = 0.0

    def start(self) -> None:
        self._t0 = time.perf_counter()
        self._prev_sample_mono = self._t0
        self._start_perf_stream()
        self._start_latency_listener()
        if self.enable_prometheus:
            self._start_prometheus_exporter()

    def stop(self) -> None:
        self._stop.set()
        if self._perf_proc is not None:
            try:
                self._perf_proc.terminate()
                self._perf_proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._perf_proc.kill()
                except Exception:
                    pass
        if self._udp_sock is not None:
            try:
                self._udp_sock.close()
            except Exception:
                pass
        if self._http_server is not None:
            try:
                self._http_server.shutdown()
                self._http_server.server_close()
            except Exception:
                pass

    def update_agent_metrics(
        self,
        embb_tc_rate_mbps: float,
        embb_cpu_quota: float,
        urllc_migrated: bool,
        dual_lambda: float,
        reaction_time_ms: float,
    ) -> None:
        with self._lock:
            self._agent_metrics["embb_tc_rate_mbps"] = embb_tc_rate_mbps
            self._agent_metrics["embb_cpu_quota"] = embb_cpu_quota
            self._agent_metrics["urllc_migrated"] = 1.0 if urllc_migrated else 0.0
            self._agent_metrics["dual_lambda"] = dual_lambda
            self._agent_metrics["reaction_time_ms"] = reaction_time_ms

    def _start_perf_stream(self) -> None:
        if not self.u_pid:
            return
        cmd = [
            "perf",
            "stat",
            "-I",
            str(self.interval_ms),
            "-x,",
            "-p",
            str(self.u_pid),
            "-e",
            "cycles,instructions,cache-misses,context-switches",
        ]
        self._perf_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._prev_perf_ticks = _read_proc_cpu_ticks(self._perf_proc.pid)

        def reader() -> None:
            cur_ts = None
            batch: Dict[str, float] = {}
            assert self._perf_proc is not None and self._perf_proc.stderr is not None
            for raw in self._perf_proc.stderr:
                if self._stop.is_set():
                    break
                parts = [x.strip() for x in raw.split(",")]
                if len(parts) < 4:
                    continue
                ts_str, val_str, _, ev = parts[0], parts[1], parts[2], parts[3]
                if cur_ts is not None and ts_str != cur_ts and batch:
                    self._commit_perf_batch(batch)
                    batch = {}
                cur_ts = ts_str
                try:
                    batch[ev] = float(val_str)
                except ValueError:
                    batch[ev] = 0.0
            if batch:
                self._commit_perf_batch(batch)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        self._threads.append(t)

    def _commit_perf_batch(self, batch: Dict[str, float]) -> None:
        cyc = batch.get("cycles", 0.0)
        ins = batch.get("instructions", 0.0)
        ipc = round(ins / cyc, 4) if cyc > 0 else 0.0
        with self._lock:
            self._perf_latest["cycles"] = cyc
            self._perf_latest["instructions"] = ins
            self._perf_latest["ipc"] = ipc
            self._perf_latest["cache-misses"] = batch.get("cache-misses", 0.0)
            self._perf_latest["context-switches"] = batch.get("context-switches", 0.0)

    def _start_latency_listener(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.latency_bind, self.latency_port))
        sock.settimeout(0.2)
        self._udp_sock = sock

        def listener() -> None:
            while not self._stop.is_set():
                try:
                    data, _ = sock.recvfrom(4096)
                    msg = json.loads(data.decode("utf-8"))
                    with self._lock:
                        self._lat_latest["p99_ms"] = float(msg.get("p99_ms", 0.0))
                        self._lat_latest["avg_ms"] = float(msg.get("avg_ms", 0.0))
                        self._lat_latest["jitter_ms"] = float(msg.get("jitter_ms", 0.0))
                        self._lat_latest["drops"] = int(msg.get("drops", 0))
                        self._lat_latest["recv_mono"] = time.perf_counter()
                except socket.timeout:
                    continue
                except Exception:
                    if self._stop.is_set():
                        break

        t = threading.Thread(target=listener, daemon=True)
        t.start()
        self._threads.append(t)

    def _render_prometheus(self) -> str:
        with self._lock:
            snap = self._latest_snapshot
            ag = dict(self._agent_metrics)
        lines = [
            "# HELP slice_urllc_latency_p99_ms URLLC 200ms window P99 latency in ms",
            "# TYPE slice_urllc_latency_p99_ms gauge",
        ]
        if snap is not None:
            metrics = {
                "slice_urllc_latency_p99_ms": snap.urllc_p99_ms,
                "slice_urllc_latency_avg_ms": snap.urllc_avg_ms,
                "slice_urllc_jitter_ms": snap.urllc_jitter_ms,
                "slice_urllc_drops": snap.urllc_drops,
                "upf_urllc_ipc": snap.urllc_ipc,
                "upf_urllc_cache_misses": snap.urllc_cache_misses,
                "upf_urllc_ctx_switches": snap.urllc_ctx_switches,
                "upf_urllc_cpu_pct": snap.urllc_cpu_pct,
                "upf_embb_cpu_pct": snap.embb_cpu_pct,
                "upf_embb_throttled_pct": snap.embb_throttled_pct,
                "upf_urllc_cpu_psi_avg10": snap.urllc_cpu_psi_avg10,
                "upf_urllc_udp_socket_drops": snap.urllc_udp_socket_drops_delta,
                "upf_embb_udp_socket_drops": snap.embb_udp_socket_drops_delta,
                "telemetry_cpu_overhead_pct": snap.telemetry_cpu_overhead_pct,
                "agent_embb_tc_rate_mbps": ag["embb_tc_rate_mbps"],
                "agent_embb_cpu_quota": ag["embb_cpu_quota"],
                "agent_urllc_migrated": ag["urllc_migrated"],
                "agent_dual_lambda": ag["dual_lambda"],
                "agent_reaction_time_ms": ag["reaction_time_ms"],
            }
            for k, v in metrics.items():
                lines.append(f"{k} {v}")
        return "\n".join(lines) + "\n"

    def _start_prometheus_exporter(self) -> None:
        observer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/metrics":
                    body = observer._render_prometheus().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; version=0.0.4")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        class ReusableHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True

        self._http_server = ReusableHTTPServer(("0.0.0.0", self.prometheus_port), Handler)
        t = threading.Thread(target=self._http_server.serve_forever, daemon=True)
        t.start()
        self._threads.append(t)

    def sample(self) -> ObservationSnapshot:
        now = time.perf_counter()
        dt = max(0.05, now - self._prev_sample_mono)

        cur_u_cg = _read_cgroup_cpu_stat(self.u_cg)
        cur_e_cg = _read_cgroup_cpu_stat(self.e_cg)
        du_us = max(0, cur_u_cg.get("usage_usec", 0) - self._prev_u_cg.get("usage_usec", 0))
        de_us = max(0, cur_e_cg.get("usage_usec", 0) - self._prev_e_cg.get("usage_usec", 0))
        de_thr_us = max(
            0, cur_e_cg.get("throttled_usec", 0) - self._prev_e_cg.get("throttled_usec", 0)
        )
        u_psi = _read_cgroup_psi_avg10(self.u_cg)

        cur_u_udp = _read_udp_socket_drops(self.u_init_pid)
        cur_e_udp = _read_udp_socket_drops(self.e_init_pid)
        cur_u_net = _read_net_drops(self.urllc_port_if)
        cur_e_net = _read_net_drops(self.embb_port_if)

        # Measure telemetry CPU overhead (self + perf child)
        cur_self_ticks = _read_proc_cpu_ticks(os.getpid())
        cur_perf_ticks = _read_proc_cpu_ticks(self._perf_proc.pid) if self._perf_proc else 0
        dticks = max(0, cur_self_ticks - self._prev_self_ticks) + max(
            0, cur_perf_ticks - self._prev_perf_ticks
        )
        overhead_pct = round((dticks / self._clk_tck) / dt * 100.0, 2)

        with self._lock:
            perf = dict(self._perf_latest)
            lat = dict(self._lat_latest)

        lat_age_ms = round((now - lat["recv_mono"]) * 1000.0, 1) if lat["recv_mono"] > 0 else 9999.0
        # Avoid double-counting drops if no fresh UDP latency window arrived in this 200ms tick
        is_fresh_lat = lat["recv_mono"] > self._last_lat_recv_mono
        self._last_lat_recv_mono = max(self._last_lat_recv_mono, lat["recv_mono"])
        effective_drops = int(lat["drops"]) if is_fresh_lat else 0

        snap = ObservationSnapshot(
            t_s=round(now - self._t0, 3),
            urllc_p99_ms=round(lat["p99_ms"], 3),
            urllc_avg_ms=round(lat["avg_ms"], 3),
            urllc_jitter_ms=round(lat["jitter_ms"], 3),
            urllc_drops=effective_drops,
            urllc_latency_age_ms=lat_age_ms,
            urllc_cycles=perf["cycles"],
            urllc_instructions=perf["instructions"],
            urllc_ipc=perf["ipc"],
            urllc_cache_misses=perf["cache-misses"],
            urllc_ctx_switches=perf["context-switches"],
            urllc_cpu_pct=round((du_us / (dt * 1e6)) * 100.0, 2),
            embb_cpu_pct=round((de_us / (dt * 1e6)) * 100.0, 2),
            embb_throttled_pct=round((de_thr_us / (dt * 1e6)) * 100.0, 2),
            urllc_cpu_psi_avg10=round(u_psi, 2),
            urllc_udp_socket_drops_delta=max(0, cur_u_udp - self._prev_u_udp_drops),
            embb_udp_socket_drops_delta=max(0, cur_e_udp - self._prev_e_udp_drops),
            sran_urllc_drops_delta=max(0, cur_u_net - self._prev_u_net_drops),
            sran_embb_drops_delta=max(0, cur_e_net - self._prev_e_net_drops),
            telemetry_cpu_overhead_pct=overhead_pct,
        )

        self._prev_u_cg, self._prev_e_cg = cur_u_cg, cur_e_cg
        self._prev_u_udp_drops, self._prev_e_udp_drops = cur_u_udp, cur_e_udp
        self._prev_u_net_drops, self._prev_e_net_drops = cur_u_net, cur_e_net
        self._prev_sample_mono = now
        self._prev_self_ticks, self._prev_perf_ticks = cur_self_ticks, cur_perf_ticks

        with self._lock:
            self._latest_snapshot = snap
        return snap

    def snapshot_dict(self, snap: ObservationSnapshot) -> dict:
        return asdict(snap)
