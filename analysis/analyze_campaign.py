#!/usr/bin/env python3
"""Statistical analysis (95% CI, Welch t-test, Mann-Whitney U) & 300 DPI report figures."""

import argparse
import csv
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy import stats


STRATEGY_ORDER = ["best_effort", "static_reservation", "rule_based", "agentic"]
STRATEGY_LABELS = {
    "best_effort": "Best Effort",
    "static_reservation": "Static Reservation",
    "rule_based": "Rule-Based",
    "agentic": "Agentic (Ours)",
}
STRATEGY_COLORS = {
    "best_effort": "#d62728",
    "static_reservation": "#ff7f0e",
    "rule_based": "#1f77b4",
    "agentic": "#2ca02c",
}
STRATEGY_STYLES = {
    "best_effort": ":",
    "static_reservation": "--",
    "rule_based": "-.",
    "agentic": "-",
}


def mean_ci95(values: List[float]) -> Dict[str, float]:
    arr = np.asarray([v for v in values if v is not None and not np.isnan(v)], dtype=float)
    n = len(arr)
    if n == 0:
        return {"n": 0, "mean": 0.0, "std": 0.0, "ci95": 0.0, "median": 0.0, "p95": 0.0}
    mean = float(np.mean(arr))
    std = float(np.std(arr, ddof=1)) if n > 1 else 0.0
    if n > 1 and std > 0:
        se = float(stats.sem(arr))
        ci95 = se * float(stats.t.ppf(0.975, df=n - 1))
    else:
        ci95 = 0.0
    return {
        "n": int(n),
        "mean": round(mean, 4),
        "std": round(std, 4),
        "ci95": round(ci95, 4),
        "median": round(float(np.median(arr)), 4),
        "p95": round(float(np.percentile(arr, 95)), 4),
    }


def load_trials(input_dir: Path) -> List[dict]:
    trials = []
    for p in sorted(input_dir.glob("*.json")):
        if p.name == "statistical_report.json" or p.name.startswith("urllc_"):
            continue
        try:
            d = json.loads(p.read_text())
            if "strategy" in d and "urllc_phases" in d:
                trials.append(d)
        except Exception:
            continue
    return trials


def trial_metrics(d: dict) -> dict:
    b = d["urllc_phases"]["burst"]
    embb = d["embb_flood"]
    ag = d.get("agent_summary", {})
    hist = d.get("agent_history", [])
    ctx_vals = [h["obs"]["urllc_ctx_switches"] for h in hist if h.get("obs")]
    return {
        "tag": d["tag"],
        "strategy": d["strategy"],
        "burst_mbps": float(d.get("burst_volume_mbps", embb.get("target_mbps", 900.0))),
        "urllc_viol_pct": float(b["sla_violation_rate_pct"]),
        "urllc_p99_ms": float(b["p99_ms"]),
        "urllc_avg_ms": float(b["avg_ms"]),
        "urllc_jitter_ms": float(b["jitter_ms"]),
        "urllc_drops": float(b["drops"]),
        "embb_delivered_mbps": float(embb.get("dn_delivered_mbps", 0.0)),
        "embb_loss_pct": float(embb.get("throughput_loss_pct", 0.0)),
        "reaction_ms": float(ag.get("reaction_time_ms_avg", 0.0)),
        "restore_s": (
            float(ag["time_to_restore_compliance_s"])
            if ag.get("time_to_restore_compliance_s") is not None
            else np.nan
        ),
        "migrations": float(ag.get("migrations_triggered", 0.0)),
        "ctx_sw_avg": float(np.mean(ctx_vals)) if ctx_vals else 0.0,
        "tel_cpu_pct": float(ag.get("telemetry_cpu_overhead_pct_avg", 0.0)),
    }


