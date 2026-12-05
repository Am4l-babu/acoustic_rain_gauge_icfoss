"""
rain_mm_analysis.py
====================
Analyses rainfall prediction accuracy in mm (accumulation),
not just mm/hr (rate). Converts per-minute predictions to mm,
computes cumulative totals, and shows event-level accuracy.
"""

import os, sys, time, warnings
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
warnings.filterwarnings("ignore")

FULL_CSV     = r"D:\ARG_dataset\features_output\features_per_minute.csv"
OUT_DIR      = r"D:\ARG_dataset\features_output\results_mm"
RANDOM_STATE = 42
TRAIN_RATIO  = 0.75

DARK, CARD = "#0d1117", "#161b22"
ACCENT, GREEN, RED, AMBER, GRAY, WHITE = \
    "#58a6ff", "#3fb950", "#f85149", "#d29922", "#8b949e", "#e6edf3"

os.makedirs(OUT_DIR, exist_ok=True)
def log(msg): print(msg, flush=True)

from sklearn.preprocessing import StandardScaler
from sklearn.metrics import mean_squared_error, mean_absolute_error, r2_score

# ─── Load + feature engineering (same as v2) ─────────────────────────────
log("="*65)
log("  RAINFALL mm ACCUMULATION ANALYSIS")
log("="*65)

df = pd.read_csv(FULL_CSV)
df["minute_ts"] = pd.to_datetime(df["minute_ts"])
df = df.sort_values("minute_ts").reset_index(drop=True)
df = df.dropna(subset=["reference_mm_hr"]).reset_index(drop=True)

ACOUSTIC_COLS = [c for c in ["drop_count","mean_energy","p25_amplitude",
    "p50_amplitude","p75_amplitude","p95_amplitude",
    "iat_mean","iat_std","mean_dominant_freq"] if c in df.columns]

for lag in [1, 2, 3]:
    for col in ACOUSTIC_COLS:
        df[f"{col}_lag{lag}"] = df[col].shift(lag)
for col in ["p75_amplitude","p95_amplitude","drop_count","mean_energy"]:
    if col in df.columns:
        df[f"{col}_roll3_mean"] = df[col].rolling(3, min_periods=1).mean()
        df[f"{col}_roll3_std"]  = df[col].rolling(3, min_periods=1).std().fillna(0)

df = df.dropna(subset=[c for c in df.columns if "_lag1" in c]).reset_index(drop=True)
df = df.fillna(0)

ENV_COLS  = ["wind_speed","wind_direction","temperature","humidity","pressure"]
SKIP_COLS = ["minute_ts","reference_mm_hr"] + ENV_COLS
FEAT_COLS = [c for c in df.columns if c not in SKIP_COLS]

X = df[FEAT_COLS].values.astype(np.float32)
y_mmhr = df["reference_mm_hr"].values.astype(np.float32)

# Convert mm/hr → mm per minute
# 1 minute = 1/60 hour → mm = mm_hr / 60
y_mm = y_mmhr / 60.0

split_idx   = int(len(df) * TRAIN_RATIO)
X_train     = X[:split_idx];  X_test  = X[split_idx:]
y_tr_mmhr   = y_mmhr[:split_idx]; y_te_mmhr = y_mmhr[split_idx:]
y_tr_mm     = y_mm[:split_idx];   y_te_mm   = y_mm[split_idx:]
ts_test     = df["minute_ts"].values[split_idx:]

scaler = StandardScaler()
X_tr_sc = scaler.fit_transform(X_train)
X_te_sc = scaler.transform(X_test)

log(f"\n  Train: {len(y_tr_mmhr)} minutes  |  Test: {len(y_te_mmhr)} minutes")
log(f"  Test period: {pd.Timestamp(ts_test[0])} -> {pd.Timestamp(ts_test[-1])}")
log(f"  Actual total rainfall in TEST: {y_te_mm.sum():.2f} mm")

