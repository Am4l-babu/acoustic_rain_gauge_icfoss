"""
train_evaluate.py
=================
Train and evaluate multiple regression models on the extracted
per-minute acoustic rain gauge features.

USAGE
-----
    python train_evaluate.py

The script automatically uses:
  - Full features  : D:/ARG_dataset/features_output/features_per_minute.csv
  - Sample (fallback): D:/ARG_dataset/features_output/sample_run/features_per_minute.csv

Produces:
  - Console metrics table
  - D:/ARG_dataset/features_output/results/rain_gauge_results.png
  - D:/ARG_dataset/features_output/results/metrics_summary.csv
"""

import os, sys, time, warnings
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
warnings.filterwarnings("ignore")

# ─── CONFIG ──────────────────────────────────────────────────────────────────
FULL_CSV   = r"D:\ARG_dataset\features_output\features_per_minute.csv"
SAMPLE_CSV = r"D:\ARG_dataset\features_output\sample_run\features_per_minute.csv"
OUT_DIR    = r"D:\ARG_dataset\features_output\results"

TRAIN_RATIO   = 0.75          # chronological split
MIN_SAMPLES   = 10            # abort if fewer labeled rows
RANDOM_STATE  = 42

# ─── Colors (dark theme, matches existing project style) ─────────────────────
DARK, CARD = "#0d1117", "#161b22"
ACCENT, GREEN, RED, AMBER, GRAY, WHITE = \
    "#58a6ff", "#3fb950", "#f85149", "#d29922", "#8b949e", "#e6edf3"

os.makedirs(OUT_DIR, exist_ok=True)

def log(msg): print(msg, flush=True)

# ═══════════════════════════════════════════════════════════════════════════
#  1. Load data
# ═══════════════════════════════════════════════════════════════════════════
log("=" * 65)
log("  ACOUSTIC RAIN GAUGE — MODEL TRAINING & EVALUATION")
log("=" * 65)

if os.path.exists(FULL_CSV):
    csv_path = FULL_CSV
    log(f"\n[1] Using FULL feature CSV: {FULL_CSV}")
else:
    csv_path = SAMPLE_CSV
    log(f"\n[1] Full CSV not ready — using SAMPLE: {SAMPLE_CSV}")

df = pd.read_csv(csv_path)
df["minute_ts"] = pd.to_datetime(df["minute_ts"])
df = df.sort_values("minute_ts").reset_index(drop=True)

log(f"    Total rows loaded       : {len(df)}")
log(f"    Columns                 : {len(df.columns)}")
log(f"    Time span               : {df['minute_ts'].min()} -> {df['minute_ts'].max()}")

# Drop rows without a target
df = df.dropna(subset=["reference_mm_hr"]).reset_index(drop=True)
log(f"    Rows with label         : {len(df)}")

if len(df) < MIN_SAMPLES:
    log(f"\nERROR: Only {len(df)} labeled rows — need at least {MIN_SAMPLES}.")
    sys.exit(1)

# ─── Feature columns ─────────────────────────────────────────────────────────
ENV_COLS  = ["wind_speed", "wind_direction", "temperature", "humidity", "pressure"]
DROP_COLS = ["minute_ts", "reference_mm_hr"] + ENV_COLS
FEAT_COLS = [c for c in df.columns if c not in DROP_COLS]

log(f"    Acoustic feature cols   : {len(FEAT_COLS)}")
log(f"    Environmental cols      : {sum(df[c].notna().any() for c in ENV_COLS)} available (of 5)")

X = df[FEAT_COLS].fillna(0).values.astype(np.float32)
y = df["reference_mm_hr"].values.astype(np.float32)

log(f"\n    Target (reference_mm_hr) stats:")
log(f"      min={y.min():.3f}  max={y.max():.3f}  mean={y.mean():.3f}  std={y.std():.3f}")
log(f"      % zero = {(y == 0).mean()*100:.1f}%")