def compute_aggregates(rows: List[dict], group_keys: Tuple[str, ...]) -> List[dict]:
    groups: Dict[tuple, List[dict]] = {}
    for r in rows:
        k = tuple(r[gk] for gk in group_keys)
        groups.setdefault(k, []).append(r)

    metric_cols = [
        "urllc_viol_pct",
        "urllc_p99_ms",
        "urllc_avg_ms",
        "urllc_jitter_ms",
        "urllc_drops",
        "embb_delivered_mbps",
        "embb_loss_pct",
        "reaction_ms",
        "restore_s",
        "migrations",
        "ctx_sw_avg",
        "tel_cpu_pct",
    ]
    out = []
    # Sort neatly by STRATEGY_ORDER then remaining keys
    def sort_key(k):
        s_idx = STRATEGY_ORDER.index(k[0]) if k[0] in STRATEGY_ORDER else 99
        return (s_idx, *k[1:])

    for k in sorted(groups.keys(), key=sort_key):
        sub = groups[k]
        rec: Dict[str, Any] = {gk: k[idx] for idx, gk in enumerate(group_keys)}
        rec["trials"] = len(sub)
        for mc in metric_cols:
            st = mean_ci95([x[mc] for x in sub])
            rec[f"{mc}_mean"] = st["mean"]
            rec[f"{mc}_std"] = st["std"]
            rec[f"{mc}_ci95"] = st["ci95"]
            rec[f"{mc}_median"] = st["median"]
        out.append(rec)
    return out


def compute_significance(rows: List[dict]) -> dict:
    by_strat: Dict[str, List[dict]] = {s: [r for r in rows if r["strategy"] == s] for s in STRATEGY_ORDER}
    comparisons = {}
    ag = by_strat.get("agentic", [])
    if not ag:
        return comparisons

    for base in ["best_effort", "static_reservation", "rule_based"]:
        bs = by_strat.get(base, [])
        if len(bs) < 2 or len(ag) < 2:
            continue
        comparisons[f"agentic_vs_{base}"] = {}
        for mc in ["urllc_viol_pct", "urllc_p99_ms", "embb_loss_pct", "urllc_drops", "restore_s"]:
            a_vals = [x[mc] for x in ag if not np.isnan(x[mc])]
            b_vals = [x[mc] for x in bs if not np.isnan(x[mc])]
            if len(a_vals) >= 2 and len(b_vals) >= 2:
                t_stat, t_p = stats.ttest_ind(a_vals, b_vals, equal_var=False)
                u_stat, u_p = stats.mannwhitneyu(a_vals, b_vals, alternative="two-sided")
                comparisons[f"agentic_vs_{base}"][mc] = {
                    "agentic_mean": round(float(np.mean(a_vals)), 4),
                    "baseline_mean": round(float(np.mean(b_vals)), 4),
                    "welch_t_p": float(t_p) if not np.isnan(t_p) else 1.0,
                    "mann_whitney_p": float(u_p),
                }
    return comparisons


def write_csv(path: Path, rows: List[dict]) -> None:
    if not rows:
        return
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def plot_fig1_cdf(trials: List[dict], out_path: Path, sla_ms: float) -> None:
    volumes = sorted({float(d.get("burst_volume_mbps", 900.0)) for d in trials})
    panels = [("All Burst Volumes", None)] + [(f"{int(v)} Mbps eMBB Burst", v) for v in volumes[:3]]

    fig, axes = plt.subplots(2, 2, figsize=(11.5, 8.2), dpi=300)
    axes_flat = axes.flatten()

    for idx, (title, vol_filter) in enumerate(panels):
        ax = axes_flat[idx]
        for strat in STRATEGY_ORDER:
            pooled = []
            for d in trials:
                if d["strategy"] != strat:
                    continue
                if vol_filter is not None and float(d.get("burst_volume_mbps", 900.0)) != vol_filter:
                    continue
                pooled.extend(d.get("burst_rtts_ms", []))
            if not pooled:
                continue
            arr = np.sort(np.asarray(pooled, dtype=float))
            cdf = np.arange(1, len(arr) + 1) / float(len(arr))
            # Downsample evenly for smooth crisp plotting if huge
            if len(arr) > 4000:
                step_idx = np.unique(np.linspace(0, len(arr) - 1, 4000, dtype=int))
                arr, cdf = arr[step_idx], cdf[step_idx]
            ax.plot(
                arr,
                cdf,
                label=STRATEGY_LABELS[strat],
                color=STRATEGY_COLORS[strat],
                linestyle=STRATEGY_STYLES[strat],
                linewidth=2.0,
            )

        ax.axvline(sla_ms, color="#222222", linestyle="--", linewidth=1.2, label=f"SLA ({sla_ms:.0f} ms)")
        ax.set_xscale("log")
        ax.set_xlim(0.5, 120.0)
        ax.set_ylim(0.0, 1.02)
        ax.set_title(title, fontsize=11, fontweight="bold")
        ax.set_xlabel("URLLC RTT Latency (ms, log scale)")
        ax.set_ylabel("Empirical CDF")
        ax.grid(True, which="both", linestyle=":", alpha=0.5)
        ax.legend(loc="lower right", fontsize=8.5, frameon=True)

    for j in range(len(panels), 4):
        axes_flat[j].axis("off")

    fig.suptitle("URLLC Latency CDF During eMBB Flood Bursts", fontsize=13, fontweight="bold", y=0.99)
    fig.tight_layout(rect=[0, 0, 1, 0.97])
    fig.savefig(out_path, dpi=300, bbox_inches="tight")
    plt.close(fig)