# ─── Train best model (Tuned XGBoost from v2) ────────────────────────────
import xgboost as xgb
log(f"\n  Training Tuned-XGBoost (best params from Optuna)...")
t0 = time.time()

# Best params from v2 Optuna run
model = xgb.XGBRegressor(
    n_estimators=702, learning_rate=0.01729, max_depth=5,
    subsample=0.6484, colsample_bytree=0.9269,
    reg_alpha=3.156, reg_lambda=0.2149,
    objective="reg:squarederror",
    random_state=RANDOM_STATE, n_jobs=-1, verbosity=0
)
model.fit(X_tr_sc, np.log1p(y_tr_mmhr))
yp_mmhr = np.clip(np.expm1(model.predict(X_te_sc)), 0, None)
yp_mm   = yp_mmhr / 60.0   # convert to mm per minute

log(f"  Training done in {time.time()-t0:.1f}s")

# ═══════════════════════════════════════════════════════════════════════════
#  ACCURACY in mm/hr
# ═══════════════════════════════════════════════════════════════════════════
log(f"\n{'='*65}")
log(f"  ACCURACY IN mm/hr (RATE)")
log(f"{'='*65}")
log(f"  RMSE : {np.sqrt(mean_squared_error(y_te_mmhr, yp_mmhr)):.3f} mm/hr")
log(f"  MAE  : {mean_absolute_error(y_te_mmhr, yp_mmhr):.3f} mm/hr")
log(f"  R2   : {r2_score(y_te_mmhr, yp_mmhr):.4f}")

# ═══════════════════════════════════════════════════════════════════════════
#  ACCURACY in mm (per-minute accumulation)
# ═══════════════════════════════════════════════════════════════════════════
log(f"\n{'='*65}")
log(f"  ACCURACY IN mm (PER-MINUTE ACCUMULATION)")
log(f"{'='*65}")
rmse_mm  = np.sqrt(mean_squared_error(y_te_mm, yp_mm))
mae_mm   = mean_absolute_error(y_te_mm, yp_mm)
r2_mm    = r2_score(y_te_mm, yp_mm)
log(f"  RMSE : {rmse_mm:.4f} mm/min")
log(f"  MAE  : {mae_mm:.4f} mm/min")
log(f"  R2   : {r2_mm:.4f}")

# ═══════════════════════════════════════════════════════════════════════════
#  CUMULATIVE RAINFALL TOTAL
# ═══════════════════════════════════════════════════════════════════════════
log(f"\n{'='*65}")
log(f"  CUMULATIVE RAINFALL TOTALS")
log(f"{'='*65}")
actual_total = y_te_mm.sum()
pred_total   = yp_mm.sum()
error_total  = pred_total - actual_total
pct_error    = abs(error_total) / (actual_total + 1e-6) * 100

log(f"  Actual total rainfall  : {actual_total:.2f} mm")
log(f"  Predicted total        : {pred_total:.2f} mm")
log(f"  Absolute error         : {abs(error_total):.2f} mm")
log(f"  Percentage error       : {pct_error:.1f}%")
log(f"  Bias (over/under)      : {'over-predicts' if error_total > 0 else 'under-predicts'} by {abs(error_total):.2f} mm")

# ─── Hourly accumulation accuracy ─────────────────────────────────────────
log(f"\n  Hourly accumulation accuracy:")
ts_series = pd.Series(ts_test)
df_test = pd.DataFrame({
    "ts":       ts_test,
    "actual_mm": y_te_mm,
    "pred_mm":   yp_mm
})
df_test["ts"] = pd.to_datetime(df_test["ts"])
df_test["hour"] = df_test["ts"].dt.floor("h")
hourly = df_test.groupby("hour")[["actual_mm","pred_mm"]].sum()
hourly["error_mm"]  = hourly["pred_mm"] - hourly["actual_mm"]
hourly["pct_error"] = (hourly["error_mm"].abs() /
                       (hourly["actual_mm"] + 1e-6) * 100).clip(0, 200)