# ═══════════════════════════════════════════════════════════════════════════
#  2. Train / Test split (chronological)
# ═══════════════════════════════════════════════════════════════════════════
split_idx = max(1, int(len(df) * TRAIN_RATIO))
X_train, X_test = X[:split_idx], X[split_idx:]
y_train, y_test = y[:split_idx], y[split_idx:]
ts_train = df["minute_ts"].values[:split_idx]
ts_test  = df["minute_ts"].values[split_idx:]

log(f"\n[2] Chronological train/test split ({TRAIN_RATIO:.0%} / {1-TRAIN_RATIO:.0%})")
log(f"    Train : {len(y_train)} samples  ({pd.Timestamp(ts_train[0])} -> {pd.Timestamp(ts_train[-1])})")
log(f"    Test  : {len(y_test)} samples  ({pd.Timestamp(ts_test[0])} -> {pd.Timestamp(ts_test[-1])})")

# ─── Scale ────────────────────────────────────────────────────────────────────
from sklearn.preprocessing import StandardScaler
scaler    = StandardScaler()
X_tr_sc   = scaler.fit_transform(X_train)
X_te_sc   = scaler.transform(X_test)

# ═══════════════════════════════════════════════════════════════════════════
#  3. Model zoo
# ═══════════════════════════════════════════════════════════════════════════
from sklearn.linear_model import Ridge
from sklearn.cross_decomposition import PLSRegression
from sklearn.svm import SVR
from sklearn.neural_network import MLPRegressor
from sklearn.ensemble import RandomForestRegressor, GradientBoostingRegressor
from sklearn.metrics import mean_squared_error, mean_absolute_error, r2_score

# Target transforms
def transform_y(y, t):
    if t == "log1p": return np.log1p(y)
    if t == "sqrt":  return np.sqrt(np.clip(y, 0, None))
    return y

def invert_y(yp, t):
    if t == "log1p": return np.clip(np.expm1(yp), 0, None)
    if t == "sqrt":  return np.clip(np.square(yp), 0, None)
    return np.clip(yp, 0, None)

n_pls = min(10, X_tr_sc.shape[1], len(y_train) - 1)

MODELS = {
    "Baseline (mean)":  (None,                                           "none"),
    "Ridge":            (Ridge(alpha=10.0),                              "log1p"),
    "PLS":              (PLSRegression(n_components=n_pls),              "log1p"),
    "SVR-linear":       (SVR(kernel="linear", C=2.0, epsilon=0.1),       "log1p"),
    "Random Forest":    (RandomForestRegressor(n_estimators=200,
                            max_depth=8, min_samples_leaf=3,
                            random_state=RANDOM_STATE, n_jobs=-1),       "sqrt"),
    "Gradient Boost":   (GradientBoostingRegressor(n_estimators=300,
                            learning_rate=0.05, max_depth=4,
                            subsample=0.7, random_state=RANDOM_STATE),   "log1p"),
    "MLP":              (MLPRegressor(hidden_layer_sizes=(128, 64, 32),
                            alpha=2.0, max_iter=1000,
                            random_state=RANDOM_STATE),                  "sqrt"),
}

log(f"\n[3] Training {len(MODELS)} models...")

results   = {}
preds_tr  = {}
preds_te  = {}
rf_fi     = None   # feature importances for RF

for name, (model, trans) in MODELS.items():
    t0 = time.time()

    if name == "Baseline (mean)":
        mu = y_train.mean()
        yp_tr = np.full_like(y_train, mu)
        yp_te = np.full_like(y_test,  mu)
    else:
        y_tr_t = transform_y(y_train, trans)
        model.fit(X_tr_sc, y_tr_t)
        yp_tr_t = model.predict(X_tr_sc)
        yp_te_t = model.predict(X_te_sc)
        # PLS returns 2-D
        if hasattr(yp_tr_t, "ndim") and yp_tr_t.ndim > 1:
            yp_tr_t = yp_tr_t.ravel()
            yp_te_t = yp_te_t.ravel()
        yp_tr = invert_y(yp_tr_t, trans)
        yp_te = invert_y(yp_te_t, trans)
        if name == "Random Forest":
            rf_fi = model.feature_importances_

    preds_tr[name] = yp_tr
    preds_te[name] = yp_te

    r2_tr = r2_score(y_train, yp_tr) if len(y_train) > 1 else float("nan")
    r2_te = r2_score(y_test,  yp_te) if len(y_test)  > 1 else float("nan")

    results[name] = {
        "RMSE_train": float(np.sqrt(mean_squared_error(y_train, yp_tr))),
        "RMSE_test":  float(np.sqrt(mean_squared_error(y_test,  yp_te))),
        "MAE_test":   float(mean_absolute_error(y_test, yp_te)),
        "R2_train":   float(r2_tr),
        "R2_test":    float(r2_te),
        "time_s":     time.time() - t0,
    }
    r = results[name]
    log(f"    {name:<22}  RMSE_tr={r['RMSE_train']:.3f}  "
        f"RMSE_te={r['RMSE_test']:.3f}  MAE={r['MAE_test']:.3f}  "
        f"R2={r['R2_test']:.3f}  [{r['time_s']:.1f}s]")

