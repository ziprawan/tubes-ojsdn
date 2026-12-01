#!/usr/bin/env python3
"""Precision 100 pkt/s URLLC UDP latency/jitter/drop probe (server & client).

Server runs on dn-urllc (10.60.1.10:9000) and echoes packets immediately.
Client runs on VM (bound to URLLC uesimtun IP), sends paced UDP probes,
and outputs per-packet stats + 200 ms windowed P99 latency timeseries.
"""

import argparse
import json
import math
import socket
import struct
import sys
import threading
import time
from typing import Dict, List


PKT_FMT = "!IQ"  # seq (uint32), send_ts_ns (uint64)
PKT_HDR_LEN = struct.calcsize(PKT_FMT)


def run_server(bind_ip: str, port: int) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
    sock.bind((bind_ip, port))
    print(f"[urllc_probe] UDP echo server listening on {bind_ip}:{port}", flush=True)
    while True:
        data, addr = sock.recvfrom(2048)
        sock.sendto(data, addr)


def percentile(sorted_vals: List[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def summarize_rtts(rtts: List[float], sent: int, sla_ms: float) -> Dict[str, float]:
    recv = len(rtts)
    drops = max(0, sent - recv)
    drop_pct = (drops / sent * 100.0) if sent > 0 else 0.0
    if not rtts:
        return {
            "sent": sent,
            "received": 0,
            "drops": drops,
            "drop_pct": drop_pct,
            "min_ms": 0.0,
            "avg_ms": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "max_ms": 0.0,
            "jitter_ms": 0.0,
            "sla_violations": sent,
            "sla_violation_rate_pct": 100.0,
        }
    s = sorted(rtts)
    diffs = [abs(rtts[i] - rtts[i - 1]) for i in range(1, len(rtts))]
    jitter = sum(diffs) / len(diffs) if diffs else 0.0
    violations = sum(1 for x in rtts if x > sla_ms) + drops
    return {
        "sent": sent,
        "received": recv,
        "drops": drops,
        "drop_pct": round(drop_pct, 3),
        "min_ms": round(s[0], 3),
        "avg_ms": round(sum(rtts) / recv, 3),
        "p50_ms": round(percentile(s, 50), 3),
        "p95_ms": round(percentile(s, 95), 3),
        "p99_ms": round(percentile(s, 99), 3),
        "max_ms": round(s[-1], 3),
        "jitter_ms": round(jitter, 3),
        "sla_violations": violations,
        "sla_violation_rate_pct": round(violations / sent * 100.0, 3) if sent > 0 else 0.0,
    }


def run_client(
    server_ip: str,
    port: int,
    bind_ip: str,
    rate_pps: float,
    duration_s: float,
    payload_bytes: int,
    sla_ms: float,
    burst_start_s: float,
    burst_end_s: float,
    out_path: str,
    telemetry_host: str = "",
    telemetry_port: int = 9105,
) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
    if bind_ip:
        sock.bind((bind_ip, 0))
    sock.settimeout(0.05)

    tel_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if telemetry_host else None
    win_pkts = max(1, int(round(rate_pps * 0.2)))

    pad = b"U" * max(0, payload_bytes - PKT_HDR_LEN)
    total_pkts = int(round(rate_pps * duration_s))
    interval_s = 1.0 / rate_pps

    sent_rel_s: Dict[int, float] = {}
    recv_rtts: Dict[int, float] = {}
    stop_recv = threading.Event()

    def receiver() -> None:
        while not stop_recv.is_set():
            try:
                data, _ = sock.recvfrom(2048)
                now_ns = time.perf_counter_ns()
                if len(data) >= PKT_HDR_LEN:
                    seq, send_ns = struct.unpack(PKT_FMT, data[:PKT_HDR_LEN])
                    recv_rtts[seq] = (now_ns - send_ns) / 1e6
            except socket.timeout:
                continue
            except OSError:
                break

    t_recv = threading.Thread(target=receiver, daemon=True)
    t_recv.start()

    t0_wall = time.time()
    t0_mono = time.perf_counter()

    for seq in range(total_pkts):
        target = t0_mono + seq * interval_s
        now = time.perf_counter()
        if target > now:
            time.sleep(target - now)
        send_ns = time.perf_counter_ns()
        sent_rel_s[seq] = (time.perf_counter() - t0_mono)
        pkt = struct.pack(PKT_FMT, seq, send_ns) + pad
        sock.sendto(pkt, (server_ip, port))

        # Push out-of-band 200 ms live latency summary to Host 1 Observer
        # Evaluate the window that finished 1 window ago (or slightly lagged by 3 pkts = 30 ms)
        # so in-flight responses have arrived before counting drops.
        if tel_sock is not None and seq >= win_pkts + 3 and (seq - 3) % win_pkts == 0:
            w_end = seq - 3
            w_start = w_end - win_pkts
            w_rtts = [recv_rtts[s] for s in range(w_start, w_end) if s in recv_rtts]
            ws = summarize_rtts(w_rtts, win_pkts, sla_ms)
            payload = json.dumps(
                {
                    "t_s": round(sent_rel_s[w_end], 2),
                    "sent": ws["sent"],
                    "received": ws["received"],
                    "drops": ws["drops"],
                    "avg_ms": ws["avg_ms"],
                    "p99_ms": ws["p99_ms"],
                    "max_ms": ws["max_ms"],
                    "jitter_ms": ws["jitter_ms"],
                }
            ).encode("utf-8")
            try:
                tel_sock.sendto(payload, (telemetry_host, telemetry_port))
            except OSError:
                pass

    # Drain late responses
    time.sleep(0.3)
    stop_recv.set()
    t_recv.join(timeout=1.0)
    sock.close()
    if tel_sock is not None:
        tel_sock.close()

    # Build phase breakdowns & 200 ms windows
    phases = {"pre_burst": [], "burst": [], "post_burst": []}
    phase_sent = {"pre_burst": 0, "burst": 0, "post_burst": 0}
    windows: Dict[int, Dict[str, list]] = {}

    for seq in range(total_pkts):
        rel = sent_rel_s[seq]
        if rel < burst_start_s:
            ph = "pre_burst"
        elif rel < burst_end_s:
            ph = "burst"
        else:
            ph = "post_burst"
        phase_sent[ph] += 1

        w_idx = int(rel / 0.2)
        if w_idx not in windows:
            windows[w_idx] = {"sent": 0, "rtts": []}
        windows[w_idx]["sent"] += 1

        if seq in recv_rtts:
            rtt = recv_rtts[seq]
            phases[ph].append(rtt)
            windows[w_idx]["rtts"].append(rtt)

    all_rtts = [recv_rtts[s] for s in range(total_pkts) if s in recv_rtts]

    window_series = []
    for w_idx in sorted(windows.keys()):
        w = windows[w_idx]
        ws = summarize_rtts(w["rtts"], w["sent"], sla_ms)
        window_series.append(
            {
                "t_s": round(w_idx * 0.2, 2),
                "sent": ws["sent"],
                "drops": ws["drops"],
                "avg_ms": ws["avg_ms"],
                "p99_ms": ws["p99_ms"],
                "max_ms": ws["max_ms"],
                "jitter_ms": ws["jitter_ms"],
            }
        )

    result = {
        "start_wall_ts": t0_wall,
        "rate_pps": rate_pps,
        "duration_s": duration_s,
        "sla_ms": sla_ms,
        "burst_window_s": [burst_start_s, burst_end_s],
        "overall": summarize_rtts(all_rtts, total_pkts, sla_ms),
        "phases": {
            ph: summarize_rtts(phases[ph], phase_sent[ph], sla_ms)
            for ph in ["pre_burst", "burst", "post_burst"]
        },
        "burst_rtts_ms": [round(x, 3) for x in phases["burst"]],
        "windows_200ms": window_series,
    }

    if out_path:
        with open(out_path, "w") as f:
            json.dump(result, f, indent=2)
    print(json.dumps(result["phases"], indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="URLLC 100 pkt/s UDP Latency Probe")
    parser.add_argument("--mode", choices=["server", "client"], required=True)
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--server", default="10.60.1.10")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--rate", type=float, default=100.0)
    parser.add_argument("--duration", type=float, default=25.0)
    parser.add_argument("--payload", type=int, default=64)
    parser.add_argument("--sla-ms", type=float, default=3.0)
    parser.add_argument("--burst-start", type=float, default=5.0)
    parser.add_argument("--burst-end", type=float, default=20.0)
    parser.add_argument("--out", default="")
    parser.add_argument("--telemetry-host", default="", help="Out-of-band Host 1 Observer IP (e.g. 192.168.122.1)")
    parser.add_argument("--telemetry-port", type=int, default=9105)
    args = parser.parse_args()

    if args.mode == "server":
        run_server(args.bind, args.port)
    else:
        run_client(
            server_ip=args.server,
            port=args.port,
            bind_ip=args.bind,
            rate_pps=args.rate,
            duration_s=args.duration,
            payload_bytes=args.payload,
            sla_ms=args.sla_ms,
            burst_start_s=args.burst_start,
            burst_end_s=args.burst_end,
            out_path=args.out,
            telemetry_host=args.telemetry_host,
            telemetry_port=args.telemetry_port,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