def plot_fig2_restoration_ci(strat_agg: List[dict], out_path: Path) -> None:
    agg_map = {r["strategy"]: r for r in strat_agg}
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.0, 4.5), dpi=300)

    # Panel A: Time to Restore Compliance (s)
    strats_a = [s for s in STRATEGY_ORDER if s in agg_map]
    means_a = [agg_map[s]["restore_s_mean"] for s in strats_a]
    cis_a = [agg_map[s]["restore_s_ci95"] for s in strats_a]
    colors_a = [STRATEGY_COLORS[s] for s in strats_a]
    labels_a = [STRATEGY_LABELS[s] for s in strats_a]

    bars1 = ax1.bar(labels_a, means_a, yerr=cis_a, capsize=5, color=colors_a, alpha=0.88, edgecolor="#222")
    ax1.set_title("(a) Time to Restore Compliance (95% CI)", fontsize=11, fontweight="bold")
    ax1.set_ylabel("Restoration Time (s)")
    ax1.grid(axis="y", linestyle=":", alpha=0.6)
    ax1.tick_params(axis="x", rotation=15)
    for bar, m, ci in zip(bars1, means_a, cis_a):
        ax1.text(bar.get_x() + bar.get_width() / 2, m + ci + 0.04, f"{m:.2f}±{ci:.2f}s", ha="center", va="bottom", fontsize=8.5)
    ax1.set_ylim(0, max([m + c for m, c in zip(means_a, cis_a)] + [1.0]) * 1.22)

    # Panel B: Mitigation Reaction Time (ms) for active strategies
    strats_b = [s for s in ["rule_based", "agentic"] if s in agg_map]
    means_b = [agg_map[s]["reaction_ms_mean"] for s in strats_b]
    cis_b = [agg_map[s]["reaction_ms_ci95"] for s in strats_b]
    colors_b = [STRATEGY_COLORS[s] for s in strats_b]
    labels_b = [STRATEGY_LABELS[s] for s in strats_b]

    bars2 = ax2.bar(labels_b, means_b, yerr=cis_b, capsize=5, color=colors_b, alpha=0.88, edgecolor="#222", width=0.5)
    ax2.set_title("(b) Closed-Loop Reaction Time (95% CI)", fontsize=11, fontweight="bold")
    ax2.set_ylabel("Reaction Time per Decision (ms)")
    ax2.grid(axis="y", linestyle=":", alpha=0.6)
    for bar, m, ci in zip(bars2, means_b, cis_b):
        ax2.text(bar.get_x() + bar.get_width() / 2, m + ci + 0.5, f"{m:.1f}±{ci:.1f} ms", ha="center", va="bottom", fontsize=9)
    ax2.set_ylim(0, max([m + c for m, c in zip(means_b, cis_b)] + [10.0]) * 1.25)

    fig.tight_layout()
    fig.savefig(out_path, dpi=300, bbox_inches="tight")
    plt.close(fig)


