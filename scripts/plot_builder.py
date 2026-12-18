#!/usr/bin/env python3
"""Stage 3: Publication-grade scientific chart builder with anti-distortion guardrails & image verification.

Supported chart types:
- group_compare : Boxplot + jittered raw points + per-group n labels + test subtitle
- corr_heatmap  : Annotated Spearman or Pearson correlation matrix heatmap
- scatter_reg   : Scatter + OLS fit + 95% CI band + residual panel (2-panel figure)
- dist_grid     : Multi-variable distribution histograms with mean/median annotations
- audit_flow    : Cleaning pipeline row-retention bar chart (strictly zero-based y-axis!)

Every generated PNG is mechanically verified (exists, non-empty, valid dimensions, non-blank pixels)
and registered in figures_manifest.json with source data SHA-256 and linked metric IDs.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import matplotlib

matplotlib.use("Agg")  # Always headless-safe in Linux/Harbor containers
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _common import (  # noqa: E402
    SCHEMA_VERSION,
    ensure_dir,
    read_json,
    sanitize_identifier,
    sha256_file,
    utc_now_iso,
    write_json,
)

# Colorblind-safe Okabe-Ito palette
PALETTE = ["#0072B2", "#E69F00", "#009E73", "#D55E00", "#CC79A7", "#56B4E9", "#F0E442", "#000000"]


def boxplot_compat(ax: Any, data: List[Any], tick_labels: List[str], **kwargs: Any) -> Any:
    """Matplotlib 3.7..3.11+ compatible boxplot tick labels."""
    try:
        return ax.boxplot(data, tick_labels=tick_labels, **kwargs)
    except TypeError:
        return ax.boxplot(data, labels=tick_labels, **kwargs)


def verify_png(path: Path) -> Dict[str, Any]:
    """Verify rendered PNG is readable, non-empty, and visually non-blank."""
    if not path.exists():
        return {"valid": False, "error": "PNG file missing"}
    size = path.stat().st_size
    if size < 512:
        return {"valid": False, "size_bytes": size, "error": "PNG file suspiciously small (<512 bytes)"}
    try:
        img = plt.imread(str(path))
        h, w = int(img.shape[0]), int(img.shape[1])
        std_val = float(np.std(img[..., :3]))
        non_blank = std_val > 1e-3
        return {
            "valid": bool(h >= 100 and w >= 100 and non_blank),
            "size_bytes": size,
            "sha256": sha256_file(path),
            "width_px": w,
            "height_px": h,
            "rgb_std": round(std_val, 5),
            "non_blank": non_blank,
        }
    except Exception as exc:
        return {"valid": False, "size_bytes": size, "error": str(exc)}


def apply_style() -> None:
    plt.rcParams.update(
        {
            "figure.facecolor": "white",
            "axes.facecolor": "white",
            "axes.edgecolor": "#333333",
            "axes.grid": True,
            "grid.alpha": 0.25,
            "grid.linestyle": "--",
            "font.size": 10,
            "axes.titlesize": 11.5,
            "axes.labelsize": 10,
        }
    )


def plot_group_compare(
    df: pd.DataFrame,
    group_col: str,
    y_col: str,
    out_png: Path,
    stats_data: Optional[Dict[str, Any]],
    data_sha: str,
    title: Optional[str],
    y_unit: Optional[str],
) -> Dict[str, Any]:
    sub = df[[group_col, y_col]].copy()
    sub[y_col] = pd.to_numeric(sub[y_col], errors="coerce")
    sub = sub.dropna(subset=[group_col, y_col])
    groups = sorted(sub[group_col].astype(str).unique().tolist())
    data = [sub.loc[sub[group_col].astype(str) == g, y_col].to_numpy(dtype=float) for g in groups]

    fig, ax = plt.subplots(figsize=(max(6.2, 1.5 * len(groups) + 2.0), 4.8))
    labels = [f"{g}\n(n={len(arr)})" for g, arr in zip(groups, data)]
    bp = boxplot_compat(ax, data, labels, widths=0.5, patch_artist=True, showfliers=False, medianprops={"color": "#111111", "linewidth": 1.8})
    for patch, color in zip(bp["boxes"], PALETTE * 4):
        patch.set_facecolor(color)
        patch.set_alpha(0.35)

    rng = np.random.default_rng(42)  # Deterministic jitter!
    for i, (arr, color) in enumerate(zip(data, PALETTE * 4), start=1):
        jitter = rng.uniform(-0.14, 0.14, size=len(arr))
        ax.scatter(np.full(len(arr), i) + jitter, arr, s=20, alpha=0.72, color=color, edgecolors="white", linewidths=0.4, zorder=3)

    subtitle = "Boxplot (median & IQR) + raw observations"
    linked_metrics: List[str] = []
    if stats_data and isinstance(stats_data.get("group_comparisons"), dict) and y_col in stats_data["group_comparisons"]:
        gc = stats_data["group_comparisons"][y_col]
        if gc.get("status") == "ok":
            tst = gc["tests"]
            p_val = tst.get("primary_p_value")
            p_txt = f"{p_val:.3e}" if (isinstance(p_val, (int, float)) and p_val < 0.001) else (f"{p_val:.4f}" if isinstance(p_val, (int, float)) else "N/A")
            subtitle = f"Primary test: {tst.get('primary_test')} (stat={tst.get('primary_statistic')}, p={p_txt}) | Box=IQR, line=median"
            gid, tid = sanitize_identifier(group_col), sanitize_identifier(y_col)
            linked_metrics.extend([f"group.{tid}.by.{gid}.primary_test", f"group.{tid}.by.{gid}.primary_p"])

    ax.set_title(title or f"{y_col} by {group_col}", fontweight="bold", pad=18)
    ax.text(0.5, 1.015, subtitle, transform=ax.transAxes, ha="center", va="bottom", fontsize=8.5, color="#444444")
    ax.set_xlabel(group_col)
    ax.set_ylabel(f"{y_col} ({y_unit})" if y_unit else y_col)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    fig.text(0.99, 0.01, f"n_total={len(sub)} | data_sha256={data_sha[:12]}", ha="right", va="bottom", fontsize=7.5, color="#666666")
    fig.tight_layout(rect=[0, 0.03, 1, 0.97])
    fig.savefig(out_png, dpi=200, bbox_inches="tight")
    plt.close(fig)

    return {
        "chart_type": "group_compare",
        "columns": {"group": group_col, "y": y_col},
        "n_plotted": int(len(sub)),
        "error_representation": "Boxplot (Q1-Q3 IQR box, 1.5*IQR whiskers, median line) + deterministic jittered raw data points",
        "linked_metrics": linked_metrics,
    }


def plot_corr_heatmap(df: pd.DataFrame, cols: Optional[List[str]], method: str, out_png: Path, data_sha: str, title: Optional[str]) -> Dict[str, Any]:
    num_cols = cols or [c for c in df.columns if not str(c).startswith("_") and pd.api.types.is_numeric_dtype(df[c])]
    sub = df[num_cols].apply(pd.to_numeric, errors="coerce")
    corr = sub.corr(method=method)
    m = len(num_cols)
    fig_size = max(5.5, min(14.0, 0.72 * m + 2.4))
    fig, ax = plt.subplots(figsize=(fig_size, fig_size * 0.88))
    im = ax.imshow(corr.values, cmap="RdBu_r", vmin=-1.0, vmax=1.0, aspect="auto")
    cbar = fig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
    cbar.set_label(f"{method.capitalize()} correlation")

    ax.set_xticks(range(m))
    ax.set_yticks(range(m))
    ax.set_xticklabels(num_cols, rotation=40, ha="right", fontsize=8.5)
    ax.set_yticklabels(num_cols, fontsize=8.5)
    ax.grid(False)

    for i in range(m):
        for j in range(m):
            val = corr.values[i, j]
            if not math.isnan(val):
                txt_color = "white" if abs(val) > 0.58 else "#111111"
                ax.text(j, i, f"{val:.2f}", ha="center", va="center", color=txt_color, fontsize=7.5 if m > 8 else 8.5)

    ax.set_title(title or f"{method.capitalize()} Correlation Matrix (n={len(sub)})", fontweight="bold", pad=12)
    fig.text(0.99, 0.01, f"method={method} | scale=[-1, 1] | data_sha256={data_sha[:12]}", ha="right", va="bottom", fontsize=7.5, color="#666666")
    fig.tight_layout(rect=[0, 0.03, 1, 1])
    fig.savefig(out_png, dpi=200, bbox_inches="tight")
    plt.close(fig)

    return {
        "chart_type": "corr_heatmap",
        "method": method,
        "columns": num_cols,
        "n_rows": int(len(sub)),
        "linked_metrics": [],
    }


def plot_scatter_reg(df: pd.DataFrame, x_col: str, y_col: str, out_png: Path, data_sha: str, title: Optional[str],
                     x_unit: Optional[str] = None, y_unit: Optional[str] = None) -> Dict[str, Any]:
    from scipy import stats

    y_suffix = f" ({y_unit})" if y_unit else ""
    sub = pd.DataFrame({"x": pd.to_numeric(df[x_col], errors="coerce"), "y": pd.to_numeric(df[y_col], errors="coerce")}).dropna()
    x = sub["x"].to_numpy(dtype=float)
    y = sub["y"].to_numpy(dtype=float)
    n = len(x)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.5, 4.4))
    ax1.scatter(x, y, s=22, alpha=0.68, color=PALETTE[0], edgecolors="white", linewidths=0.35, label=f"Observations (n={n})")

    r2, slope, intercept = None, None, None
    if n >= 3 and float(np.ptp(x)) > 0:
        lr = stats.linregress(x, y)
        slope, intercept, r_val, p_val = float(lr.slope), float(lr.intercept), float(lr.rvalue), float(lr.pvalue)
        r2 = r_val ** 2
        x_grid = np.linspace(float(np.min(x)), float(np.max(x)), 120)
        y_grid = intercept + slope * x_grid
        resid = y - (intercept + slope * x)
        s_err = math.sqrt(float(np.sum(resid ** 2)) / max(n - 2, 1))
        t_crit = float(stats.t.ppf(0.975, df=max(n - 2, 1)))
        x_mean = float(np.mean(x))
        sxx = float(np.sum((x - x_mean) ** 2))
        ci = t_crit * s_err * np.sqrt(1.0 / n + ((x_grid - x_mean) ** 2) / max(sxx, 1e-12))

        ax1.plot(x_grid, y_grid, color=PALETTE[3], linewidth=2.0, label=f"OLS fit (R²={r2:.3f}, p={p_val:.2e})")
        ax1.fill_between(x_grid, y_grid - ci, y_grid + ci, color=PALETTE[3], alpha=0.18, label="95% CI of mean fit")

        y_hat = intercept + slope * x
        ax2.scatter(y_hat, resid, s=20, alpha=0.68, color=PALETTE[2], edgecolors="white", linewidths=0.35)
        ax2.axhline(0.0, color="#333333", linestyle="--", linewidth=1.2)
        ax2.set_title("Residual Diagnostic (Residuals vs Fitted)", fontweight="bold")
        ax2.set_xlabel(f"Fitted {y_col}{y_suffix}")
        ax2.set_ylabel(f"Residual (Observed - Fitted){y_suffix}")
    else:
        ax2.text(0.5, 0.5, "Insufficient variance for OLS fit", ha="center", va="center", transform=ax2.transAxes)

    ax1.set_title(title or f"{y_col} vs {x_col}", fontweight="bold")
    ax1.set_xlabel(f"{x_col} ({x_unit})" if x_unit else x_col)
    ax1.set_ylabel(f"{y_col}{y_suffix}")
    ax1.legend(frameon=True, fontsize=8.5)
    for ax in (ax1, ax2):
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    fig.text(0.99, 0.01, f"n={n} | band=95% CI of regression mean | data_sha256={data_sha[:12]}", ha="right", va="bottom", fontsize=7.5, color="#666666")
    fig.tight_layout(rect=[0, 0.03, 1, 1])
    fig.savefig(out_png, dpi=200, bbox_inches="tight")
    plt.close(fig)

    return {
        "chart_type": "scatter_reg",
        "columns": {"x": x_col, "y": y_col},
        "n_plotted": int(n),
        "r2": round(r2, 6) if r2 is not None else None,
        "error_representation": "95% confidence band of OLS mean fit + paired residual vs fitted diagnostic panel",
        "linked_metrics": [f"corr.{sanitize_identifier(y_col)}.{sanitize_identifier(x_col)}.pearson_r"],
    }


def plot_dist_grid(df: pd.DataFrame, cols: Optional[List[str]], out_png: Path, data_sha: str, title: Optional[str]) -> Dict[str, Any]:
    num_cols = cols or [c for c in df.columns if not str(c).startswith("_") and pd.api.types.is_numeric_dtype(df[c])]
    num_cols = num_cols[:12]  # Cap at 12 panels per grid for legibility
    k = len(num_cols)
    ncols = min(3, max(1, k))
    nrows = math.ceil(k / ncols)
    fig, axes = plt.subplots(nrows, ncols, figsize=(4.2 * ncols, 3.2 * nrows))
    axes_flat = np.atleast_1d(axes).ravel()

    for idx, col in enumerate(num_cols):
        ax = axes_flat[idx]
        vals = pd.to_numeric(df[col], errors="coerce").dropna().to_numpy(dtype=float)
        if len(vals) > 0:
            bins = min(30, max(6, int(math.sqrt(len(vals)))))
            ax.hist(vals, bins=bins, color=PALETTE[idx % len(PALETTE)], alpha=0.65, edgecolor="white")
            ax.axvline(float(np.mean(vals)), color="#D55E00", linestyle="--", linewidth=1.3, label=f"Mean={np.mean(vals):.2f}")
            ax.axvline(float(np.median(vals)), color="#111111", linestyle="-", linewidth=1.3, label=f"Med={np.median(vals):.2f}")
            ax.legend(fontsize=7.5, frameon=True)
        ax.set_title(f"{col} (n={len(vals)})", fontsize=9.5, fontweight="bold")
        ax.set_ylabel("Count")
        ax.set_ylim(bottom=0)  # Zero baseline rule!
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    for idx in range(k, len(axes_flat)):
        axes_flat[idx].axis("off")

    fig.suptitle(title or "Variable Distributions (Mean & Median Annotated)", fontweight="bold", y=0.995)
    fig.text(0.99, 0.005, f"data_sha256={data_sha[:12]}", ha="right", va="bottom", fontsize=7.5, color="#666666")
    fig.tight_layout(rect=[0, 0.02, 1, 0.97])
    fig.savefig(out_png, dpi=200, bbox_inches="tight")
    plt.close(fig)

    return {"chart_type": "dist_grid", "columns": num_cols, "n_panels": k, "linked_metrics": []}


def plot_audit_flow(audit_json: Path, out_png: Path, title: Optional[str]) -> Dict[str, Any]:
    audit = read_json(audit_json)
    stages = ["Raw input"]
    counts = [int(audit.get("metrics", {}).get("clean.raw_rows", 0))]
    for step in audit.get("steps", []):
        stages.append(str(step.get("step", "step")).replace("_", "\n"))
        counts.append(int(step.get("rows_after", counts[-1])))

    fig, ax = plt.subplots(figsize=(max(6.5, 1.3 * len(stages)), 4.4))
    bars = ax.bar(range(len(stages)), counts, color=PALETTE[0], alpha=0.82, width=0.58)
    ax.set_xticks(range(len(stages)))
    ax.set_xticklabels(stages, fontsize=8.5)
    ax.set_ylim(bottom=0, top=max(counts + [1]) * 1.15)  # Strict zero-based y-axis!
    ax.set_ylabel("Row count")
    ax.set_title(title or "Auditable Cleaning Pipeline Row Retention", fontweight="bold")
    for bar, cnt in zip(bars, counts):
        ax.text(bar.get_x() + bar.get_width() / 2.0, cnt + max(counts + [1]) * 0.02, str(cnt), ha="center", va="bottom", fontsize=9, fontweight="bold")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    fig.tight_layout()
    fig.savefig(out_png, dpi=200, bbox_inches="tight")
    plt.close(fig)

    return {
        "chart_type": "audit_flow",
        "stages": stages,
        "counts": counts,
        "error_representation": "Exact row counts with zero-based y-axis",
        "linked_metrics": ["clean.raw_rows", "clean.final_rows", "clean.rows_dropped_total"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 3: Anti-distortion publication-grade plot builder.")
    parser.add_argument("--chart-type", required=True, choices=["group_compare", "corr_heatmap", "scatter_reg", "dist_grid", "audit_flow"])
    parser.add_argument("--input", type=Path, default=None, help="Cleaned CSV file (required except for audit_flow).")
    parser.add_argument("--out", type=Path, required=True, help="Output PNG path.")
    parser.add_argument("--manifest", type=Path, default=None, help="Path to figures_manifest.json (append/update).")
    parser.add_argument("--stats-json", type=Path, default=None, help="Optional stats_results.json for subtitle annotation.")
    parser.add_argument("--audit-json", type=Path, default=None, help="cleaning_audit_log.json for audit_flow chart.")
    parser.add_argument("--x", type=str, default=None, help="X column (group_col for group_compare, x for scatter_reg).")
    parser.add_argument("--y", type=str, default=None, help="Y column (outcome for group_compare or scatter_reg).")
    parser.add_argument("--cols", type=str, default=None, help="Comma-separated columns for corr_heatmap or dist_grid.")
    parser.add_argument("--corr-method", type=str, default="spearman", choices=["spearman", "pearson", "kendall"])
    parser.add_argument("--title", type=str, default=None, help="Custom figure title.")
    parser.add_argument("--x-unit", type=str, default=None, help="Optional x-axis unit for scatter_reg.")
    parser.add_argument("--y-unit", type=str, default=None, help="Optional explicit unit for y-axis label.")
    args = parser.parse_args()

    apply_style()
    ensure_dir(args.out.parent)

    stats_data = read_json(args.stats_json) if (args.stats_json and args.stats_json.exists()) else None
    col_list = [c.strip() for c in args.cols.split(",") if c.strip()] if args.cols else None

    if args.chart_type == "audit_flow":
        if not args.audit_json or not args.audit_json.exists():
            raise SystemExit("--audit-json is required for audit_flow")
        chart_meta = plot_audit_flow(args.audit_json, args.out, args.title)
        source_sha = sha256_file(args.audit_json)
        source_path = str(args.audit_json.resolve())
    else:
        if not args.input or not args.input.exists():
            raise SystemExit("--input CSV is required for this chart type")
        df = pd.read_csv(args.input)
        source_sha = sha256_file(args.input)
        source_path = str(args.input.resolve())
        if args.chart_type == "group_compare":
            if not args.x or not args.y:
                raise SystemExit("--x (group) and --y (target) are required for group_compare")
            chart_meta = plot_group_compare(df, args.x, args.y, args.out, stats_data, source_sha, args.title, args.y_unit)
        elif args.chart_type == "corr_heatmap":
            chart_meta = plot_corr_heatmap(df, col_list, args.corr_method, args.out, source_sha, args.title)
        elif args.chart_type == "scatter_reg":
            if not args.x or not args.y:
                raise SystemExit("--x and --y are required for scatter_reg")
            chart_meta = plot_scatter_reg(df, args.x, args.y, args.out, source_sha, args.title, args.x_unit, args.y_unit)
        elif args.chart_type == "dist_grid":
            chart_meta = plot_dist_grid(df, col_list, args.out, source_sha, args.title)
        else:
            raise SystemExit(f"Unsupported chart type: {args.chart_type}")

    verification = verify_png(args.out)
    entry = {
        "figure_path": str(args.out.resolve()),
        "filename": args.out.name,
        "generated_at_utc": utc_now_iso(),
        "source_path": source_path,
        "source_sha256": source_sha,
        "metadata": chart_meta,
        "verification": verification,
    }

    manifest_path = args.manifest or (args.out.parent / "figures_manifest.json")
    manifest: Dict[str, Any] = {"schema_version": SCHEMA_VERSION, "figures": []}
    if manifest_path.exists():
        try:
            existing = read_json(manifest_path)
            if isinstance(existing, dict) and isinstance(existing.get("figures"), list):
                manifest = existing
        except Exception:
            pass
    # Replace entry with same filename if re-rendered
    manifest["figures"] = [f for f in manifest["figures"] if f.get("filename") != args.out.name] + [entry]
    manifest["updated_at_utc"] = utc_now_iso()
    write_json(manifest_path, manifest)

    print(json.dumps({"status": "ok" if verification.get("valid") else "verification_failed", "figure": str(args.out), "verification": verification}, ensure_ascii=False, indent=2))
    return 0 if verification.get("valid") else 1


if __name__ == "__main__":
    raise SystemExit(main())
