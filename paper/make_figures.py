"""Build the paper figures from eval_results/comparison/*.json.

    python3 paper/make_figures.py          # writes paper/fig_*.png and .pdf
"""
from __future__ import annotations

import json
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.colors import LinearSegmentedColormap  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, "eval_results", "comparison")
OUT = os.path.dirname(os.path.abspath(__file__))

SURFACE = "#ffffff"
TEXT = "#191919"
TEXT_2 = "#666666"
GRID = "#e6e6e6"
STANDARD = "#257de0"  # categorical slot 1
HARD = "#f47230"      # categorical slot 2
SEQ = ["#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]

LABELS = {
    "midnight_ghost": "Midnight Ghost (ours)",
    "trace_pagerank": "Trace PageRank",
    "span_latency": "Span latency",
    "error_origin": "Error origin",
    "robust_z": "Robust z (BARO-style)",
    "rcaeval_baro": "BARO",
    "rcaeval_nsigma": "N-Sigma",
    "first_anomaly": "First anomaly",
    "deploy_first": "Deploy-first",
    "rcaeval_pc_pagerank": "PC-PageRank",
    "rcaeval_e_diagnosis": "ε-Diagnosis",
    "rcaeval_circa": "CIRCA",
    "error_count": "Error count",
}
DECOYS = [("quiet_latency", "Quiet\nlatency"), ("memory_creep", "Memory\ncreep"),
          ("innocent_deploy", "Innocent\ndeploy"), ("offpath_latency", "Off-path\nlatency")]

plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "font.size": 9,
    "text.color": TEXT,
    "axes.labelcolor": TEXT_2,
    "xtick.color": TEXT_2,
    "ytick.color": TEXT,
    "axes.edgecolor": GRID,
    "figure.facecolor": SURFACE,
    "axes.facecolor": SURFACE,
})


def load(tag: str) -> dict:
    with open(os.path.join(RES, f"{tag}.json")) as f:
        return json.load(f)["aggregate"]


def ac1(agg: dict, m: str) -> float:
    return agg[m]["all"]["ac1"]["mean"] * 100


def save(fig, name: str) -> None:
    for ext in ("png", "pdf"):
        fig.savefig(os.path.join(OUT, f"{name}.{ext}"), dpi=200, bbox_inches="tight")
    plt.close(fig)


def fig_dumbbell() -> None:
    std = load("seeds10_jitter0.0")
    hard = load("seeds10_jitter0.0_hard")
    methods = sorted(LABELS, key=lambda m: ac1(std, m))  # best ends at top
    rand = std["random"]["all"]["ac1"]["mean"] * 100

    fig, ax = plt.subplots(figsize=(6.4, 4.6))
    ax.axvline(rand, color=TEXT_2, lw=1, ls=(0, (3, 3)), zorder=1)
    ax.text(rand + 0.8, len(methods) - 0.35, "random", color=TEXT_2, fontsize=8, va="bottom")
    for y, m in enumerate(methods):
        a, b = ac1(std, m), ac1(hard, m)
        ax.plot([a, b], [y, y], color="#c8c8c8", lw=2, zorder=2, solid_capstyle="round")
        ax.scatter([a], [y], s=46, color=STANDARD, edgecolor=SURFACE, linewidth=2, zorder=3)
        ax.scatter([b], [y], s=46, color=HARD, edgecolor=SURFACE, linewidth=2, zorder=3)
        if abs(a - b) >= 10:  # label only the large drops
            ax.text(max(a, b) + 2.2, y, f"{b - a:+.0f}", ha="left", va="center",
                    fontsize=8, color=TEXT)
    ax.set_yticks(range(len(methods)), [LABELS[m] for m in methods])
    ax.set_xlim(0, 100)
    ax.set_xlabel("Top-1 accuracy (%), mean over 10 seeds")
    ax.grid(axis="x", color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.tick_params(axis="y", length=0)
    handles = [plt.Line2D([], [], marker="o", ls="", color=STANDARD, markersize=7, label="Standard"),
               plt.Line2D([], [], marker="o", ls="", color=HARD, markersize=7, label="Hard decoys")]
    ax.legend(handles=handles, loc="lower right", frameon=False, fontsize=8)
    save(fig, "fig_standard_vs_hard")


def fig_ablation() -> None:
    std = load("seeds10_jitter0.0")
    hard = load("seeds10_jitter0.0_hard")
    abl = {d: load(f"seeds5_jitter0.0_hard-{d}") for d, _ in DECOYS}
    methods = sorted(LABELS, key=lambda m: -ac1(std, m))
    cols = [("None", std)] + [(lab, abl[d]) for d, lab in DECOYS] + [("All four", hard)]
    data = [[ac1(agg, m) for _, agg in cols] for m in methods]

    cmap = LinearSegmentedColormap.from_list("seq_blue", SEQ)
    fig, ax = plt.subplots(figsize=(6.4, 5.0))
    im = ax.imshow(data, cmap=cmap, vmin=0, vmax=100, aspect="auto")
    for i, row in enumerate(data):
        for j, v in enumerate(row):
            ax.text(j, i, f"{v:.0f}", ha="center", va="center", fontsize=8,
                    color="#ffffff" if v >= 55 else TEXT)
    ax.set_xticks(range(len(cols)), [c for c, _ in cols], fontsize=8)
    ax.set_yticks(range(len(methods)), [LABELS[m] for m in methods])
    ax.xaxis.tick_top()
    ax.tick_params(length=0)
    for s in ax.spines.values():
        s.set_visible(False)
    # 2px-style surface gaps between cells
    ax.set_xticks([x - 0.5 for x in range(1, len(cols))], minor=True)
    ax.set_yticks([y - 0.5 for y in range(1, len(methods))], minor=True)
    ax.grid(which="minor", color=SURFACE, lw=2)
    ax.tick_params(which="minor", length=0)
    cb = fig.colorbar(im, ax=ax, fraction=0.035, pad=0.02)
    cb.set_label("Top-1 accuracy (%)", color=TEXT_2)
    cb.outline.set_visible(False)
    cb.ax.tick_params(colors=TEXT_2, length=0)
    save(fig, "fig_decoy_ablation")


if __name__ == "__main__":
    fig_dumbbell()
    fig_ablation()
    print("wrote", ", ".join(sorted(f for f in os.listdir(OUT) if f.startswith("fig_"))))