def plot_fig3_tradeoff(vol_agg: List[dict], out_path: Path) -> None:
    fig, ax = plt.subplots(figsize=(8.6, 5.6), dpi=300)
    markers = {500.0: "o", 700.0: "s", 900.0: "^"}

    label_offsets = {
        "best_effort": (-28, 6),
        "static_reservation": (7, -10),
        "rule_based": (6, -12),
        "agentic": (6, 6),
    }

    for strat in STRATEGY_ORDER:
        sub = sorted([r for r in vol_agg if r["strategy"] == strat], key=lambda x: x["burst_mbps"])
        if not sub:
            continue
        xs = [r["embb_loss_pct_mean"] for r in sub]
        ys = [r["urllc_viol_pct_mean"] for r in sub]

        ax.plot(
            xs, ys,
            color=STRATEGY_COLORS[strat],
            linestyle=STRATEGY_STYLES[strat],
            linewidth=1.8,
            alpha=0.8,
            label=STRATEGY_LABELS[strat],
        )
        for r in sub:
            vol = float(r["burst_mbps"])
            ax.errorbar(
                r["embb_loss_pct_mean"],
                r["urllc_viol_pct_mean"],
                xerr=r["embb_loss_pct_ci95"],
                yerr=r["urllc_viol_pct_ci95"],
                fmt=markers.get(vol, "o"),
                color=STRATEGY_COLORS[strat],
                capsize=3,
                markersize=7.5,
            )
            ax.annotate(
                f"{int(vol)}M",
                (r["embb_loss_pct_mean"], r["urllc_viol_pct_mean"]),
                textcoords="offset points",
                xytext=label_offsets.get(strat, (6, 4)),
                fontsize=7.8,
                fontweight="bold" if strat == "agentic" else "normal",
                color=STRATEGY_COLORS[strat],
            )

    ax.axhline(2.0, color="#555", linestyle=":", linewidth=1.0)
    ax.text(2.5, 0.3, "Low URLLC Violation Zone (<2%)", fontsize=8.5, color="#444")
    ax.set_xlim(-6.5, 80.0)
    ax.set_title("Pareto Trade-off: URLLC SLA Violation Rate vs eMBB Throughput Loss (95% CI)", fontsize=11.5, fontweight="bold")
    ax.set_xlabel("eMBB Throughput Loss (%)  [Lower is better]")
    ax.set_ylabel("URLLC Latency Violation Rate (%)  [Lower is better]")
    ax.grid(True, linestyle=":", alpha=0.5)
    ax.legend(loc="upper right", frameon=True)
    fig.tight_layout()
    fig.savefig(out_path, dpi=300, bbox_inches="tight")
    plt.close(fig)


