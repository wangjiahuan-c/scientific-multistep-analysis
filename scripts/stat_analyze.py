#!/usr/bin/env python3
"""Stage 2: Assumption-checked statistical analysis engine with sensitivity checks & Metric-ID registry.

Covers:
- Descriptive statistics (overall and per-group) with exact t-based 95% CIs
- Assumption checks: Shapiro-Wilk, D'Agostino-Pearson, median-centered Levene (Brown-Forsythe)
- 2-group comparisons: Student t / Welch t / Mann-Whitney U + Cohen's d, Hedges' g, rank-biserial r
- k-group comparisons: One-way ANOVA / Welch ANOVA / Kruskal-Wallis + eta^2, omega^2, epsilon^2
- Pairwise post-hoc comparisons with Holm-Bonferroni and Benjamini-Hochberg FDR adjustment
- Correlation analysis: Pearson r (with Fisher-z 95% CI), Spearman rho, Kendall tau + FDR
- OLS linear regression with R^2, adj-R^2, RMSE, MAE, VIF, residual normality & Breusch-Pagan checks
- Categorical contingency analysis: Chi-square with expected-count check + Fisher exact (2x2) + Cramer's V
- Optional sensitivity analysis using Stage 1 sensitivity_masks.json (excluding duplicates / outliers)
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _common import (  # noqa: E402
    SCHEMA_VERSION,
    ensure_dir,
    make_anomaly,
    read_json,
    sanitize_identifier,
    sha256_file,
    utc_now_iso,
    write_json,
)


def holm_bonferroni(p_values: Sequence[Optional[float]]) -> List[Optional[float]]:
    valid_idx = [(i, p) for i, p in enumerate(p_values) if p is not None and math.isfinite(p)]
    out: List[Optional[float]] = [None] * len(p_values)
    m = len(valid_idx)
    if m == 0:
        return out
    sorted_pairs = sorted(valid_idx, key=lambda x: x[1])
    running_max = 0.0
    for rank, (orig_i, p) in enumerate(sorted_pairs):
        adj = min(1.0, p * (m - rank))
        running_max = max(running_max, adj)
        out[orig_i] = running_max
    return out


def benjamini_hochberg_fdr(p_values: Sequence[Optional[float]]) -> List[Optional[float]]:
    valid_idx = [(i, p) for i, p in enumerate(p_values) if p is not None and math.isfinite(p)]
    out: List[Optional[float]] = [None] * len(p_values)
    m = len(valid_idx)
    if m == 0:
        return out
    sorted_pairs = sorted(valid_idx, key=lambda x: x[1])
    adjusted = [0.0] * m
    running_min = 1.0
    for rank in range(m - 1, -1, -1):
        _, p = sorted_pairs[rank]
        val = min(1.0, p * m / (rank + 1))
        running_min = min(running_min, val)
        adjusted[rank] = running_min
    for rank, (orig_i, _) in enumerate(sorted_pairs):
        out[orig_i] = adjusted[rank]
    return out


def descriptive_stats(arr_in: Any) -> Dict[str, Any]:
    import numpy as np
    from scipy import stats

    arr = np.asarray(arr_in, dtype=float)
    finite = arr[np.isfinite(arr)]
    n = int(len(finite))
    n_miss = int(len(arr) - n)
    if n == 0:
        return {"n": 0, "n_missing": n_miss, "note": "No finite observations"}
    mean = float(np.mean(finite))
    sd = float(np.std(finite, ddof=1)) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n > 1 else 0.0
    if n > 1 and sd > 0:
        t_crit = float(stats.t.ppf(0.975, df=n - 1))
        ci_low, ci_high = mean - t_crit * se, mean + t_crit * se
    else:
        ci_low, ci_high = mean, mean
    q1, med, q3 = np.percentile(finite, [25, 50, 75])
    skew = float(stats.skew(finite, bias=False)) if (n >= 3 and sd > 0) else None
    kurt = float(stats.kurtosis(finite, bias=False)) if (n >= 4 and sd > 0) else None
    return {
        "n": n,
        "n_missing": n_miss,
        "mean": round(mean, 6),
        "sd": round(sd, 6),
        "se": round(se, 6),
        "ci95_low": round(ci_low, 6),
        "ci95_high": round(ci_high, 6),
        "median": round(float(med), 6),
        "q1": round(float(q1), 6),
        "q3": round(float(q3), 6),
        "iqr": round(float(q3 - q1), 6),
        "min": round(float(np.min(finite)), 6),
        "max": round(float(np.max(finite)), 6),
        "skewness": round(skew, 6) if skew is not None else None,
        "excess_kurtosis": round(kurt, 6) if kurt is not None else None,
    }


def check_normality(arr: Any) -> Dict[str, Any]:
    import numpy as np
    from scipy import stats

    vals = np.asarray(arr, dtype=float)
    vals = vals[np.isfinite(vals)]
    n = len(vals)
    out: Dict[str, Any] = {"n": int(n), "shapiro_stat": None, "shapiro_p": None, "normaltest_stat": None, "normaltest_p": None, "passes_normality_alpha_0_05": None, "note": None}
    if n < 3:
        out["note"] = "n < 3; normality cannot be tested"
        out["passes_normality_alpha_0_05"] = False
        return out
    if float(np.ptp(vals)) == 0.0:
        out["note"] = "Zero variance (constant values); normality test degenerate"
        out["passes_normality_alpha_0_05"] = False
        return out
    if n <= 5000:
        stat, p = stats.shapiro(vals)
        out["shapiro_stat"] = round(float(stat), 6)
        out["shapiro_p"] = float(p)
        out["passes_normality_alpha_0_05"] = bool(p >= 0.05)
    if n >= 20:
        try:
            k2, p2 = stats.normaltest(vals)
            out["normaltest_stat"] = round(float(k2), 6)
            out["normaltest_p"] = float(p2)
            if out["passes_normality_alpha_0_05"] is None:
                out["passes_normality_alpha_0_05"] = bool(p2 >= 0.05)
        except Exception:
            pass
    return out


def welch_anova_oneway(groups: List[Any]) -> Dict[str, Any]:
    """Exact Welch's heteroscedastic one-way ANOVA (Welch 1951)."""
    import numpy as np
    from scipy import stats

    k = len(groups)
    ns = np.array([len(g) for g in groups], dtype=float)
    means = np.array([np.mean(g) for g in groups], dtype=float)
    variances = np.array([np.var(g, ddof=1) for g in groups], dtype=float)
    if any(ns < 2) or any(variances <= 0):
        return {"f_stat": None, "df1": k - 1, "df2": None, "p_value": None, "note": "Requires n>=2 and variance>0 in every group"}
    w = ns / variances
    w_sum = float(np.sum(w))
    grand_mean = float(np.sum(w * means) / w_sum)
    num = float(np.sum(w * (means - grand_mean) ** 2)) / (k - 1)
    term = float(np.sum(((1.0 - w / w_sum) ** 2) / (ns - 1.0)))
    denom = 1.0 + (2.0 * (k - 2.0) / (k * k - 1.0)) * term
    f_stat = num / denom if denom > 0 else None
    df2 = (k * k - 1.0) / (3.0 * term) if term > 0 else None
    p_val = float(stats.f.sf(f_stat, k - 1, df2)) if (f_stat is not None and df2 is not None and df2 > 0) else None
    return {
        "f_stat": round(float(f_stat), 6) if f_stat is not None else None,
        "df1": k - 1,
        "df2": round(float(df2), 4) if df2 is not None else None,
        "p_value": p_val,
    }


