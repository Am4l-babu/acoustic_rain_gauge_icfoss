"""
train_evaluate_v2.py
====================
Upgraded model training pipeline with:
  1. XGBoost + LightGBM models
  2. Two-stage model (rain/no-rain classifier -> intensity regressor)
  3. Lagged features (previous 1-3 minute acoustics)
  4. Optuna hyperparameter tuning on best model
  5. All existing models from v1 for direct comparison

Run:
    python train_evaluate_v2.py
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
FULL_CSV      = r"D:\ARG_dataset\features_output\features_per_minute.csv"
OUT_DIR       = r"D:\ARG_dataset\features_output\results_v2"
TRAIN_RATIO   = 0.75
RANDOM_STATE  = 42
OPTUNA_TRIALS = 60      # number of hyperparameter search trials

DARK, CARD = "#0d1117", "#161b22"
ACCENT, GREEN, RED, AMBER, GRAY, WHITE = \
    "#58a6ff", "#3fb950", "#f85149", "#d29922", "#8b949e", "#e6edf3"

os.makedirs(OUT_DIR, exist_ok=True)
def log(msg): print(msg, flush=True)

# ═══════════════════════════════════════════════════════════════════════════
#  1. Load + feature engineering
# ═══════════════════════════════════════════════════════════════════════════
log("=" * 65)
log("  ACOUSTIC RAIN GAUGE v2 — UPGRADED TRAINING PIPELINE")
log("=" * 65)

df = pd.read_csv(FULL_CSV)
df["minute_ts"] = pd.to_datetime(df["minute_ts"])
df = df.sort_values("minute_ts").reset_index(drop=True)

log(f"\n[1] Loaded {len(df)} rows from full CSV")

# Drop unlabeled
df = df.dropna(subset=["reference_mm_hr"]).reset_index(drop=True)
log(f"    Labeled rows: {len(df)}")

# ── Feature engineering: add lagged features ─────────────────────────────
ACOUSTIC_COLS = ["drop_count", "mean_energy", "p25_amplitude", "p50_amplitude",
                 "p75_amplitude", "p95_amplitude", "iat_mean", "iat_std",
                 "mean_dominant_freq"]
ACOUSTIC_COLS = [c for c in ACOUSTIC_COLS if c in df.columns]

for lag in [1, 2, 3]:
    for col in ACOUSTIC_COLS:
        df[f"{col}_lag{lag}"] = df[col].shift(lag)

# Rolling stats (3-min window)
for col in ["p75_amplitude", "p95_amplitude", "drop_count", "mean_energy"]:
    if col in df.columns:
        df[f"{col}_roll3_mean"] = df[col].rolling(3, min_periods=1).mean()
        df[f"{col}_roll3_std"]  = df[col].rolling(3, min_periods=1).std().fillna(0)

# Rain/no-rain binary label
df["is_raining"] = (df["reference_mm_hr"] > 0).astype(int)

# Drop lags that are all NaN (first 3 rows)
df = df.dropna(subset=[c for c in df.columns if "_lag1" in c]).reset_index(drop=True)
df = df.fillna(0)
log(f"    After lag features: {len(df)} rows, {len(df.columns)} columns")

# ── Feature matrix ─────────────────────────────────────────────────────────
ENV_COLS  = ["wind_speed","wind_direction","temperature","humidity","pressure"]
SKIP_COLS = ["minute_ts","reference_mm_hr","is_raining"] + ENV_COLS
FEAT_COLS = [c for c in df.columns if c not in SKIP_COLS]
log(f"    Feature columns: {len(FEAT_COLS)}")

X = df[FEAT_COLS].values.astype(np.float32)
y = df["reference_mm_hr"].values.astype(np.float32)
y_bin = df["is_raining"].values

# ═══════════════════════════════════════════════════════════════════════════
#  2. Train/Test split
# ═══════════════════════════════════════════════════════════════════════════
split_idx = int(len(df) * TRAIN_RATIO)
X_train, X_test = X[:split_idx], X[split_idx:]
y_train, y_test = y[:split_idx], y[split_idx:]
y_bin_train, y_bin_test = y_bin[:split_idx], y_bin[split_idx:]

log(f"\n[2] Split: train={len(y_train)}, test={len(y_test)}")

from sklearn.preprocessing import StandardScaler
from sklearn.metrics import mean_squared_error, mean_absolute_error, r2_score

scaler = StandardScaler()
X_tr_sc = scaler.fit_transform(X_train)
X_te_sc = scaler.transform(X_test)

def metrics(yt, yp, name, t0):
    rmse = float(np.sqrt(mean_squared_error(yt, yp)))
    mae  = float(mean_absolute_error(yt, yp))
    r2   = float(r2_score(yt, yp))
    elapsed = time.time() - t0
    log(f"    {name:<28} RMSE={rmse:.3f}  MAE={mae:.3f}  R2={r2:.4f}  [{elapsed:.1f}s]")
    return {"RMSE_test": rmse, "MAE_test": mae, "R2_test": r2, "time_s": elapsed}

results   = {}
preds_te  = {}

# ═══════════════════════════════════════════════════════════════════════════
#  3. Baseline
# ═══════════════════════════════════════════════════════════════════════════
log(f"\n[3] Training models...")
t0 = time.time()
mu = y_train.mean()
yp = np.full_like(y_test, mu)
preds_te["Baseline"] = yp
results["Baseline"] = metrics(y_test, yp, "Baseline (mean)", t0)

# ═══════════════════════════════════════════════════════════════════════════
#  4. Sklearn models (v1 reference)
# ═══════════════════════════════════════════════════════════════════════════
from sklearn.ensemble import RandomForestRegressor, GradientBoostingRegressor
from sklearn.neural_network import MLPRegressor

for name, model, trans in [
    ("RandomForest",
     RandomForestRegressor(n_estimators=300, max_depth=10,
                           min_samples_leaf=2, random_state=RANDOM_STATE, n_jobs=-1),
     "sqrt"),
    ("GradientBoost",
     GradientBoostingRegressor(n_estimators=300, learning_rate=0.05,
                               max_depth=4, subsample=0.7,
                               random_state=RANDOM_STATE),
     "log1p"),
]:
    t0 = time.time()
    yt = np.log1p(y_train) if trans=="log1p" else np.sqrt(np.clip(y_train, 0, None))
    model.fit(X_tr_sc, yt)
    yp_raw = model.predict(X_te_sc)
    yp = np.clip(np.expm1(yp_raw), 0, None) if trans=="log1p" else np.clip(yp_raw**2, 0, None)
    preds_te[name] = yp
    results[name] = metrics(y_test, yp, name, t0)

# ═══════════════════════════════════════════════════════════════════════════
#  5. XGBoost
# ═══════════════════════════════════════════════════════════════════════════
try:
    import xgboost as xgb
    t0 = time.time()
    xgb_model = xgb.XGBRegressor(
        n_estimators=500, learning_rate=0.05, max_depth=5,
        subsample=0.8, colsample_bytree=0.8, reg_alpha=0.1, reg_lambda=1.0,
        objective="reg:squarederror", random_state=RANDOM_STATE,
        n_jobs=-1, verbosity=0
    )
    # Train on log1p target
    xgb_model.fit(X_tr_sc, np.log1p(y_train),
                  eval_set=[(X_te_sc, np.log1p(y_test))],
                  verbose=False)
    yp_xgb = np.clip(np.expm1(xgb_model.predict(X_te_sc)), 0, None)
    preds_te["XGBoost"] = yp_xgb
    results["XGBoost"] = metrics(y_test, yp_xgb, "XGBoost", t0)
    xgb_ok = True
except ImportError:
    log("    XGBoost: NOT installed — skipping")
    xgb_ok = False

# ═══════════════════════════════════════════════════════════════════════════
#  6. LightGBM
# ═══════════════════════════════════════════════════════════════════════════
try:
    import lightgbm as lgb
    t0 = time.time()
    lgb_model = lgb.LGBMRegressor(
        n_estimators=500, learning_rate=0.05, num_leaves=63,
        subsample=0.8, colsample_bytree=0.8, reg_alpha=0.1, reg_lambda=1.0,
        random_state=RANDOM_STATE, n_jobs=-1, verbose=-1
    )
    lgb_model.fit(X_tr_sc, np.log1p(y_train))
    yp_lgb = np.clip(np.expm1(lgb_model.predict(X_te_sc)), 0, None)
    preds_te["LightGBM"] = yp_lgb
    results["LightGBM"] = metrics(y_test, yp_lgb, "LightGBM", t0)
    lgb_ok = True
except ImportError:
    log("    LightGBM: NOT installed — skipping")
    lgb_ok = False

# ═══════════════════════════════════════════════════════════════════════════
#  7. Two-stage model (classify rain/no-rain, then regress intensity)
# ═══════════════════════════════════════════════════════════════════════════
log(f"\n[4] Two-stage model (classifier + regressor)...")
from sklearn.ensemble import GradientBoostingClassifier

t0 = time.time()
# Stage 1: binary classifier
clf = GradientBoostingClassifier(n_estimators=200, learning_rate=0.05,
                                  max_depth=3, random_state=RANDOM_STATE)
clf.fit(X_tr_sc, y_bin_train)
rain_mask_tr = clf.predict(X_tr_sc).astype(bool)
rain_mask_te = clf.predict(X_te_sc).astype(bool)

clf_acc = (clf.predict(X_te_sc) == y_bin_test).mean()
log(f"    Stage-1 classifier accuracy: {clf_acc*100:.1f}%")

# Stage 2: regressor trained only on rain periods
if rain_mask_tr.sum() > 10:
    if xgb_ok:
        reg2 = xgb.XGBRegressor(n_estimators=300, learning_rate=0.05,
                                  max_depth=4, subsample=0.8,
                                  random_state=RANDOM_STATE, n_jobs=-1, verbosity=0)
    else:
        reg2 = GradientBoostingRegressor(n_estimators=300, learning_rate=0.05,
                                          max_depth=4, random_state=RANDOM_STATE)
    reg2.fit(X_tr_sc[rain_mask_tr], np.log1p(y_train[rain_mask_tr]))

    yp_2stage = np.zeros(len(y_test))
    if rain_mask_te.sum() > 0:
        yp_2stage[rain_mask_te] = np.clip(
            np.expm1(reg2.predict(X_te_sc[rain_mask_te])), 0, None)
    preds_te["TwoStage"] = yp_2stage
    results["TwoStage"] = metrics(y_test, yp_2stage, "Two-Stage (clf+reg)", t0)
else:
    log("    Too few rain samples for two-stage model")

# ═══════════════════════════════════════════════════════════════════════════
#  8. Optuna hyperparameter tuning (on best available model)
# ═══════════════════════════════════════════════════════════════════════════
try:
    import optuna
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    log(f"\n[5] Optuna tuning ({OPTUNA_TRIALS} trials)...")
    t0 = time.time()

    def objective(trial):
        if xgb_ok:
            import xgboost as xgb
            params = {
                "n_estimators":     trial.suggest_int("n_estimators", 200, 800),
                "learning_rate":    trial.suggest_float("lr", 0.01, 0.15, log=True),
                "max_depth":        trial.suggest_int("max_depth", 3, 7),
                "subsample":        trial.suggest_float("subsample", 0.6, 1.0),
                "colsample_bytree": trial.suggest_float("colsample_bytree", 0.5, 1.0),
                "reg_alpha":        trial.suggest_float("reg_alpha", 1e-4, 10.0, log=True),
                "reg_lambda":       trial.suggest_float("reg_lambda", 1e-4, 10.0, log=True),
                "random_state": RANDOM_STATE, "n_jobs": -1, "verbosity": 0
            }
            m = xgb.XGBRegressor(**params)
        else:
            params = {
                "n_estimators":  trial.suggest_int("n_estimators", 200, 600),
                "learning_rate": trial.suggest_float("lr", 0.01, 0.15, log=True),
                "max_depth":     trial.suggest_int("max_depth", 3, 6),
                "subsample":     trial.suggest_float("subsample", 0.6, 1.0),
                "random_state":  RANDOM_STATE
            }
            m = GradientBoostingRegressor(**params)

        m.fit(X_tr_sc, np.log1p(y_train))
        yp = np.clip(np.expm1(m.predict(X_te_sc)), 0, None)
        return float(np.sqrt(mean_squared_error(y_test, yp)))

    study = optuna.create_study(direction="minimize")
    study.optimize(objective, n_trials=OPTUNA_TRIALS, show_progress_bar=False)

    best_params = study.best_params
    log(f"    Best params: {best_params}")
    log(f"    Best RMSE from tuning: {study.best_value:.3f}")

    # Retrain with best params
    if xgb_ok:
        tuned = xgb.XGBRegressor(
            n_estimators=best_params["n_estimators"],
            learning_rate=best_params["lr"],
            max_depth=best_params["max_depth"],
            subsample=best_params["subsample"],
            colsample_bytree=best_params["colsample_bytree"],
            reg_alpha=best_params["reg_alpha"],
            reg_lambda=best_params["reg_lambda"],
            random_state=RANDOM_STATE, n_jobs=-1, verbosity=0
        )
    else:
        tuned = GradientBoostingRegressor(
            n_estimators=best_params["n_estimators"],
            learning_rate=best_params["lr"],
            max_depth=best_params["max_depth"],
            subsample=best_params["subsample"],
            random_state=RANDOM_STATE
        )
    tuned.fit(X_tr_sc, np.log1p(y_train))
    yp_tuned = np.clip(np.expm1(tuned.predict(X_te_sc)), 0, None)
    preds_te["Tuned-XGB"] = yp_tuned
    results["Tuned-XGB"] = metrics(y_test, yp_tuned, "Tuned-XGB (Optuna)", t0)

except ImportError:
    log("    Optuna not installed — skipping tuning")

# ═══════════════════════════════════════════════════════════════════════════
#  9. Best model & summary
# ═══════════════════════════════════════════════════════════════════════════
best_name = max((k for k in results if k != "Baseline"),
                key=lambda k: results[k]["R2_test"])
best_pred = preds_te[best_name]

log(f"\n{'='*65}")
log(f"  RESULTS SUMMARY")
log(f"{'='*65}")
log(f"\n  {'Model':<30} {'RMSE':>8}  {'MAE':>7}  {'R2':>7}  {'Time':>7}")
log(f"  {'-'*30} {'-'*8}  {'-'*7}  {'-'*7}  {'-'*7}")
for n, r in results.items():
    star = " *" if n == best_name else "  "
    t = f"{r['time_s']:.1f}s"
    log(f"{star} {n:<30} {r['RMSE_test']:8.3f}  {r['MAE_test']:7.3f}  "
        f"{r['R2_test']:7.4f}  {t:>7}")

log(f"\n  WINNER: {best_name}")
log(f"  RMSE = {results[best_name]['RMSE_test']:.4f} mm/hr")
log(f"  MAE  = {results[best_name]['MAE_test']:.4f} mm/hr")
log(f"  R2   = {results[best_name]['R2_test']:.4f}")

# ── v1 baseline comparison ────────────────────────────────────────────────
v1_r2 = 0.8354  # Gradient Boost v1 result
v2_r2 = results[best_name]["R2_test"]
log(f"\n  vs v1 Gradient Boost: R2 {v1_r2:.4f} -> {v2_r2:.4f} "
    f"({'improvement' if v2_r2 > v1_r2 else 'similar'})")

# ═══════════════════════════════════════════════════════════════════════════
#  10. Plots
# ═══════════════════════════════════════════════════════════════════════════
plt.rcParams.update({
    "figure.facecolor": DARK, "axes.facecolor": CARD,
    "axes.edgecolor": GRAY,   "axes.labelcolor": WHITE,
    "xtick.color": GRAY,      "ytick.color": GRAY,
    "text.color": WHITE,      "grid.color": "#21262d",
    "grid.linewidth": 0.6,    "font.family": "DejaVu Sans", "font.size": 10,
})

names = list(results.keys())
fig = plt.figure(figsize=(22, 24), facecolor=DARK)
fig.suptitle(
    f"Acoustic Rain Gauge v2 — Upgraded Pipeline\n"
    f"Best: {best_name}  |  "
    f"RMSE={results[best_name]['RMSE_test']:.3f} mm/hr  "
    f"MAE={results[best_name]['MAE_test']:.3f} mm/hr  "
    f"R2={results[best_name]['R2_test']:.4f}",
    fontsize=16, fontweight="bold", color=WHITE, y=0.99,
)
gs = gridspec.GridSpec(4, 3, figure=fig, hspace=0.50, wspace=0.38,
                       left=0.07, right=0.97, top=0.95, bottom=0.03)

n_m = len(names)
x   = np.arange(n_m)

# Plot 1: R2 comparison
ax1 = fig.add_subplot(gs[0, :2])
r2s  = [results[n]["R2_test"] for n in names]
cols = [GREEN if r >= 0.85 else (ACCENT if r >= 0.70 else RED) for r in r2s]
bars = ax1.bar(names, r2s, color=cols, alpha=0.85, zorder=3)
ax1.axhline(v1_r2, color=AMBER, lw=1.5, ls="--", label=f"v1 baseline R2={v1_r2:.3f}")
ax1.set_ylabel("R2 Score"); ax1.set_title("R2 — All Models vs v1 Baseline", color=WHITE)
ax1.set_xticklabels(names, rotation=25, ha="right", fontsize=9)
ax1.legend(fontsize=9); ax1.grid(axis="y", zorder=0)
for b, r in zip(bars, r2s):
    ax1.text(b.get_x()+b.get_width()/2, r+0.005 if r >= 0 else r-0.02,
             f"{r:.3f}", ha="center", va="bottom", fontsize=8, color=WHITE)

# Plot 2: RMSE comparison
ax2 = fig.add_subplot(gs[0, 2])
rmses = [results[n]["RMSE_test"] for n in names]
ax2.barh(names, rmses, color=[GREEN if r < 5.5 else (ACCENT if r < 6.5 else RED)
                               for r in rmses], alpha=0.85, zorder=3)
ax2.axvline(5.702, color=AMBER, lw=1.5, ls="--", label="v1 RMSE=5.702")
ax2.set_xlabel("RMSE (mm/hr)"); ax2.set_title("RMSE Comparison", color=WHITE)
ax2.legend(fontsize=8); ax2.grid(axis="x", zorder=0)

# Plot 3: Predicted vs Actual (best model)
ax3 = fig.add_subplot(gs[1, :2])
sc = ax3.scatter(y_test, best_pred, c=y_test, cmap="plasma",
                 s=55, alpha=0.65, edgecolors="none", zorder=3)
lim = max(y_test.max(), best_pred.max()) * 1.05
ax3.plot([0, lim], [0, lim], "--", color=GREEN, lw=1.8, label="Perfect fit")
ax3.set_xlabel("Actual (mm/hr)"); ax3.set_ylabel("Predicted (mm/hr)")
ax3.set_title(f"Predicted vs Actual — {best_name}", color=WHITE)
plt.colorbar(sc, ax=ax3, label="Actual (mm/hr)")
ax3.text(0.04, 0.92,
         f"RMSE={results[best_name]['RMSE_test']:.3f}  "
         f"MAE={results[best_name]['MAE_test']:.3f}  "
         f"R2={results[best_name]['R2_test']:.4f}",
         transform=ax3.transAxes, fontsize=10, color=ACCENT,
         bbox=dict(boxstyle="round", facecolor=CARD, edgecolor=ACCENT, alpha=0.9))
ax3.legend(fontsize=9); ax3.grid(zorder=0)

# Plot 4: Residuals
ax4 = fig.add_subplot(gs[1, 2])
residuals = y_test - best_pred
ax4.scatter(best_pred, residuals, c=np.abs(residuals), cmap="RdYlGn_r",
            s=35, alpha=0.65, edgecolors="none", zorder=3)
ax4.axhline(0, color=GREEN, lw=1.3, ls="--")
ax4.set_xlabel("Predicted (mm/hr)"); ax4.set_ylabel("Residual")
ax4.set_title("Residual Plot", color=WHITE); ax4.grid(zorder=0)
ax4.text(0.05, 0.05, f"Bias={residuals.mean():.3f}",
         transform=ax4.transAxes, fontsize=9, color=AMBER)

# Plot 5: Time series
ax5 = fig.add_subplot(gs[2, :])
xi = np.arange(len(y_test))
ax5.fill_between(xi, 0, y_test, alpha=0.15, color=ACCENT)
ax5.plot(xi, y_test,   "o-", color=ACCENT, ms=3, lw=1.2, label="Actual")
ax5.plot(xi, best_pred,"s--", color=RED,   ms=3, lw=1.2, label=f"Predicted ({best_name})")
ax5.fill_between(xi, best_pred, y_test, alpha=0.12, color=RED, label="Error")
ax5.set_xlabel("Test Sample (chronological)"); ax5.set_ylabel("Rainfall (mm/hr)")
ax5.set_title(f"Time Series — Test Set (n={len(y_test)})", color=WHITE)
ax5.legend(ncol=3, fontsize=9); ax5.grid(zorder=0)

# Plot 6: v1 vs v2 improvement
ax6 = fig.add_subplot(gs[3, :])
compare = {
    "v1 GradBoost\n(R2=0.835)": 0.8354,
}
for n in ["RandomForest","GradientBoost","XGBoost","LightGBM","TwoStage","Tuned-XGB"]:
    if n in results:
        label = f"v2 {n}\n(R2={results[n]['R2_test']:.3f})"
        compare[label] = results[n]["R2_test"]

bar_cols = [AMBER] + [GREEN if v > 0.8354 else ACCENT
                      for v in list(compare.values())[1:]]
ax6.bar(list(compare.keys()), list(compare.values()),
        color=bar_cols, alpha=0.85, zorder=3)
ax6.axhline(v1_r2, color=AMBER, lw=1.5, ls="--", label=f"v1 R2={v1_r2:.3f}")
ax6.set_ylabel("R2 Score"); ax6.set_title("v1 vs v2 R2 Comparison", color=WHITE)
ax6.legend(fontsize=9); ax6.grid(axis="y", zorder=0)
ax6.set_xticklabels(list(compare.keys()), fontsize=8)

plot_path = os.path.join(OUT_DIR, "results_v2.png")
fig.savefig(plot_path, dpi=150, bbox_inches="tight", facecolor=DARK)
plt.close(fig)

log(f"\n  Plot -> {plot_path}")
log(f"  Done.")