# ─── Ensembles ────────────────────────────────────────────────────────────────
ensemble_sets = {
    "Ensemble-Top3": ["Random Forest", "Gradient Boost", "MLP"],
    "Ensemble-All":  [n for n in MODELS if n != "Baseline (mean)"],
}
for ename, members in ensemble_sets.items():
    available = [m for m in members if m in preds_te]
    if len(available) < 2:
        continue
    yp_tr_e = np.mean([preds_tr[m] for m in available], axis=0)
    yp_te_e = np.mean([preds_te[m] for m in available], axis=0)
    preds_tr[ename] = yp_tr_e
    preds_te[ename] = yp_te_e
    results[ename] = {
        "RMSE_train": float(np.sqrt(mean_squared_error(y_train, yp_tr_e))),
        "RMSE_test":  float(np.sqrt(mean_squared_error(y_test,  yp_te_e))),
        "MAE_test":   float(mean_absolute_error(y_test,  yp_te_e)),
        "R2_train":   float(r2_score(y_train, yp_tr_e)),
        "R2_test":    float(r2_score(y_test,  yp_te_e)),
        "time_s":     0.0,
    }
    r = results[ename]
    log(f"    {ename:<22}  RMSE_tr={r['RMSE_train']:.3f}  "
        f"RMSE_te={r['RMSE_test']:.3f}  MAE={r['MAE_test']:.3f}  "
        f"R2={r['R2_test']:.3f}  [ensemble]")

# ─── Best model ───────────────────────────────────────────────────────────────
non_base = {k: v for k, v in results.items() if k != "Baseline (mean)"}
best_name = max(non_base, key=lambda k: results[k]["R2_test"])
best_pred = preds_te[best_name]
log(f"\n    * Best model: {best_name}  (R2={results[best_name]['R2_test']:.4f})")

# ═══════════════════════════════════════════════════════════════════════════
#  4. Per-intensity breakdown
# ═══════════════════════════════════════════════════════════════════════════
log(f"\n[4] Error breakdown by rainfall intensity ({best_name})")
INTENSITY = [
    (0.0,  0.1,  "No rain (0)"),
    (0.1,  5.0,  "Trace (<5 mm/hr)"),
    (5.0,  10.0, "Light (5–10)"),
    (10.0, 20.0, "Moderate (10–20)"),
    (20.0, 40.0, "Heavy (20–40)"),
    (40.0, 999,  "Very heavy (>40)"),
]
intensity_rows = []
for lo, hi, label in INTENSITY:
    mask = (y_test >= lo) & (y_test < hi)
    n = mask.sum()
    if n == 0:
        continue
    rmse_c = float(np.sqrt(mean_squared_error(y_test[mask], best_pred[mask])))
    mae_c  = float(mean_absolute_error(y_test[mask], best_pred[mask]))
    log(f"    {label:<25} (n={n:4d})  RMSE={rmse_c:.3f}  MAE={mae_c:.3f}")
    intensity_rows.append({"category": label, "n": n, "RMSE": rmse_c, "MAE": mae_c})

# ═══════════════════════════════════════════════════════════════════════════
#  5. Save metrics CSV
# ═══════════════════════════════════════════════════════════════════════════
df_res = pd.DataFrame(results).T.reset_index().rename(columns={"index": "Model"})
csv_out = os.path.join(OUT_DIR, "metrics_summary.csv")
df_res.to_csv(csv_out, index=False)
log(f"\n[5] Metrics CSV -> {csv_out}")