log(f"  {'Hour':<22} {'Actual':>8} {'Pred':>8} {'Error':>8} {'%Err':>7}")
log(f"  {'-'*22} {'-'*8} {'-'*8} {'-'*8} {'-'*7}")
for h, row in hourly.iterrows():
    flag = "  " if abs(row["error_mm"]) < 1 else (" <" if row["error_mm"] < 0 else " >")
    log(f"  {str(h):<22} {row['actual_mm']:8.2f} {row['pred_mm']:8.2f} "
        f"{row['error_mm']:+8.2f}{flag}  ({row['pct_error']:.0f}%)")

rain_hours = hourly[hourly["actual_mm"] > 0.1]
log(f"\n  Rain-only hours:")
log(f"    Count            : {len(rain_hours)}")
log(f"    Mean abs error   : {rain_hours['error_mm'].abs().mean():.2f} mm/hr")
log(f"    Mean % error     : {rain_hours['pct_error'].mean():.1f}%")
log(f"    Best hour error  : {rain_hours['error_mm'].abs().min():.2f} mm")
log(f"    Worst hour error : {rain_hours['error_mm'].abs().max():.2f} mm")

# ─── Per-intensity accuracy in mm ────────────────────────────────────────
log(f"\n  Per-intensity accuracy (in mm/min):")
INTENSITY = [
    (0.0,  0.1/60,  "No rain (0 mm/hr)"),
    (0.1/60, 5/60,  "Trace (<5 mm/hr)"),
    (5/60,  10/60,  "Light (5-10 mm/hr)"),
    (10/60, 20/60,  "Moderate (10-20 mm/hr)"),
    (20/60, 40/60,  "Heavy (20-40 mm/hr)"),
    (40/60, 999,    "Very Heavy (>40 mm/hr)"),
]
log(f"  {'Category':<25} {'n':>5} {'RMSE mm/min':>12} {'MAE mm/min':>11} {'Equiv mm/hr RMSE':>18}")
log(f"  {'-'*25} {'-'*5} {'-'*12} {'-'*11} {'-'*18}")
for lo, hi, label in INTENSITY:
    mask = (y_te_mm >= lo) & (y_te_mm < hi)
    n = mask.sum()
    if n == 0: continue
    rmse_c = float(np.sqrt(mean_squared_error(y_te_mm[mask], yp_mm[mask])))
    mae_c  = float(mean_absolute_error(y_te_mm[mask], yp_mm[mask]))
    log(f"  {label:<25} {n:5d} {rmse_c:12.4f} {mae_c:11.4f} {rmse_c*60:18.3f}")

# ═══════════════════════════════════════════════════════════════════════════
#  PLOTS
# ═══════════════════════════════════════════════════════════════════════════
plt.rcParams.update({
    "figure.facecolor": DARK, "axes.facecolor": CARD,
    "axes.edgecolor": GRAY,   "axes.labelcolor": WHITE,
    "xtick.color": GRAY,      "ytick.color": GRAY,
    "text.color": WHITE,      "grid.color": "#21262d",
    "grid.linewidth": 0.6,    "font.family": "DejaVu Sans", "font.size": 10,
})

fig = plt.figure(figsize=(22, 26), facecolor=DARK)
fig.suptitle(
    f"Acoustic Rain Gauge — Rainfall Accumulation (mm) Analysis\n"
    f"Actual total: {actual_total:.2f} mm  |  "
    f"Predicted: {pred_total:.2f} mm  |  "
    f"Error: {abs(error_total):.2f} mm ({pct_error:.1f}%)",
    fontsize=16, fontweight="bold", color=WHITE, y=0.99,
)
gs = gridspec.GridSpec(5, 2, figure=fig, hspace=0.50, wspace=0.35,
                       left=0.07, right=0.97, top=0.95, bottom=0.03)