def hedges_g_and_cohens_d(a: Any, b: Any) -> Tuple[Optional[float], Optional[float]]:
    import numpy as np

    na, nb = len(a), len(b)
    if na < 2 or nb < 2:
        return None, None
    va, vb = float(np.var(a, ddof=1)), float(np.var(b, ddof=1))
    pooled_var = ((na - 1) * va + (nb - 1) * vb) / (na + nb - 2)
    if pooled_var <= 0:
        return None, None
    d = (float(np.mean(a)) - float(np.mean(b))) / math.sqrt(pooled_var)
    j = 1.0 - (3.0 / (4.0 * (na + nb) - 9.0)) if (na + nb) > 3 else 1.0
    return round(d, 6), round(d * j, 6)


def analyze_group_comparison(df: Any, target: str, group_col: str, anomalies: List[Dict[str, Any]]) -> Dict[str, Any]:
    import numpy as np
    import pandas as pd
    from scipy import stats

    sub = df[[group_col, target]].copy()
    sub[target] = pd.to_numeric(sub[target], errors="coerce")
    n_total = len(sub)
    sub = sub.dropna(subset=[group_col, target])
    n_used = len(sub)

    grouped: Dict[str, Any] = {}
    for g_val, g_df in sub.groupby(group_col, sort=True):
        grouped[str(g_val)] = g_df[target].to_numpy(dtype=float)

    group_names = sorted(grouped.keys())
    k = len(group_names)
    per_group_desc = {g: descriptive_stats(grouped[g]) for g in group_names}

    if k < 2:
        anomalies.append(
            make_anomaly(
                category="insufficient_groups",
                severity="warning",
                source=f"{target}_by_{group_col}",
                column=target,
                message=f"Only {k} valid group(s) found for '{target}' grouped by '{group_col}'; group test skipped.",
                action_taken="skipped_test",
            )
        )
        return {"target": target, "group_col": group_col, "status": "insufficient_groups", "n_total": n_total, "n_used": n_used, "per_group": per_group_desc}

    # Assumption checks
    normality = {g: check_normality(grouped[g]) for g in group_names}
    all_normal = all(bool(normality[g].get("passes_normality_alpha_0_05")) for g in group_names)
    arrays = [grouped[g] for g in group_names]

    levene_stat, levene_p, equal_var = None, None, False
    if all(len(a) >= 2 for a in arrays) and any(float(np.ptp(a)) > 0 for a in arrays):
        try:
            ls, lp = stats.levene(*arrays, center="median")
            levene_stat, levene_p = round(float(ls), 6), float(lp)
            equal_var = bool(lp >= 0.05)
        except Exception:
            pass

    assumptions = {
        "normality_by_group": normality,
        "all_groups_normal_alpha_0_05": all_normal,
        "levene_brown_forsythe_stat": levene_stat,
        "levene_brown_forsythe_p": levene_p,
        "equal_variance_alpha_0_05": equal_var,
        "independence_note": "Statistical tests assume independent observations across groups; verify experimental design.",
    }

    tests_out: Dict[str, Any] = {}
    posthoc: List[Dict[str, Any]] = []

    if k == 2:
        g1, g2 = group_names[0], group_names[1]
        a, b = grouped[g1], grouped[g2]
        cohen_d, hedges_g = hedges_g_and_cohens_d(a, b)
        diff_mean = float(np.mean(a) - np.mean(b))
        diff_median = float(np.median(a) - np.median(b))

        # Student t, Welch t, Mann-Whitney U + 95% CI on mean difference (unrounded kept)
        t_eq_stat, t_eq_p = (None, None)
        t_w_stat, t_w_p = (None, None)
        ci95_diff_low, ci95_diff_high = (None, None)
        if len(a) >= 2 and len(b) >= 2 and (float(np.var(a, ddof=1)) > 0 or float(np.var(b, ddof=1)) > 0):
            s1, p1 = stats.ttest_ind(a, b, equal_var=True)
            t_eq_stat, t_eq_p = round(float(s1), 6), float(p1)
            s2, p2 = stats.ttest_ind(a, b, equal_var=False)
            t_w_stat, t_w_p = round(float(s2), 6), float(p2)
            va, vb = float(np.var(a, ddof=1)), float(np.var(b, ddof=1))
            se_w = math.sqrt(va / len(a) + vb / len(b))
            if se_w > 0:
                df_w_num = (va / len(a) + vb / len(b)) ** 2
                df_w_den = ((va / len(a)) ** 2) / (len(a) - 1) + ((vb / len(b)) ** 2) / (len(b) - 1)
                df_w = df_w_num / df_w_den if df_w_den > 0 else (len(a) + len(b) - 2)
                t_crit = float(stats.t.ppf(0.975, df=df_w))
                ci95_diff_low = diff_mean - t_crit * se_w
                ci95_diff_high = diff_mean + t_crit * se_w

        mw_u, mw_p, rank_biserial = None, None, None
        if len(a) >= 1 and len(b) >= 1:
            u_stat, u_p = stats.mannwhitneyu(a, b, alternative="two-sided")
            mw_u, mw_p = round(float(u_stat), 6), float(u_p)
            rank_biserial = round(float(2.0 * u_stat / (len(a) * len(b)) - 1.0), 6)

        if all_normal and equal_var and t_eq_p is not None:
            primary_test, primary_stat, primary_p = "student_t_test", t_eq_stat, t_eq_p
            rationale = "Both groups passed Shapiro-Wilk normality (p>=0.05) and Brown-Forsythe Levene equal variance (p>=0.05)."
        elif all_normal and t_w_p is not None:
            primary_test, primary_stat, primary_p = "welch_t_test", t_w_stat, t_w_p
            rationale = "Both groups passed normality (p>=0.05), but variance homogeneity failed (Levene p<0.05); selected Welch's t-test."
        else:
            primary_test, primary_stat, primary_p = "mann_whitney_u", mw_u, mw_p
            rationale = "At least one group violated normality (Shapiro-Wilk p<0.05 or n<3); selected non-parametric Mann-Whitney U."

        comp_dir = f"{g1} > {g2}" if diff_mean > 0 else (f"{g1} < {g2}" if diff_mean < 0 else f"{g1} == {g2}")
        tests_out = {
            "primary_test": primary_test,
            "primary_statistic": primary_stat,
            "primary_p_value": primary_p,
            "unrounded_primary_p_value": primary_p,
            "selection_rationale": rationale,
            "comparison_direction": comp_dir,
            "student_t_test": {"t_stat": t_eq_stat, "p_value": t_eq_p},
            "welch_t_test": {"t_stat": t_w_stat, "p_value": t_w_p},
            "mann_whitney_u": {"u_stat": mw_u, "p_value": mw_p, "rank_biserial_r": rank_biserial},
            "effect_sizes": {
                "group_order": f"{g1} - {g2}",
                "mean_diff": round(diff_mean, 6),
                "unrounded_mean_diff": diff_mean,
                "ci95_mean_diff": [round(ci95_diff_low, 6), round(ci95_diff_high, 6)] if ci95_diff_low is not None else None,
                "unrounded_ci95_mean_diff": [ci95_diff_low, ci95_diff_high] if ci95_diff_low is not None else None,
                "median_diff": round(diff_median, 6),
                "cohens_d": cohen_d,
                "hedges_g": hedges_g,
                "rank_biserial_r": rank_biserial,
            },
        }
    else:
        # k >= 3 groups
        anova_f, anova_p, eta_sq, omega_sq = None, None, None, None
        all_vals = np.concatenate(arrays)
        if all(len(a) >= 2 for a in arrays) and float(np.ptp(all_vals)) > 0:
            af, ap = stats.f_oneway(*arrays)
            anova_f, anova_p = round(float(af), 6), float(ap)
            grand_mean = float(np.mean(all_vals))
            ss_between = sum(len(a) * (float(np.mean(a)) - grand_mean) ** 2 for a in arrays)
            ss_total = float(np.sum((all_vals - grand_mean) ** 2))
            ss_within = ss_total - ss_between
            df_within = len(all_vals) - k
            ms_within = ss_within / df_within if df_within > 0 else 0.0
            eta_sq = round(ss_between / ss_total, 6) if ss_total > 0 else None
            omega_sq = round((ss_between - (k - 1) * ms_within) / (ss_total + ms_within), 6) if (ss_total + ms_within) > 0 else None

        welch_res = welch_anova_oneway(arrays)

        kw_h, kw_p, eps_sq = None, None, None
        if float(np.ptp(all_vals)) > 0:
            kh, kp = stats.kruskal(*arrays)
            kw_h, kw_p = round(float(kh), 6), float(kp)
            n_all = len(all_vals)
            eps_sq = round(float((kh - k + 1) / (n_all - k)), 6) if n_all > k else None

        if all_normal and equal_var and anova_p is not None:
            primary_test, primary_stat, primary_p = "oneway_anova", anova_f, anova_p
            rationale = "All groups passed normality (p>=0.05) and Levene equal variance (p>=0.05); selected classical one-way ANOVA."
        elif all_normal and welch_res.get("p_value") is not None:
            primary_test, primary_stat, primary_p = "welch_anova", welch_res["f_stat"], welch_res["p_value"]
            rationale = "All groups passed normality (p>=0.05), but variance homogeneity failed (Levene p<0.05); selected Welch's ANOVA."
        else:
            primary_test, primary_stat, primary_p = "kruskal_wallis", kw_h, kw_p
            rationale = "Normality violated in at least one group (or small n); selected non-parametric Kruskal-Wallis H test."

        # Pairwise post-hoc with Holm-Bonferroni & Benjamini-Hochberg FDR
        raw_welch_ps: List[Optional[float]] = []
        raw_mw_ps: List[Optional[float]] = []
        pair_records: List[Dict[str, Any]] = []

        for g1, g2 in itertools.combinations(group_names, 2):
            a, b = grouped[g1], grouped[g2]
            cd, hg = hedges_g_and_cohens_d(a, b)
            wp = None
            wt = None
            if len(a) >= 2 and len(b) >= 2 and (float(np.var(a, ddof=1)) > 0 or float(np.var(b, ddof=1)) > 0):
                ws, p_val = stats.ttest_ind(a, b, equal_var=False)
                wt, wp = round(float(ws), 6), float(p_val)
            mwu, mwp = None, None
            if len(a) >= 1 and len(b) >= 1:
                us, up = stats.mannwhitneyu(a, b, alternative="two-sided")
                mwu, mwp = round(float(us), 6), float(up)
            raw_welch_ps.append(wp)
            raw_mw_ps.append(mwp)
            pair_records.append(
                {
                    "group_a": g1,
                    "group_b": g2,
                    "mean_diff": round(float(np.mean(a) - np.mean(b)), 6),
                    "median_diff": round(float(np.median(a) - np.median(b)), 6),
                    "hedges_g": hg,
                    "welch_t_stat": wt,
                    "welch_p_raw": wp,
                    "mann_whitney_u": mwu,
                    "mann_whitney_p_raw": mwp,
                }
            )

        welch_holm = holm_bonferroni(raw_welch_ps)
        welch_fdr = benjamini_hochberg_fdr(raw_welch_ps)
        mw_holm = holm_bonferroni(raw_mw_ps)
        mw_fdr = benjamini_hochberg_fdr(raw_mw_ps)
        for idx, rec in enumerate(pair_records):
            rec["welch_p_holm"] = welch_holm[idx]
            rec["welch_p_fdr_bh"] = welch_fdr[idx]
            rec["mann_whitney_p_holm"] = mw_holm[idx]
            rec["mann_whitney_p_fdr_bh"] = mw_fdr[idx]
        posthoc = pair_records

        tests_out = {
            "primary_test": primary_test,
            "primary_statistic": primary_stat,
            "primary_p_value": primary_p,
            "selection_rationale": rationale,
            "oneway_anova": {"f_stat": anova_f, "p_value": anova_p, "eta_squared": eta_sq, "omega_squared": omega_sq},
            "welch_anova": welch_res,
            "kruskal_wallis": {"h_stat": kw_h, "p_value": kw_p, "epsilon_squared": eps_sq},
            "pairwise_posthoc": posthoc,
        }

    return {
        "target": target,
        "group_col": group_col,
        "status": "ok",
        "n_total": n_total,
        "n_used": n_used,
        "n_groups": k,
        "per_group": per_group_desc,
        "assumptions": assumptions,
        "tests": tests_out,
    }