# ═══════════════════════════════════════════════════════════════════════════
#  6. Plots
# ═══════════════════════════════════════════════════════════════════════════
log("\n[6] Generating result plots...")

plt.rcParams.update({
    "figure.facecolor": DARK, "axes.facecolor": CARD,
    "axes.edgecolor": GRAY,   "axes.labelcolor": WHITE,
    "xtick.color": GRAY,      "ytick.color": GRAY,
    "text.color": WHITE,      "grid.color": "#21262d",
    "grid.linewidth": 0.6,    "font.family": "DejaVu Sans",
    "font.size": 10,
})

names    = list(results.keys())
n_models = len(names)

fig = plt.figure(figsize=(22, 28), facecolor=DARK)
fig.suptitle(
    f"Acoustic Rain Gauge — Full Feature Pipeline Results\n"
    f"Best: {best_name}  |  "
    f"RMSE={results[best_name]['RMSE_test']:.3f} mm/hr  "
    f"MAE={results[best_name]['MAE_test']:.3f} mm/hr  "
    f"R2={results[best_name]['R2_test']:.3f}",
    fontsize=17, fontweight="bold", color=WHITE, y=0.99,
)
gs = gridspec.GridSpec(5, 3, figure=fig, hspace=0.52, wspace=0.38,
                       left=0.07, right=0.97, top=0.95, bottom=0.03)

x = np.arange(n_models)
w = 0.35

# ── Plot 1: RMSE comparison ──────────────────────────────────────────────
ax1 = fig.add_subplot(gs[0, 0])
b1 = ax1.bar(x - w/2, [results[n]["RMSE_train"] for n in names], w,
             label="Train", color=ACCENT, alpha=0.85, zorder=3)
b2 = ax1.bar(x + w/2, [results[n]["RMSE_test"]  for n in names], w,
             label="Test",  color=RED, alpha=0.85, zorder=3)
ax1.set_xticks(x); ax1.set_xticklabels(names, fontsize=7, rotation=30, ha="right")
ax1.set_ylabel("RMSE (mm/hr)"); ax1.set_title("Train vs Test RMSE", color=WHITE)
ax1.legend(fontsize=8); ax1.grid(axis="y", zorder=0)

# ── Plot 2: MAE comparison ───────────────────────────────────────────────
ax2 = fig.add_subplot(gs[0, 1])
cols_mae = [GREEN if results[n]["MAE_test"] <= results["Baseline (mean)"]["MAE_test"] * 0.9
            else RED for n in names]
b3 = ax2.bar(names, [results[n]["MAE_test"] for n in names],
             color=cols_mae, alpha=0.85, zorder=3)
ax2.set_xticks(range(n_models))
ax2.set_xticklabels(names, fontsize=7, rotation=30, ha="right")
ax2.set_ylabel("MAE (mm/hr)"); ax2.set_title("Test MAE — All Models", color=WHITE)
ax2.grid(axis="y", zorder=0)
for b, n in zip(b3, names):
    ax2.text(b.get_x() + b.get_width()/2, b.get_height() + 0.02,
             f"{results[n]['MAE_test']:.2f}", ha="center", va="bottom",
             fontsize=7, color=WHITE)

# ── Plot 3: R2 scores ────────────────────────────────────────────────────
ax3 = fig.add_subplot(gs[0, 2])
r2s = [results[n]["R2_test"] for n in names]
cols_r2 = [GREEN if r >= 0.7 else (ACCENT if r >= 0.4 else RED) for r in r2s]
b4 = ax3.bar(names, r2s, color=cols_r2, alpha=0.85, zorder=3)
ax3.axhline(0, color=GRAY, lw=0.8, ls="--")
ax3.set_xticks(range(n_models))
ax3.set_xticklabels(names, fontsize=7, rotation=30, ha="right")
ax3.set_ylabel("R2"); ax3.set_title("R2 Score (test set)", color=WHITE)
ax3.grid(axis="y", zorder=0)
for b, r in zip(b4, r2s):
    ax3.text(b.get_x() + b.get_width()/2,
             max(r + 0.01, 0.02 if r >= 0 else r - 0.05),
             f"{r:.3f}", ha="center", va="bottom", fontsize=7, color=WHITE)