def plot_fig4_timeline(trials: List[dict], out_path: Path, sla_ms: float) -> None:
    # Pick representative 900M trials (median violation rate within 900M)
    reps = {}
    for strat in ["best_effort", "rule_based", "agentic"]:
        cand = [d for d in trials if d["strategy"] == strat and float(d.get("burst_volume_mbps", 900.0)) == 900.0]
        if not cand:
            cand = [d for d in trials if d["strategy"] == strat]
        if cand:
            cand.sort(key=lambda x: x["urllc_phases"]["burst"]["sla_violation_rate_pct"])
            reps[strat] = cand[len(cand) // 2]

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(10.5, 6.8), dpi=300, sharex=True)

    for strat, d in reps.items():
        ws = d.get("urllc_windows_200ms", [])
        ts = [w["t_s"] for w in ws]
        p99s = [w["p99_ms"] for w in ws]
        ax1.plot(
            ts, p99s,
            label=STRATEGY_LABELS[strat],
            color=STRATEGY_COLORS[strat],
            linestyle=STRATEGY_STYLES[strat],
            linewidth=1.8,
        )

    ax1.axhline(sla_ms, color="#222", linestyle="--", linewidth=1.1, label=f"SLA ({sla_ms:.0f} ms)")
    ax1.axvspan(3.0, 13.0, color="#ffe0b2", alpha=0.25, label="900 Mbps eMBB Burst")
    ax1.set_yscale("log")
    ax1.set_ylim(0.5, 300.0)
    ax1.set_ylabel("URLLC 200 ms P99 Latency (ms, log)")
    ax1.set_title("Representative 900 Mbps Burst Timeline (200 ms Control Loop)", fontsize=12, fontweight="bold")
    ax1.grid(True, which="both", linestyle=":", alpha=0.5)
    ax1.legend(loc="upper right", ncol=2, fontsize=8.5)

    # Bottom panel: Agentic actuation trace
    if "agentic" in reps and reps["agentic"].get("agent_history"):
        hist = reps["agentic"]["agent_history"]
        t_h = [h["obs"]["t_s"] for h in hist]
        tc_rates = [h["action"]["embb_tc_rate_mbps"] if h["action"] else 950.0 for h in hist]
        cpu_q = [h["action"]["embb_cpu_quota"] * 100.0 if h["action"] else 100.0 for h in hist]
        mig_ts = [h["obs"]["t_s"] for h in hist if h["action"] and h["action"].get("reason") == "migrate_urllc_upf_and_throttle"]

        l1 = ax2.plot(t_h, tc_rates, color="#1f77b4", linewidth=2.0, label="eMBB tc HFSC Limit (Mbps)")
        ax2.set_ylabel("tc Rate Limit (Mbps)", color="#1f77b4")
        ax2.set_ylim(0, 1050)
        ax2.axvspan(3.0, 13.0, color="#ffe0b2", alpha=0.25)
        ax2.grid(True, linestyle=":", alpha=0.5)

        ax2_r = ax2.twinx()
        l2 = ax2_r.plot(t_h, cpu_q, color="#2ca02c", linestyle="--", linewidth=1.8, label="eMBB cgroup cpu.max (%)")
        ax2_r.set_ylabel("cgroup v2 CPU Quota (%)", color="#2ca02c")
        ax2_r.set_ylim(0, 110)

        lines = l1 + l2
        for mt in mig_ts[:1]:
            lm = ax2.axvline(mt, color="#9467bd", linestyle="-.", linewidth=1.6, label=f"UPF Migration (t={mt:.1f}s)")
            lines.append(lm)
        labels = [l.get_label() for l in lines]
        ax2.legend(lines, labels, loc="lower right", fontsize=8.5, frameon=True)

    ax2.set_xlabel("Time (s)")
    fig.tight_layout()
    fig.savefig(out_path, dpi=300, bbox_inches="tight")
    plt.close(fig)


def plot_fig5_overhead_and_drops(strat_agg: List[dict], out_path: Path) -> None:
    agg_map = {r["strategy"]: r for r in strat_agg}
    strats = [s for s in STRATEGY_ORDER if s in agg_map]
    labels = [STRATEGY_LABELS[s] for s in strats]
    colors = [STRATEGY_COLORS[s] for s in strats]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.2, 4.5), dpi=300)

    # Panel A: Telemetry CPU Overhead
    ov_m = [agg_map[s]["tel_cpu_pct_mean"] for s in strats]
    ov_c = [agg_map[s]["tel_cpu_pct_ci95"] for s in strats]
    b1 = ax1.bar(labels, ov_m, yerr=ov_c, capsize=5, color=colors, alpha=0.88, edgecolor="#222")
    ax1.set_title("(a) Telemetry CPU Overhead (95% CI)", fontsize=11, fontweight="bold")
    ax1.set_ylabel("Observer + perf CPU Usage (% of 1 core)")
    ax1.grid(axis="y", linestyle=":", alpha=0.6)
    ax1.tick_params(axis="x", rotation=15)
    for bar, m, ci in zip(b1, ov_m, ov_c):
        ax1.text(bar.get_x() + bar.get_width() / 2, m + ci + 0.05, f"{m:.2f}%", ha="center", va="bottom", fontsize=8.5)
    ax1.set_ylim(0, max([m + c for m, c in zip(ov_m, ov_c)] + [3.0]) * 1.25)

    # Panel B: URLLC Burst Drops + Context Switch annotation
    dr_m = [agg_map[s]["urllc_drops_mean"] for s in strats]
    dr_c = [agg_map[s]["urllc_drops_ci95"] for s in strats]
    b2 = ax2.bar(labels, dr_m, yerr=dr_c, capsize=5, color=colors, alpha=0.88, edgecolor="#222")
    ax2.set_title("(b) URLLC Packet Drops During Burst (95% CI)", fontsize=11, fontweight="bold")
    ax2.set_ylabel("Dropped Packets (out of 1000)")
    ax2.grid(axis="y", linestyle=":", alpha=0.6)
    ax2.tick_params(axis="x", rotation=15)
    for bar, s, m, ci in zip(b2, strats, dr_m, dr_c):
        ctx = agg_map[s]["ctx_sw_avg_mean"]
        ax2.text(
            bar.get_x() + bar.get_width() / 2,
            m + ci + 0.5,
            f"{m:.1f}±{ci:.1f}\n(ctx:{ctx:.0f})",
            ha="center",
            va="bottom",
            fontsize=8,
        )
    ax2.set_ylim(0, max([m + c for m, c in zip(dr_m, dr_c)] + [5.0]) * 1.28)

    fig.tight_layout()
    fig.savefig(out_path, dpi=300, bbox_inches="tight")
    plt.close(fig)