def analyze_correlations(df: Any, cols: List[str], focus_target: Optional[str] = None) -> Dict[str, Any]:
    import numpy as np
    import pandas as pd
    from scipy import stats

    pairs: List[Tuple[str, str]] = []
    if focus_target and focus_target in cols:
        for c in cols:
            if c != focus_target:
                pairs.append((focus_target, c))
    else:
        pairs = list(itertools.combinations(cols, 2))

    records: List[Dict[str, Any]] = []
    pearson_ps: List[Optional[float]] = []
    spearman_ps: List[Optional[float]] = []

    for c1, c2 in pairs:
        sub = pd.DataFrame({"a": pd.to_numeric(df[c1], errors="coerce"), "b": pd.to_numeric(df[c2], errors="coerce")}).dropna()
        n = len(sub)
        if n < 3 or float(np.ptp(sub["a"].to_numpy())) == 0.0 or float(np.ptp(sub["b"].to_numpy())) == 0.0:
            records.append({"var_a": c1, "var_b": c2, "n": n, "note": "Insufficient n or zero variance"})
            pearson_ps.append(None)
            spearman_ps.append(None)
            continue
        xa, xb = sub["a"].to_numpy(dtype=float), sub["b"].to_numpy(dtype=float)
        pr, pp = stats.pearsonr(xa, xb)
        sr, sp = stats.spearmanr(xa, xb)
        kr, kp = stats.kendalltau(xa, xb)

        # Fisher-z 95% CI for Pearson r
        ci_low, ci_high = None, None
        if n > 3 and abs(float(pr)) < 1.0:
            z = math.atanh(float(pr))
            se_z = 1.0 / math.sqrt(n - 3)
            ci_low = round(math.tanh(z - 1.959964 * se_z), 6)
            ci_high = round(math.tanh(z + 1.959964 * se_z), 6)

        divergence = round(abs(float(pr) - float(sr)), 6)
        records.append(
            {
                "var_a": c1,
                "var_b": c2,
                "n": int(n),
                "pearson_r": round(float(pr), 6),
                "pearson_p": float(pp),
                "pearson_ci95_low": ci_low,
                "pearson_ci95_high": ci_high,
                "spearman_rho": round(float(sr), 6),
                "spearman_p": float(sp),
                "kendall_tau": round(float(kr), 6),
                "kendall_p": float(kp),
                "abs_pearson_minus_spearman": divergence,
                "nonlinearity_or_outlier_flag": bool(divergence > 0.15),
            }
        )
        pearson_ps.append(float(pp))
        spearman_ps.append(float(sp))

    p_fdr = benjamini_hochberg_fdr(pearson_ps)
    p_holm = holm_bonferroni(pearson_ps)
    s_fdr = benjamini_hochberg_fdr(spearman_ps)
    s_holm = holm_bonferroni(spearman_ps)
    for idx, rec in enumerate(records):
        if "pearson_p" in rec:
            rec["pearson_p_fdr_bh"] = p_fdr[idx]
            rec["pearson_p_holm"] = p_holm[idx]
            rec["spearman_p_fdr_bh"] = s_fdr[idx]
            rec["spearman_p_holm"] = s_holm[idx]

    records.sort(key=lambda r: abs(r.get("spearman_rho") or 0.0), reverse=True)
    return {"focus_target": focus_target, "n_pairs": len(records), "pairs": records}