# Plot 1: Per-minute mm prediction scatter
ax1 = fig.add_subplot(gs[0, 0])
sc = ax1.scatter(y_te_mm, yp_mm, c=y_te_mm*60, cmap="plasma",
                 s=40, alpha=0.55, edgecolors="none", zorder=3)
lim = max(y_te_mm.max(), yp_mm.max()) * 1.05
ax1.plot([0, lim], [0, lim], "--", color=GREEN, lw=1.8, label="Perfect fit")
ax1.set_xlabel("Actual (mm/min)"); ax1.set_ylabel("Predicted (mm/min)")
ax1.set_title("Per-Minute: Predicted vs Actual (mm/min)", color=WHITE)
plt.colorbar(sc, ax=ax1, label="Actual rate (mm/hr)")
ax1.text(0.04, 0.92, f"RMSE={rmse_mm:.4f} mm/min\nMAE={mae_mm:.4f}\nR2={r2_mm:.4f}",
         transform=ax1.transAxes, fontsize=9, color=ACCENT,
         bbox=dict(boxstyle="round", facecolor=CARD, edgecolor=ACCENT, alpha=0.9))
ax1.legend(fontsize=8); ax1.grid(zorder=0)

# Plot 2: Residuals in mm
ax2 = fig.add_subplot(gs[0, 1])
res_mm = y_te_mm - yp_mm
ax2.scatter(yp_mm, res_mm, c=np.abs(res_mm)*60, cmap="RdYlGn_r",
            s=35, alpha=0.6, edgecolors="none", zorder=3)
ax2.axhline(0, color=GREEN, lw=1.3, ls="--")
ax2.set_xlabel("Predicted (mm/min)"); ax2.set_ylabel("Residual (mm/min)")
ax2.set_title("Residuals in mm/min", color=WHITE); ax2.grid(zorder=0)
ax2.text(0.05, 0.05, f"Bias={res_mm.mean():.4f} mm/min",
         transform=ax2.transAxes, fontsize=9, color=AMBER)

# Plot 3: Cumulative rainfall curve
ax3 = fig.add_subplot(gs[1, :])
cum_actual = np.cumsum(y_te_mm)
cum_pred   = np.cumsum(yp_mm)
xi = np.arange(len(y_te_mm))
ax3.plot(xi, cum_actual, "-",  color=ACCENT, lw=2.5, label=f"Actual cumulative (total={actual_total:.2f} mm)")
ax3.plot(xi, cum_pred,   "--", color=RED,    lw=2.0, label=f"Predicted cumulative (total={pred_total:.2f} mm)")
ax3.fill_between(xi, cum_actual, cum_pred, alpha=0.15, color=RED, label=f"Cumulative error ({abs(error_total):.2f} mm)")
ax3.set_xlabel("Test Sample (chronological)", fontsize=11)
ax3.set_ylabel("Cumulative Rainfall (mm)", fontsize=11)
ax3.set_title(f"Cumulative Rainfall — Actual vs Predicted ({pct_error:.1f}% total error)", color=WHITE, fontsize=13)
ax3.legend(fontsize=10); ax3.grid(zorder=0)
ax3.text(0.01, 0.92, f"Total error: {abs(error_total):.2f} mm ({pct_error:.1f}%)",
         transform=ax3.transAxes, fontsize=11, color=AMBER,
         bbox=dict(boxstyle="round", facecolor=CARD, edgecolor=AMBER, alpha=0.9))

# Plot 4: Per-minute time series in mm
ax4 = fig.add_subplot(gs[2, :])
ax4.fill_between(xi, 0, y_te_mm, alpha=0.2, color=ACCENT)
ax4.plot(xi, y_te_mm, "-",  color=ACCENT, lw=1.2, ms=2, label="Actual (mm/min)")
ax4.plot(xi, yp_mm,   "--", color=RED,    lw=1.2, ms=2, label="Predicted (mm/min)")
ax4.fill_between(xi, yp_mm, y_te_mm, alpha=0.15, color=RED)
ax4.set_xlabel("Test Sample (chronological)")
ax4.set_ylabel("Rainfall (mm/min)")
ax4.set_title("Per-Minute Rainfall: Actual vs Predicted", color=WHITE, fontsize=12)
ax4.legend(fontsize=9); ax4.grid(zorder=0)

