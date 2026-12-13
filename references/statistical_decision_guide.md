# Statistical Method Selection & Assumption Verification Guide

`scripts/stat_analyze.py` enforces assumption verification BEFORE choosing primary inferential tests and always emits paired sensitivity cross-checks, effect sizes, and multiple-testing corrections.

## 1. Assumption Checks (Mandatory Before Inference)

- **Within-group normality**:
  - Shapiro-Wilk test for $3 \le n \le 5000$ (within each group separately, NOT pooled across groups!).
  - D'Agostino-Pearson $K^2$ test additionally reported when $n \ge 20$.
  - If $n < 3$ or variance $= 0$, normality is marked untestable/not passed without crashing.
- **Homogeneity of variance**:
  - Median-centered Levene test (Brown-Forsythe), chosen over Bartlett's test for robustness against skewness.
- **Independence & sample size**:
  - Explicitly documented as a study-design assumption (`independence_note`) that cannot be verified purely from values; small-group caveats ($n < 10$) are surfaced in uncertainty notes.

## 2. Decision Matrix

| Analysis Scenario | Assumptions Checked | Primary Test Selected | Paired Sensitivity Check | Effect Size & Uncertainty |
|---|---|---|---|---|
| **2 independent groups** | Per-group Shapiro-Wilk + Levene | Normal & equal var -> **Student's t**<br>Normal & unequal var -> **Welch's t**<br>Non-normal -> **Mann-Whitney U** | Reports Student's t, Welch's t, AND Mann-Whitney U side-by-side | Cohen's $d$, Hedges' $g$, rank-biserial $r$, mean & median diff |
| **$k \ge 3$ independent groups** | Per-group Shapiro-Wilk + Levene | Normal & equal var -> **One-way ANOVA**<br>Normal & unequal var -> **Welch's ANOVA**<br>Non-normal -> **Kruskal-Wallis H** | Reports One-way ANOVA, Welch's ANOVA, AND Kruskal-Wallis H | $\eta^2$, $\omega^2$, Kruskal $\epsilon^2$ + pairwise Hedges' $g$ |
| **Pairwise post-hoc ($k \ge 3$)** | Multiple comparisons | Pairwise Welch t & Mann-Whitney U with **Holm-Bonferroni** AND **Benjamini-Hochberg FDR** | Both FWER (Holm) and FDR (BH) adjusted p-values reported | Per-pair mean diff, median diff, Hedges' $g$ |
| **Continuous association** | Linearity vs monotonicity, outliers | Reports **Pearson $r$** (with Fisher-$z$ 95% CI), **Spearman $\rho$**, and **Kendall $\tau$** | Flags $|r - \rho| > 0.15$ as nonlinearity/outlier leverage warning | $r$, $\rho$, $\tau$ + BH-FDR & Holm adjusted p-values |
| **Continuous regression** | Residual normality, homoscedasticity, multicollinearity, leverage | **OLS linear regression** via stable pseudoinverse | Optional sensitivity re-run excluding flagged outliers / exact duplicates | $R^2$, adj-$R^2$, RMSE, MAE, 95% CI per coef, std-$\beta$, VIF, Shapiro-Wilk resid, Breusch-Pagan, Cook's $D > 4/n$ |
| **Categorical $R \times C$** | Expected cell counts ($\ge 5$ rule) | $2 \times 2$ with min expected $< 5$ -> **Fisher's exact**; else **Pearson $\chi^2$** | Reports both $\chi^2$ and Fisher exact ($2 \times 2$) | Cramér's $V$, odds ratio ($2 \times 2$) |

## 3. Feature Scale Disparity Warning

When numeric feature ranges span $> 100\times$ (`scale_disparity_check`), report the exact ratio and advise standardization (z-score or robust scaling) before PCA, clustering, KNN, or regularized regression.