def run_ols_regression(df: Any, target: str, predictors: List[str], anomalies: List[Dict[str, Any]]) -> Dict[str, Any]:
    import numpy as np
    import pandas as pd
    from scipy import stats

    cols = [target] + [p for p in predictors if p != target]
    sub = df[cols].apply(pd.to_numeric, errors="coerce").dropna()
    n = len(sub)
    p_feats = len(cols) - 1
    if n <= p_feats + 2 or p_feats == 0:
        anomalies.append(
            make_anomaly(
                category="regression_insufficient_df",
                severity="warning",
                source=f"ols_{target}",
                column=target,
                message=f"Insufficient complete rows (n={n}) for {p_feats} predictor(s).",
                action_taken="skipped_regression",
            )
        )
        return {"status": "insufficient_rows", "n": n, "p": p_feats}

    y = sub[target].to_numpy(dtype=float)
    X_raw = sub[cols[1:]].to_numpy(dtype=float)
    # Filter zero-variance predictors cleanly
    keep_idx = [i for i in range(X_raw.shape[1]) if float(np.std(X_raw[:, i], ddof=1)) > 0.0]
    dropped_const = [cols[1 + i] for i in range(X_raw.shape[1]) if i not in keep_idx]
    if dropped_const:
        anomalies.append(
            make_anomaly(
                category="regression_zero_variance_predictor",
                severity="warning",
                source=f"ols_{target}",
                message=f"Dropped constant predictor(s) before OLS: {dropped_const}.",
                action_taken="dropped_constant_predictors",
            )
        )
    pred_names = [cols[1 + i] for i in keep_idx]
    X_keep = X_raw[:, keep_idx]
    p_eff = len(pred_names)
    if p_eff == 0 or n <= p_eff + 1:
        return {"status": "insufficient_predictors", "n": n, "p": p_eff}

    X = np.column_stack([np.ones(n), X_keep])
    beta, _, rank, _ = np.linalg.lstsq(X, y, rcond=None)
    y_hat = X @ beta
    resid = y - y_hat

    ss_res = float(np.sum(resid ** 2))
    ss_tot = float(np.sum((y - np.mean(y)) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0
    df_resid = n - p_eff - 1
    adj_r2 = 1.0 - (1.0 - r2) * (n - 1) / df_resid if df_resid > 0 else None
    rmse = math.sqrt(ss_res / n)
    mae = float(np.mean(np.abs(resid)))
    mse = ss_res / df_resid if df_resid > 0 else 0.0

    # Overall F-test
    ss_reg = ss_tot - ss_res
    f_stat = (ss_reg / p_eff) / mse if (p_eff > 0 and mse > 0) else None
    f_p = float(stats.f.sf(f_stat, p_eff, df_resid)) if (f_stat is not None and df_resid > 0) else None

    # Standard errors via pseudo-inverse (safe under near-collinearity)
    xtx_inv = np.linalg.pinv(X.T @ X)
    se = np.sqrt(np.maximum(np.diag(xtx_inv) * mse, 0.0))
    t_crit = float(stats.t.ppf(0.975, df=df_resid)) if df_resid > 0 else 1.96

    y_sd = float(np.std(y, ddof=1))
    # VIF per predictor
    vifs: Dict[str, Optional[float]] = {}
    if p_eff >= 2:
        for i, pname in enumerate(pred_names):
            xi = X_keep[:, i]
            X_other = np.column_stack([np.ones(n), np.delete(X_keep, i, axis=1)])
            b_o, _, _, _ = np.linalg.lstsq(X_other, xi, rcond=None)
            r_o = xi - X_other @ b_o
            sst_i = float(np.sum((xi - np.mean(xi)) ** 2))
            r2_i = 1.0 - float(np.sum(r_o ** 2)) / sst_i if sst_i > 0 else 0.0
            vifs[pname] = round(1.0 / (1.0 - r2_i), 4) if r2_i < 0.999999 else None
    elif p_eff == 1:
        vifs[pred_names[0]] = 1.0

    coef_rows: List[Dict[str, Any]] = []
    all_names = ["(Intercept)"] + pred_names
    for idx, cname in enumerate(all_names):
        b_val = float(beta[idx])
        s_val = float(se[idx])
        t_val = b_val / s_val if s_val > 0 else None
        p_val = float(2.0 * stats.t.sf(abs(t_val), df=df_resid)) if (t_val is not None and df_resid > 0) else None
        std_beta = None
        if idx > 0 and y_sd > 0:
            x_sd = float(np.std(X_keep[:, idx - 1], ddof=1))
            std_beta = round(b_val * x_sd / y_sd, 6)
        coef_rows.append(
            {
                "term": cname,
                "estimate": round(b_val, 6),
                "std_error": round(s_val, 6),
                "t_stat": round(t_val, 6) if t_val is not None else None,
                "p_value": p_val,
                "ci95_low": round(b_val - t_crit * s_val, 6),
                "ci95_high": round(b_val + t_crit * s_val, 6),
                "standardized_beta": std_beta,
                "vif": vifs.get(cname),
            }
        )

    # Residual diagnostics: normality + Breusch-Pagan homoscedasticity
    resid_norm = check_normality(resid)
    bp_stat, bp_p = None, None
    e2 = resid ** 2
    sst_e2 = float(np.sum((e2 - np.mean(e2)) ** 2))
    if sst_e2 > 0:
        b_bp, _, _, _ = np.linalg.lstsq(X, e2, rcond=None)
        e2_hat = X @ b_bp
        r2_bp = 1.0 - float(np.sum((e2 - e2_hat) ** 2)) / sst_e2
        bp_stat = round(float(n * max(0.0, r2_bp)), 6)
        bp_p = float(stats.chi2.sf(bp_stat, df=p_eff))

    # Cook's distance flags (> 4/n)
    hat_diag = np.sum((X @ xtx_inv) * X, axis=1)
    cooks_high = 0
    if mse > 0:
        denom = (p_eff + 1) * mse * np.maximum((1.0 - hat_diag) ** 2, 1e-12)
        cooks_d = (resid ** 2) * np.maximum(hat_diag, 0.0) / denom
        cooks_high = int(np.sum(cooks_d > (4.0 / n)))

    high_vif = [k for k, v in vifs.items() if v is None or v > 10.0]
    if high_vif:
        anomalies.append(
            make_anomaly(
                category="multicollinearity_high_vif",
                severity="warning",
                source=f"ols_{target}",
                message=f"High multicollinearity (VIF > 10) detected for predictors: {high_vif}.",
                action_taken="flagged_only",
            )
        )

    return {
        "status": "ok",
        "target": target,
        "predictors": pred_names,
        "dropped_constant_predictors": dropped_const,
        "n": int(n),
        "p": int(p_eff),
        "design_matrix_rank": int(rank),
        "r2": round(float(r2), 6),
        "adj_r2": round(float(adj_r2), 6) if adj_r2 is not None else None,
        "rmse": round(float(rmse), 6),
        "mae": round(float(mae), 6),
        "f_stat": round(float(f_stat), 6) if f_stat is not None else None,
        "f_pvalue": f_p,
        "coefficients": coef_rows,
        "diagnostics": {
            "residual_normality": resid_norm,
            "breusch_pagan_stat": bp_stat,
            "breusch_pagan_p": bp_p,
            "homoscedasticity_alpha_0_05": bool(bp_p >= 0.05) if bp_p is not None else None,
            "high_cooks_d_count_gt_4_over_n": cooks_high,
            "high_vif_predictors_gt_10": high_vif,
        },
    }


def analyze_categorical_pair(df: Any, col_a: str, col_b: str) -> Dict[str, Any]:
    import numpy as np
    import pandas as pd
    from scipy import stats

    sub = df[[col_a, col_b]].dropna()
    ct = pd.crosstab(sub[col_a].astype(str), sub[col_b].astype(str))
    n = int(ct.values.sum())
    if ct.shape[0] < 2 or ct.shape[1] < 2 or n == 0:
        return {"col_a": col_a, "col_b": col_b, "status": "insufficient_levels", "n": n}

    chi2, p_chi2, dof, expected = stats.chi2_contingency(ct.values)
    min_expected = float(np.min(expected))
    pct_lt5 = float(np.mean(expected < 5.0) * 100.0)
    k_min = min(ct.shape[0], ct.shape[1]) - 1
    cramers_v = round(math.sqrt(chi2 / (n * k_min)), 6) if (n * k_min) > 0 else None

    fisher_or, fisher_p = None, None
    if ct.shape == (2, 2):
        oddr, fp = stats.fisher_exact(ct.values)
        fisher_or = round(float(oddr), 6) if math.isfinite(float(oddr)) else None
        fisher_p = float(fp)

    primary_test = "fisher_exact" if (ct.shape == (2, 2) and min_expected < 5.0) else "chi_square"
    primary_p = fisher_p if primary_test == "fisher_exact" else float(p_chi2)

    return {
        "col_a": col_a,
        "col_b": col_b,
        "status": "ok",
        "n": n,
        "shape": list(ct.shape),
        "primary_test": primary_test,
        "primary_p_value": primary_p,
        "chi2_stat": round(float(chi2), 6),
        "chi2_p_value": float(p_chi2),
        "dof": int(dof),
        "min_expected_cell": round(min_expected, 4),
        "pct_expected_lt_5": round(pct_lt5, 2),
        "chi2_assumption_met": bool(min_expected >= 1.0 and pct_lt5 <= 20.0),
        "fisher_exact_odds_ratio": fisher_or,
        "fisher_exact_p_value": fisher_p,
        "cramers_v": cramers_v,
        "contingency_table": {str(r): {str(c): int(ct.loc[r, c]) for c in ct.columns} for r in ct.index},
    }


def main() -> int:
    import numpy as np
    import pandas as pd

    parser = argparse.ArgumentParser(description="Stage 2: Assumption-checked statistical analysis engine.")
    parser.add_argument("--input", type=Path, required=True, help="Cleaned CSV input file.")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for stats_results.json.")
    parser.add_argument("--group-col", type=str, default=None, help="Grouping column for 2-group/k-group tests.")
    parser.add_argument("--targets", type=str, default=None, help="Comma-separated numeric target columns (defaults to all numeric columns).")
    parser.add_argument("--regression-target", type=str, default=None, help="Continuous target for OLS regression.")
    parser.add_argument("--predictors", type=str, default=None, help="Comma-separated predictors for OLS (defaults to other numeric cols).")
    parser.add_argument("--corr-focus", type=str, default=None, help="Optional single target column for correlation analysis.")
    parser.add_argument("--cat-pair", action="append", default=[], help="Categorical pair colA:colB for contingency analysis.")
    parser.add_argument("--sensitivity-masks", type=Path, default=None, help="Optional Stage 1 sensitivity_masks.json for outlier/duplicate sensitivity reruns.")
    parser.add_argument("--namespace", type=str, default="primary", help="Analysis namespace (e.g. 'primary' or 'sensitivity') to prevent metric collisions.")
    parser.add_argument("--out-name", type=str, default="stats_results.json", help="Output JSON filename inside --out-dir.")
    args = parser.parse_args()

    ns = sanitize_identifier(args.namespace or "primary")
    is_primary_ns = (ns == "primary")
    ensure_dir(args.out_dir)
    anomalies: List[Dict[str, Any]] = []
    metrics: Dict[str, Any] = {}

    def put_metric(short_key: str, value: Any) -> None:
        metrics[f"{ns}.{short_key}"] = value
        if is_primary_ns:
            metrics[short_key] = value

    if not args.input.exists():
        anomalies.append(make_anomaly(category="missing_input", severity="error", source=str(args.input), message="Input CSV missing."))
        write_json(args.out_dir / args.out_name, {"schema_version": SCHEMA_VERSION, "analysis_scope": ns, "status": "error", "anomalies": anomalies, "metrics": {}})
        return 1

    df = pd.read_csv(args.input)
    input_sha = sha256_file(args.input)
    n_rows, n_cols = df.shape
    metrics[f"{ns}.n"] = n_rows
    put_metric("stats.n_rows", n_rows)
    put_metric("stats.n_columns", n_cols)

    if n_rows == 0:
        anomalies.append(make_anomaly(category="empty_table", severity="error", source=str(args.input), message="Cleaned CSV has 0 rows; statistical analysis skipped."))
        write_json(args.out_dir / args.out_name, {"schema_version": SCHEMA_VERSION, "analysis_scope": ns, "status": "empty_input", "anomalies": anomalies, "metrics": metrics})
        return 0

    # Identify numeric columns (excluding internal audit columns if present)
    candidate_cols = [c for c in df.columns if not str(c).startswith("_")]
    numeric_cols: List[str] = []
    for c in candidate_cols:
        if c == args.group_col:
            continue
        if pd.api.types.is_bool_dtype(df[c]):
            continue
        if pd.api.types.is_numeric_dtype(df[c]):
            numeric_cols.append(c)
        else:
            coerced = pd.to_numeric(df[c], errors="coerce")
            if coerced.notna().sum() >= max(3, int(0.8 * df[c].notna().sum())):
                df[c] = coerced
                numeric_cols.append(c)

    if args.targets:
        requested = [x.strip() for x in args.targets.split(",") if x.strip()]
        missing_t = [t for t in requested if t not in df.columns]
        if missing_t:
            anomalies.append(
                make_anomaly(
                    category="missing_target_column",
                    severity="error",
                    source=str(args.input.name),
                    message=f"Requested target column(s) not found: {missing_t}.",
                    action_taken="skipped_missing_targets",
                )
            )
        target_cols = [t for t in requested if t in df.columns and t in numeric_cols]
    else:
        target_cols = list(numeric_cols)

    # 1. Descriptive statistics + scale-spread diagnostic
    descriptives: Dict[str, Any] = {}
    ranges: List[Tuple[str, float]] = []
    for c in numeric_cols:
        d = descriptive_stats(df[c].to_numpy(dtype=float))
        descriptives[c] = d
        cid = sanitize_identifier(c)
        for k_stat in ("n", "n_missing", "mean", "sd", "median", "iqr", "min", "max", "ci95_low", "ci95_high"):
            if k_stat in d:
                put_metric(f"desc.{cid}.{k_stat}", d[k_stat])
        if d.get("min") is not None and d.get("max") is not None:
            rng = float(d["max"]) - float(d["min"])
            if rng > 0:
                ranges.append((c, rng))

    scale_warning = None
    if len(ranges) >= 2:
        ranges.sort(key=lambda x: x[1])
        ratio = ranges[-1][1] / ranges[0][1]
        if ratio > 100.0:
            scale_warning = {
                "ratio_max_to_min_range": round(ratio, 2),
                "smallest_range_col": ranges[0][0],
                "largest_range_col": ranges[-1][0],
                "recommendation": "Feature ranges span >2 orders of magnitude; standardize (z-score/robust scaler) before PCA, clustering, or distance-based modeling.",
            }

    # 2. Group comparisons
    group_comparisons: Dict[str, Any] = {}
    if args.group_col:
        if args.group_col not in df.columns:
            anomalies.append(
                make_anomaly(
                    category="missing_group_column",
                    severity="error",
                    source=str(args.input.name),
                    column=args.group_col,
                    message=f"Requested group column '{args.group_col}' not found in dataset.",
                    action_taken="skipped_group_tests",
                )
            )
        else:
            gid = sanitize_identifier(args.group_col)
            for t in target_cols:
                res = analyze_group_comparison(df, t, args.group_col, anomalies)
                group_comparisons[t] = res
                tid = sanitize_identifier(t)
                if res.get("status") == "ok":
                    tst = res["tests"]
                    prefix = f"group.{tid}.by.{gid}"
                    put_metric(f"{prefix}.n_used", res["n_used"])
                    # Use the ordered JSON entries so distinct labels cannot collapse after sanitizing.
                    for i, info in enumerate(res["assumptions"]["normality_by_group"].values()):
                        put_metric(f"{prefix}.per_group.{i}.n", info["n"])
                        put_metric(f"{prefix}.per_group.{i}.shapiro_p", info["shapiro_p"])
                    for i, pair in enumerate(tst.get("pairwise_posthoc", [])):
                        for key in ("welch_p_holm", "welch_p_fdr_bh", "mann_whitney_p_holm", "mann_whitney_p_fdr_bh"):
                            put_metric(f"{prefix}.pairwise_posthoc.{i}.{key}", pair[key])
                    put_metric(f"group.{tid}.by.{gid}.primary_test", tst["primary_test"])
                    put_metric(f"group.{tid}.by.{gid}.primary_stat", tst["primary_statistic"])
                    put_metric(f"group.{tid}.by.{gid}.primary_p", tst["primary_p_value"])
                    put_metric(f"group.{tid}.by.{gid}.levene_p", res["assumptions"]["levene_brown_forsythe_p"])
                    if "comparison_direction" in tst:
                        put_metric(f"group.{tid}.by.{gid}.direction", tst["comparison_direction"])
                    eff = tst.get("effect_sizes") or {}
                    if "unrounded_mean_diff" in eff:
                        put_metric(f"group.{tid}.by.{gid}.mean_diff", eff["unrounded_mean_diff"])

    # 3. Correlations
    correlations = analyze_correlations(df, numeric_cols, focus_target=args.corr_focus or args.regression_target) if len(numeric_cols) >= 2 else {"n_pairs": 0, "pairs": []}
    for rec in correlations.get("pairs", [])[:30]:
        if "pearson_r" in rec:
            a_id, b_id = sanitize_identifier(rec["var_a"]), sanitize_identifier(rec["var_b"])
            put_metric(f"corr.{a_id}.{b_id}.pearson_r", rec["pearson_r"])
            put_metric(f"corr.{a_id}.{b_id}.spearman_rho", rec["spearman_rho"])
            put_metric(f"corr.{a_id}.{b_id}.spearman_p_fdr", rec.get("spearman_p_fdr_bh"))

    # 4. OLS Regression
    regression: Optional[Dict[str, Any]] = None
    if args.regression_target:
        if args.regression_target not in df.columns:
            anomalies.append(
                make_anomaly(
                    category="missing_regression_target",
                    severity="error",
                    source=str(args.input.name),
                    column=args.regression_target,
                    message=f"Regression target '{args.regression_target}' not found.",
                    action_taken="skipped_regression",
                )
            )
        else:
            preds = (
                [x.strip() for x in args.predictors.split(",") if x.strip() and x.strip() in df.columns]
                if args.predictors
                else [c for c in numeric_cols if c != args.regression_target]
            )
            regression = run_ols_regression(df, args.regression_target, preds, anomalies)
            if regression.get("status") == "ok":
                rt_id = sanitize_identifier(args.regression_target)
                put_metric(f"reg.{rt_id}.n", regression["n"])
                put_metric(f"reg.{rt_id}.r2", regression["r2"])
                put_metric(f"reg.{rt_id}.adj_r2", regression["adj_r2"])
                put_metric(f"reg.{rt_id}.rmse", regression["rmse"])
                put_metric(f"reg.{rt_id}.mae", regression["mae"])
                put_metric(f"reg.{rt_id}.f_pvalue", regression["f_pvalue"])

    # 5. Categorical contingency tests
    categorical_tests: List[Dict[str, Any]] = []
    for pair_spec in args.cat_pair:
        if ":" not in pair_spec:
            continue
        ca, cb = [x.strip() for x in pair_spec.split(":", 1)]
        if ca in df.columns and cb in df.columns:
            cres = analyze_categorical_pair(df, ca, cb)
            categorical_tests.append(cres)
            if cres.get("status") == "ok":
                put_metric(f"cat.{sanitize_identifier(ca)}.{sanitize_identifier(cb)}.primary_p", cres["primary_p_value"])
                put_metric(f"cat.{sanitize_identifier(ca)}.{sanitize_identifier(cb)}.cramers_v", cres["cramers_v"])

    # 6. Automatic Sensitivity Analysis (without flagged outliers / without extra duplicates)
    sensitivity: Dict[str, Any] = {}
    if args.sensitivity_masks and args.sensitivity_masks.exists():
        sm = read_json(args.sensitivity_masks)
        if sm.get("n_rows") == len(df):
            for label, mask_key in [("without_flagged_outliers", "is_outlier_any"), ("without_exact_duplicates", "is_exact_duplicate_extra")]:
                flag_list = sm.get(mask_key, [])
                n_flagged = sum(1 for x in flag_list if x)
                if n_flagged == 0:
                    continue
                keep_idx = [not bool(x) for x in flag_list]
                sub_df = df.loc[keep_idx].copy()
                sub_res: Dict[str, Any] = {"n_excluded": n_flagged, "n_remaining": len(sub_df)}
                metrics[f"sensitivity.{label}.n"] = len(sub_df)
                metrics[f"sensitivity.{label}.n_excluded"] = n_flagged
                for tc in target_cols:
                    sd_t = descriptive_stats(sub_df[tc].to_numpy(dtype=float))
                    if "mean" in sd_t:
                        metrics[f"sensitivity.{label}.desc.{sanitize_identifier(tc)}.mean"] = sd_t["mean"]
                        metrics[f"sensitivity.{label}.desc.{sanitize_identifier(tc)}.n"] = sd_t["n"]
                if args.group_col and args.group_col in sub_df.columns and target_cols:
                    sub_res["group_primary_p"] = {}
                    gid = sanitize_identifier(args.group_col)
                    for t in target_cols:
                        sr = analyze_group_comparison(sub_df, t, args.group_col, [])
                        if sr.get("status") == "ok":
                            tid = sanitize_identifier(t)
                            s_dir = sr["tests"].get("comparison_direction")
                            p_dir = (group_comparisons.get(t, {}).get("tests") or {}).get("comparison_direction")
                            sub_res["group_primary_p"][t] = {
                                "primary_test": sr["tests"]["primary_test"],
                                "primary_p": sr["tests"]["primary_p_value"],
                                "comparison_direction": s_dir,
                                "direction_consistent_with_primary": (s_dir == p_dir) if (s_dir and p_dir) else None,
                            }
                            metrics[f"sensitivity.{label}.group.{tid}.by.{gid}.primary_p"] = sr["tests"]["primary_p_value"]
                            if "unrounded_mean_diff" in (sr["tests"].get("effect_sizes") or {}):
                                metrics[f"sensitivity.{label}.group.{tid}.by.{gid}.mean_diff"] = sr["tests"]["effect_sizes"]["unrounded_mean_diff"]
                if args.regression_target and regression and regression.get("status") == "ok":
                    sreg = run_ols_regression(sub_df, args.regression_target, regression["predictors"], [])
                    if sreg.get("status") == "ok":
                        sub_res["regression_delta"] = {
                            "r2_full": regression["r2"],
                            "r2_sensitivity": sreg["r2"],
                            "delta_r2": round(sreg["r2"] - regression["r2"], 6),
                            "rmse_full": regression["rmse"],
                            "rmse_sensitivity": sreg["rmse"],
                        }
                        metrics[f"sensitivity.{label}.reg_r2"] = sreg["r2"]
                sensitivity[label] = sub_res

    payload = {
        "schema_version": SCHEMA_VERSION,
        "analysis_scope": ns,
        "stage": "stage_2_statistical_analysis",
        "generated_at_utc": utc_now_iso(),
        "status": "ok",
        "source_data": {"path": str(args.input.resolve()), "sha256": input_sha, "rows": n_rows, "columns": n_cols},
        "numeric_columns": numeric_cols,
        "scale_disparity_check": scale_warning,
        "descriptives": descriptives,
        "group_comparisons": group_comparisons,
        "correlations": correlations,
        "regression": regression,
        "categorical_tests": categorical_tests,
        "sensitivity_analysis": sensitivity,
        "anomalies": anomalies,
        "metrics": metrics,
    }

    out_path = args.out_dir / args.out_name
    write_json(out_path, payload)
    print(
        json.dumps(
            {
                "status": "ok",
                "stats_results_path": str(out_path),
                "numeric_columns": len(numeric_cols),
                "group_tests": len(group_comparisons),
                "correlation_pairs": correlations.get("n_pairs", 0),
                "regression_ran": bool(regression and regression.get("status") == "ok"),
                "metrics_exported": len(metrics),
                "anomalies": len(anomalies),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