# Plot 5: Hourly accumulation bar chart
ax5 = fig.add_subplot(gs[3, :])
if len(hourly) > 0:
    x_h = np.arange(len(hourly))
    w   = 0.38
    ax5.bar(x_h - w/2, hourly["actual_mm"], w, color=ACCENT, alpha=0.85,
            label="Actual (mm/hr)", zorder=3)
    ax5.bar(x_h + w/2, hourly["pred_mm"],   w, color=RED,   alpha=0.85,
            label="Predicted (mm/hr)", zorder=3)
    hlabels = [str(h.strftime("%d-%b %H:%M")) for h in hourly.index]
    ax5.set_xticks(x_h)
    ax5.set_xticklabels(hlabels, rotation=30, ha="right", fontsize=8)
    ax5.set_ylabel("Rainfall (mm per hour)"); ax5.set_title("Hourly Accumulation", color=WHITE)
    ax5.legend(fontsize=9); ax5.grid(axis="y", zorder=0)
    for xi2, (_, row) in zip(x_h, hourly.iterrows()):
        err = row["error_mm"]
        col = RED if abs(err) > 2 else GREEN
        ax5.text(xi2, max(row["actual_mm"], row["pred_mm"]) + 0.02,
                 f"{err:+.2f}", ha="center", va="bottom", fontsize=7, color=col)

# Plot 6: Error distribution in mm
ax6 = fig.add_subplot(gs[4, 0])
ax6.hist(res_mm * 60, bins=25, color=AMBER, alpha=0.85, edgecolor=DARK, zorder=3)
ax6.axvline(0, color=WHITE, lw=1.5, ls="--")
ax6.axvline((res_mm*60).mean(), color=RED, lw=1.2, label=f"Bias={res_mm.mean()*60:.3f} mm/hr")
ax6.axvline( (res_mm*60).std(), color=ACCENT, lw=1.2, ls=":", label=f"sigma={res_mm.std()*60:.3f} mm/hr")
ax6.axvline(-(res_mm*60).std(), color=ACCENT, lw=1.2, ls=":")
ax6.set_xlabel("Residual (mm/hr equivalent)"); ax6.set_ylabel("Count")
ax6.set_title("Residual Distribution (mm/hr)", color=WHITE)
ax6.legend(fontsize=8); ax6.grid(zorder=0)

# Plot 7: Percentage error by hour
ax7 = fig.add_subplot(gs[4, 1])
if len(rain_hours) > 0:
    rain_hours_pct = rain_hours["pct_error"].clip(0, 150)
    cols_h = [GREEN if p < 20 else (AMBER if p < 50 else RED) for p in rain_hours_pct]
    ax7.bar(range(len(rain_hours)), rain_hours_pct.values, color=cols_h, alpha=0.85, zorder=3)
    ax7.axhline(20, color=GREEN, lw=1.2, ls="--", label="20% threshold")
    ax7.axhline(50, color=AMBER, lw=1.2, ls="--", label="50% threshold")
    ax7.set_xlabel("Rain Hour (index)"); ax7.set_ylabel("% Error")
    ax7.set_title("% Error per Rain Hour", color=WHITE)
    ax7.legend(fontsize=8); ax7.grid(axis="y", zorder=0)

plot_path = os.path.join(OUT_DIR, "rain_mm_analysis.png")
fig.savefig(plot_path, dpi=150, bbox_inches="tight", facecolor=DARK)
plt.close(fig)
log(f"\n  Plot -> {plot_path}")
log(f"  Done.")