# ── Plot 4: Predicted vs Actual (best model) ─────────────────────────────
ax4 = fig.add_subplot(gs[1, 0:2])
sc4 = ax4.scatter(y_test, best_pred, c=y_test, cmap="plasma",
                  s=60, alpha=0.65, edgecolors="none", zorder=3)
lim = max(y_test.max(), best_pred.max()) * 1.05
ax4.plot([0, lim], [0, lim], "--", color=GREEN, lw=1.8, label="Perfect fit")
ax4.set_xlabel("Actual Rainfall (mm/hr)", fontsize=11)
ax4.set_ylabel("Predicted Rainfall (mm/hr)", fontsize=11)
ax4.set_title(f"Predicted vs Actual — {best_name}", fontsize=12, color=WHITE)
ax4.legend(fontsize=9); ax4.grid(zorder=0)
plt.colorbar(sc4, ax=ax4, label="Actual (mm/hr)")
ax4.text(0.04, 0.92,
         f"RMSE={results[best_name]['RMSE_test']:.3f}  "
         f"MAE={results[best_name]['MAE_test']:.3f}  "
         f"R2={results[best_name]['R2_test']:.3f}",
         transform=ax4.transAxes, fontsize=10, color=ACCENT,
         bbox=dict(boxstyle="round", facecolor=CARD, edgecolor=ACCENT, alpha=0.9))

# ── Plot 5: Residuals ────────────────────────────────────────────────────
ax5 = fig.add_subplot(gs[1, 2])
residuals = y_test - best_pred
ax5.scatter(best_pred, residuals, c=np.abs(residuals), cmap="RdYlGn_r",
            s=40, alpha=0.65, edgecolors="none", zorder=3)
ax5.axhline(0, color=GREEN, lw=1.3, ls="--")
ax5.set_xlabel("Predicted (mm/hr)"); ax5.set_ylabel("Residual (actual - pred)")
ax5.set_title("Residual Plot", color=WHITE); ax5.grid(zorder=0)
ax5.text(0.05, 0.05, f"Bias={residuals.mean():.3f} mm/hr",
         transform=ax5.transAxes, fontsize=9, color=AMBER)

# ── Plot 6: Time-series on test set ─────────────────────────────────────
ax6 = fig.add_subplot(gs[2, :])
xidx = np.arange(len(y_test))
ax6.fill_between(xidx, 0, y_test, alpha=0.15, color=ACCENT)
ax6.plot(xidx, y_test,   "o-", color=ACCENT, ms=4, lw=1.3, label="Actual (mm/hr)")
ax6.plot(xidx, best_pred,"s--", color=RED,   ms=4, lw=1.3, label=f"Predicted ({best_name})")
ax6.fill_between(xidx, best_pred, y_test, alpha=0.12, color=RED, label="Error region")
ax6.set_xlabel("Test Sample (chronological)", fontsize=11)
ax6.set_ylabel("Rainfall (mm/hr)", fontsize=11)
ax6.set_title(f"Time Series: Actual vs Predicted on Test Set (n={len(y_test)})",
              fontsize=12, color=WHITE)
ax6.legend(ncol=3, fontsize=9); ax6.grid(zorder=0)

# ── Plot 7: Per-intensity RMSE bar ───────────────────────────────────────
ax7 = fig.add_subplot(gs[3, 0:2])
if intensity_rows:
    int_df = pd.DataFrame(intensity_rows)
    bar_c  = plt.cm.RdYlGn_r(np.linspace(0.1, 0.9, len(int_df)))
    bars = ax7.bar(int_df["category"], int_df["RMSE"], color=bar_c, alpha=0.85, zorder=3)
    ax7.set_ylabel("RMSE (mm/hr)")
    ax7.set_title("RMSE by Rainfall Intensity Class", color=WHITE)
    ax7.set_xticklabels(int_df["category"], fontsize=8, rotation=20, ha="right")
    ax7.grid(axis="y", zorder=0)
    for bar, row in zip(bars, int_df.itertuples()):
        ax7.text(bar.get_x() + bar.get_width()/2, bar.get_height() + 0.05,
                 f"n={row.n}", ha="center", va="bottom", fontsize=8, color=WHITE)

