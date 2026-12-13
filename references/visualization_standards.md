# Visualization Standards & Anti-Distortion Checklist

`scripts/plot_builder.py` renders headless (`Agg`), deterministic (fixed RNG seed `42` for jitter), 200-DPI PNG charts using the colorblind-safe Okabe-Ito palette and mechanically verifies every output image.

## 1. Chart Selection Matrix

| Data Morphology & Analytical Intent | Recommended Chart (`--chart-type`) | Key Anti-Distortion Rules |
|---|---|---|
| Continuous outcome across $2+$ discrete groups | `group_compare` (boxplot + deterministic jittered raw points) | Show raw points (never bar-of-means hiding distributions); label $n$ per group; state median/IQR explicitly; subtitle primary test & exact p-value |
| Pairwise correlation across $\ge 3$ numeric variables | `corr_heatmap` | Fixed symmetric colorbar `[-1, 1]`; diverging perceptually uniform colormap (`RdBu_r`); annotate exact numeric cells; state method (`spearman`/`pearson`) |
| Bivariate continuous relationship / regression fit | `scatter_reg` (2-panel: scatter+OLS+95% CI + residuals vs fitted) | Show 95% CI band explicitly labeled as CI of mean fit; always pair with residual diagnostic panel to expose curvature/heteroscedasticity |
| Univariate shape, skewness & modality screening | `dist_grid` (small-multiple histograms) | Zero-based y-axis (`ylim(bottom=0)`); annotate both Mean and Median vertical lines + per-panel $n$ |
| Data-cleaning row retention across pipeline stages | `audit_flow` (bar chart) | **Strictly zero-based y-axis** so differences are never visually exaggerated; annotate exact integer row count on each bar |

## 2. Mechanical Image & Provenance Verification

Every call to `plot_builder.py` updates `figures_manifest.json` with:
- Exact PNG path, file size, SHA-256 checksum, pixel width/height
- RGB pixel standard deviation check (`non_blank: true` rejects empty/white figures)
- Source CSV/JSON path and SHA-256 checksum (embedded in figure footer!)
- Explicit `error_representation` text and linked `metric_id`s

If any figure fails visual or mechanical verification (`valid: false`), fix the input data/columns and re-render before finalizing Stage 4.