def analyze_campaign(input_dir: Path, fig_dir: Path) -> dict:
    trials = load_trials(input_dir)
    if not trials:
        raise RuntimeError(f"No valid trial JSONs found in {input_dir}")

    rows = [trial_metrics(d) for d in trials]
    strat_agg = compute_aggregates(rows, ("strategy",))
    vol_agg = compute_aggregates(rows, ("strategy", "burst_mbps"))
    sig = compute_significance(rows)

    write_csv(input_dir / "summary_by_strategy.csv", strat_agg)
    write_csv(input_dir / "summary_by_volume.csv", vol_agg)

    report = {
        "total_trials": len(trials),
        "by_strategy": strat_agg,
        "by_volume": vol_agg,
        "significance_tests": sig,
    }
    (input_dir / "statistical_report.json").write_text(json.dumps(report, indent=2))

    fig_dir.mkdir(parents=True, exist_ok=True)
    sla_ms = float(trials[0].get("sla_ms", 5.0))
    plot_fig1_cdf(trials, fig_dir / "fig1_latency_cdf_burst.png", sla_ms)
    plot_fig2_restoration_ci(strat_agg, fig_dir / "fig2_restoration_ci.png")
    plot_fig3_tradeoff(vol_agg, fig_dir / "fig3_tradeoff_urllc_vs_embb.png")
    plot_fig4_timeline(trials, fig_dir / "fig4_burst_timeline_case_study.png", sla_ms)
    plot_fig5_overhead_and_drops(strat_agg, fig_dir / "fig5_telemetry_overhead_and_drops.png")
    return report


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Analyze 5G Slice Isolation campaign results")
    parser.add_argument("--input-dir", default=str(root / "results" / "campaign"))
    parser.add_argument("--fig-dir", default=str(root / "results" / "figures"))
    args = parser.parse_args()

    rep = analyze_campaign(Path(args.input_dir), Path(args.fig_dir))
    print(f"[OK] Analyzed {rep['total_trials']} trials.")
    for r in rep["by_strategy"]:
        print(
            f"  {r['strategy']:18s} (n={r['trials']:2d}) | "
            f"viol={r['urllc_viol_pct_mean']:5.2f}±{r['urllc_viol_pct_ci95']:4.2f}% | "
            f"p99={r['urllc_p99_ms_mean']:6.2f}±{r['urllc_p99_ms_ci95']:5.2f}ms | "
            f"eMBB_loss={r['embb_loss_pct_mean']:5.2f}±{r['embb_loss_pct_ci95']:4.2f}% | "
            f"restore={r['restore_s_mean']:4.2f}±{r['restore_s_ci95']:4.2f}s | "
            f"tel_cpu={r['tel_cpu_pct_mean']:4.2f}%"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