# ── Plot 8: Residual histogram ───────────────────────────────────────────
ax8 = fig.add_subplot(gs[3, 2])
ax8.hist(residuals, bins=20, color=AMBER, alpha=0.85, edgecolor=DARK, zorder=3)
ax8.axvline(0, color=WHITE, lw=1.5, ls="--")
ax8.axvline(residuals.mean(), color=RED, lw=1.2, label=f"Bias={residuals.mean():.3f}")
ax8.axvline( residuals.std(), color=ACCENT, lw=1.2, ls=":",
             label=f"sigma={residuals.std():.3f}")
ax8.axvline(-residuals.std(), color=ACCENT, lw=1.2, ls=":")
ax8.set_xlabel("Residual (mm/hr)"); ax8.set_ylabel("Count")
ax8.set_title("Residual Distribution", color=WHITE)
ax8.legend(fontsize=8); ax8.grid(zorder=0)

# ── Plot 9: Feature importance (RF) ─────────────────────────────────────
ax9 = fig.add_subplot(gs[4, :])
if rf_fi is not None:
    top_k   = min(30, len(FEAT_COLS))
    top_i   = np.argsort(rf_fi)[::-1][:top_k]
    top_fi  = rf_fi[top_i]
    top_fn  = [FEAT_COLS[i] for i in top_i]
    cols_fi = plt.cm.viridis(np.linspace(0.2, 0.9, top_k))
    ax9.barh(range(top_k), top_fi[::-1], color=cols_fi[::-1], alpha=0.9, zorder=3)
    ax9.set_yticks(range(top_k))
    ax9.set_yticklabels(top_fn[::-1], fontsize=8)
    ax9.set_xlabel("Feature Importance Score")
    ax9.set_title(f"Top {top_k} Feature Importances (Random Forest)", color=WHITE)
    ax9.grid(axis="x", zorder=0)
else:
    ax9.text(0.5, 0.5, "Feature importance not available",
             ha="center", va="center", transform=ax9.transAxes, color=GRAY)

plot_path = os.path.join(OUT_DIR, "rain_gauge_results.png")
fig.savefig(plot_path, dpi=150, bbox_inches="tight", facecolor=DARK)
plt.close(fig)
log(f"    Plot saved -> {plot_path}")

# ═══════════════════════════════════════════════════════════════════════════
#  7. Final summary table
# ═══════════════════════════════════════════════════════════════════════════
log("\n" + "=" * 65)
log("  FINAL RESULTS SUMMARY")
log("=" * 65)
log(f"\n  {'Model':<22}  {'RMSE_tr':>8}  {'RMSE_te':>8}  {'MAE_te':>7}  {'R2_te':>7}  {'Time':>6}")
log(f"  {'-'*22}  {'-'*8}  {'-'*8}  {'-'*7}  {'-'*7}  {'-'*6}")
for n in names + list(ensemble_sets.keys()):
    if n not in results:
        continue
    r = results[n]
    t = f"{r['time_s']:.1f}s" if r['time_s'] > 0 else "ens."
    log(f"  {n:<22}  {r['RMSE_train']:8.4f}  {r['RMSE_test']:8.4f}  "
        f"{r['MAE_test']:7.4f}  {r['R2_test']:7.4f}  {t:>6}")

log(f"\n  Winner  : {best_name}")
log(f"  RMSE    : {results[best_name]['RMSE_test']:.4f} mm/hr")
log(f"  MAE     : {results[best_name]['MAE_test']:.4f} mm/hr")
log(f"  R2      : {results[best_name]['R2_test']:.4f}")
log(f"\n  Outputs : {OUT_DIR}")
log(f"  Plot    : {plot_path}")
log(f"  Metrics : {csv_out}")
log("=" * 65)
log("DONE.")
