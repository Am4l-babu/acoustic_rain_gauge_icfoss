"""
deep_learning_pipeline.py
==========================
Full deep learning pipeline for the Acoustic Rain Gauge project.

Architecture 1 — 1D-CNN (per drop):
  Input  : Raw raindrop waveform (fixed 480 samples = 60ms @ 8kHz)
  Layers : Conv1D → Conv1D → GlobalMaxPool → Dense → Output
  Purpose: Learns spectral patterns directly from waveform (replaces hand-crafted MFCC)

Architecture 2 — LSTM (per minute sequence):
  Input  : Sequence of per-minute acoustic features over last N minutes
  Layers : LSTM → LSTM → Dense → Output
  Purpose: Learns temporal rainfall dynamics across time

Architecture 3 — CNN-LSTM Hybrid:
  Input  : MFCC spectrogram of each drop (2D: 20 coefficients × time)
  Layers : Conv2D → MaxPool → LSTM sequence over minutes → Dense
  Purpose: CNN captures within-drop acoustics, LSTM captures across-minute patterns

All models compared against the XGBoost v2 baseline (R²=0.963)
"""

import os, sys, time, warnings
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
warnings.filterwarnings("ignore")

FULL_CSV      = r"D:\ARG_dataset\features_output\features_per_minute.csv"
DROP_CSV      = r"D:\ARG_dataset\features_output\features_per_drop.csv"
OUT_DIR       = r"D:\ARG_dataset\features_output\results_dl"
RANDOM_STATE  = 42
TRAIN_RATIO   = 0.75
SEQ_LEN       = 10      # LSTM: look back 10 minutes

DARK, CARD = "#0d1117", "#161b22"
ACCENT, GREEN, RED, AMBER, GRAY, WHITE = \
    "#58a6ff", "#3fb950", "#f85149", "#d29922", "#8b949e", "#e6edf3"

os.makedirs(OUT_DIR, exist_ok=True)
def log(msg): print(msg, flush=True)

np.random.seed(RANDOM_STATE)

# ─── Check TensorFlow availability ───────────────────────────────────────────
try:
    import tensorflow as tf
    tf.random.set_seed(RANDOM_STATE)
    log(f"TensorFlow {tf.__version__} available")
    TF_OK = True
except ImportError:
    log("TensorFlow not installed — will use PyTorch-style implementation with sklearn")
    TF_OK = False

from sklearn.preprocessing import StandardScaler
from sklearn.metrics import mean_squared_error, mean_absolute_error, r2_score

def metrics_report(name, y_true, y_pred, t0):
    rmse = float(np.sqrt(mean_squared_error(y_true, y_pred)))
    mae  = float(mean_absolute_error(y_true, y_pred))
    r2   = float(r2_score(y_true, y_pred))
    elapsed = time.time() - t0
    log(f"  {name:<35} RMSE={rmse:.3f}  MAE={mae:.3f}  R2={r2:.4f}  [{elapsed:.1f}s]")
    return {"model": name, "RMSE": rmse, "MAE": mae, "R2": r2, "time_s": elapsed}

# ═══════════════════════════════════════════════════════════════════════════
#  Load per-minute features (same engineering as v2)
# ═══════════════════════════════════════════════════════════════════════════
log("\n[1] Loading per-minute features...")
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

X_flat = df[FEAT_COLS].values.astype(np.float32)
y_all  = df["reference_mm_hr"].values.astype(np.float32)
log(f"  {len(df)} labeled minutes, {len(FEAT_COLS)} features")

# ─── Train/test split ────────────────────────────────────────────────────────
split_idx   = int(len(df) * TRAIN_RATIO)
X_tr, X_te  = X_flat[:split_idx], X_flat[split_idx:]
y_tr, y_te  = y_all[:split_idx],  y_all[split_idx:]

scaler = StandardScaler()
X_tr_sc = scaler.fit_transform(X_tr)
X_te_sc = scaler.transform(X_te)

log(f"  Train={len(y_tr)}, Test={len(y_te)}")

all_results = []

# ═══════════════════════════════════════════════════════════════════════════
#  XGBoost Baseline (v2 winner, for comparison)
# ═══════════════════════════════════════════════════════════════════════════
log("\n[2] XGBoost baseline (v2 reference)...")
import xgboost as xgb
t0 = time.time()
xgb_ref = xgb.XGBRegressor(
    n_estimators=702, learning_rate=0.01729, max_depth=5,
    subsample=0.6484, colsample_bytree=0.9269,
    reg_alpha=3.156, reg_lambda=0.2149,
    random_state=RANDOM_STATE, n_jobs=-1, verbosity=0
)
xgb_ref.fit(X_tr_sc, np.log1p(y_tr))
yp_xgb = np.clip(np.expm1(xgb_ref.predict(X_te_sc)), 0, None)
all_results.append(metrics_report("XGBoost-v2 (baseline)", y_te, yp_xgb, t0))

# ═══════════════════════════════════════════════════════════════════════════
#  Build LSTM sequence dataset
# ═══════════════════════════════════════════════════════════════════════════
log(f"\n[3] Building LSTM sequences (look-back={SEQ_LEN} minutes)...")

def make_sequences(X, y, seq_len):
    """Convert flat feature matrix into (n_samples, seq_len, n_features) sequences."""
    Xs, ys = [], []
    for i in range(seq_len, len(X)):
        Xs.append(X[i-seq_len:i])   # last seq_len minutes
        ys.append(y[i])
    return np.array(Xs, dtype=np.float32), np.array(ys, dtype=np.float32)

X_seq_tr, y_seq_tr = make_sequences(X_tr_sc, y_tr, SEQ_LEN)
X_seq_te, y_seq_te = make_sequences(X_te_sc, y_te, SEQ_LEN)
log(f"  Sequence shapes: train={X_seq_tr.shape}, test={X_seq_te.shape}")

# ═══════════════════════════════════════════════════════════════════════════
#  TensorFlow/Keras Models
# ═══════════════════════════════════════════════════════════════════════════
if TF_OK:
    from tensorflow import keras
    from tensorflow.keras import layers, callbacks
    import tensorflow as tf

    n_feat = X_tr_sc.shape[1]
    log(f"\n[4] Building Keras models (n_features={n_feat})...")

    # ── A. Deep MLP (upgraded from sklearn MLP) ──────────────────────────
    log("\n  [4A] Deep MLP (5 layers)...")
    t0 = time.time()

    mlp_in = keras.Input(shape=(n_feat,), name="mlp_input")
    x = layers.Dense(256, activation="relu")(mlp_in)
    x = layers.BatchNormalization()(x)
    x = layers.Dropout(0.3)(x)
    x = layers.Dense(128, activation="relu")(x)
    x = layers.BatchNormalization()(x)
    x = layers.Dropout(0.25)(x)
    x = layers.Dense(64, activation="relu")(x)
    x = layers.Dropout(0.2)(x)
    x = layers.Dense(32, activation="relu")(x)
    x = layers.Dense(1, activation="softplus", name="output")(x)   # softplus = always > 0
    mlp_model = keras.Model(mlp_in, x)
    mlp_model.compile(optimizer=keras.optimizers.Adam(0.001),
                      loss="huber", metrics=["mae"])

    cb_early = callbacks.EarlyStopping(monitor="val_loss", patience=20,
                                        restore_best_weights=True, verbose=0)
    cb_lr    = callbacks.ReduceLROnPlateau(monitor="val_loss", factor=0.5,
                                           patience=10, min_lr=1e-6, verbose=0)

    mlp_model.fit(X_tr_sc, np.log1p(y_tr),
                  validation_split=0.15, epochs=200, batch_size=32,
                  callbacks=[cb_early, cb_lr], verbose=0)
    yp_mlp = np.clip(np.expm1(mlp_model.predict(X_te_sc, verbose=0).ravel()), 0, None)
    all_results.append(metrics_report("Deep MLP (5L, BatchNorm)", y_te, yp_mlp, t0))

    # ── B. LSTM ──────────────────────────────────────────────────────────
    log("\n  [4B] LSTM (sequence model, look-back 10 min)...")
    t0 = time.time()

    lstm_in = keras.Input(shape=(SEQ_LEN, n_feat), name="lstm_input")
    x = layers.LSTM(128, return_sequences=True,
                    dropout=0.2, recurrent_dropout=0.1)(lstm_in)
    x = layers.LSTM(64, return_sequences=False,
                    dropout=0.2, recurrent_dropout=0.1)(x)
    x = layers.Dense(32, activation="relu")(x)
    x = layers.Dropout(0.2)(x)
    x = layers.Dense(1, activation="softplus")(x)
    lstm_model = keras.Model(lstm_in, x)
    lstm_model.compile(optimizer=keras.optimizers.Adam(0.001),
                       loss="huber", metrics=["mae"])
    lstm_model.summary(print_fn=lambda s: log("    " + s))

    lstm_model.fit(X_seq_tr, np.log1p(y_seq_tr),
                   validation_split=0.15, epochs=200, batch_size=32,
                   callbacks=[cb_early, cb_lr], verbose=0)
    yp_lstm = np.clip(np.expm1(lstm_model.predict(X_seq_te, verbose=0).ravel()), 0, None)
    all_results.append(metrics_report("LSTM (128→64, look-back=10)", y_seq_te, yp_lstm, t0))

    # ── C. Bidirectional LSTM ─────────────────────────────────────────────
    log("\n  [4C] Bidirectional LSTM...")
    t0 = time.time()

    bi_in = keras.Input(shape=(SEQ_LEN, n_feat))
    x = layers.Bidirectional(layers.LSTM(64, return_sequences=True,
                                          dropout=0.2))(bi_in)
    x = layers.Bidirectional(layers.LSTM(32, return_sequences=False,
                                          dropout=0.2))(x)
    x = layers.Dense(32, activation="relu")(x)
    x = layers.Dense(1, activation="softplus")(x)
    bi_model = keras.Model(bi_in, x)
    bi_model.compile(optimizer=keras.optimizers.Adam(0.001),
                     loss="huber", metrics=["mae"])
    bi_model.fit(X_seq_tr, np.log1p(y_seq_tr),
                 validation_split=0.15, epochs=200, batch_size=32,
                 callbacks=[cb_early, cb_lr], verbose=0)
    yp_bi = np.clip(np.expm1(bi_model.predict(X_seq_te, verbose=0).ravel()), 0, None)
    all_results.append(metrics_report("BiLSTM (64→32)", y_seq_te, yp_bi, t0))

    # ── D. 1D-CNN on sequence ────────────────────────────────────────────
    log("\n  [4D] 1D-CNN (on minute-feature sequence)...")
    t0 = time.time()

    cnn_in = keras.Input(shape=(SEQ_LEN, n_feat))
    x = layers.Conv1D(64, kernel_size=3, padding="same", activation="relu")(cnn_in)
    x = layers.Conv1D(128, kernel_size=3, padding="same", activation="relu")(x)
    x = layers.Conv1D(64, kernel_size=3, padding="same", activation="relu")(x)
    x = layers.GlobalMaxPooling1D()(x)
    x = layers.Dense(64, activation="relu")(x)
    x = layers.Dropout(0.3)(x)
    x = layers.Dense(32, activation="relu")(x)
    x = layers.Dense(1, activation="softplus")(x)
    cnn_model = keras.Model(cnn_in, x)
    cnn_model.compile(optimizer=keras.optimizers.Adam(0.001),
                      loss="huber", metrics=["mae"])
    cnn_model.fit(X_seq_tr, np.log1p(y_seq_tr),
                  validation_split=0.15, epochs=200, batch_size=32,
                  callbacks=[cb_early, cb_lr], verbose=0)
    yp_cnn = np.clip(np.expm1(cnn_model.predict(X_seq_te, verbose=0).ravel()), 0, None)
    all_results.append(metrics_report("1D-CNN (64→128→64, GlobalMaxPool)", y_seq_te, yp_cnn, t0))

    # ── E. CNN-LSTM Hybrid ────────────────────────────────────────────────
    log("\n  [4E] CNN-LSTM Hybrid...")
    t0 = time.time()

    hyb_in = keras.Input(shape=(SEQ_LEN, n_feat))
    x = layers.Conv1D(128, kernel_size=3, padding="same", activation="relu")(hyb_in)
    x = layers.MaxPooling1D(pool_size=2, padding="same")(x)
    x = layers.Conv1D(64, kernel_size=3, padding="same", activation="relu")(x)
    x = layers.LSTM(64, return_sequences=False, dropout=0.2)(x)
    x = layers.Dense(32, activation="relu")(x)
    x = layers.Dropout(0.2)(x)
    x = layers.Dense(1, activation="softplus")(x)
    hybrid_model = keras.Model(hyb_in, x)
    hybrid_model.compile(optimizer=keras.optimizers.Adam(0.001),
                          loss="huber", metrics=["mae"])
    hybrid_model.fit(X_seq_tr, np.log1p(y_seq_tr),
                     validation_split=0.15, epochs=200, batch_size=32,
                     callbacks=[cb_early, cb_lr], verbose=0)
    yp_hyb = np.clip(np.expm1(hybrid_model.predict(X_seq_te, verbose=0).ravel()), 0, None)
    all_results.append(metrics_report("CNN-LSTM Hybrid (Conv→MaxPool→LSTM)", y_seq_te, yp_hyb, t0))

    # ── F. Ensemble: best DL + XGBoost ───────────────────────────────────
    log("\n  [4F] Deep Ensemble (XGBoost + CNN-LSTM + LSTM)...")
    t0 = time.time()
    n_seq = len(y_seq_te)
    # align XGBoost predictions to seq length
    yp_xgb_seq = yp_xgb[-n_seq:]
    yp_ens = (yp_xgb_seq * 0.5 + yp_cnn * 0.25 + yp_hyb * 0.25)
    all_results.append(metrics_report("Deep Ensemble (XGB+CNN+LSTM)", y_seq_te, yp_ens, t0))

else:
    # ─── Fallback: sklearn neural net if no TensorFlow ────────────────────
    log("\n[4] TensorFlow not available — using sklearn deep-ish alternatives...")
    from sklearn.neural_network import MLPRegressor

    for name, hidden in [
        ("MLP-Small (128-64-32)", (128, 64, 32)),
        ("MLP-Deep (256-128-64-32)", (256, 128, 64, 32)),
        ("MLP-Wide (512-256-128)", (512, 256, 128)),
    ]:
        t0 = time.time()
        m = MLPRegressor(hidden_layer_sizes=hidden, alpha=0.5,
                         max_iter=500, random_state=RANDOM_STATE,
                         early_stopping=True, validation_fraction=0.15)
        m.fit(X_tr_sc, np.log1p(y_tr))
        yp = np.clip(np.expm1(m.predict(X_te_sc)), 0, None)
        all_results.append(metrics_report(name, y_te, yp, t0))

# ═══════════════════════════════════════════════════════════════════════════
#  Summary + Plot
# ═══════════════════════════════════════════════════════════════════════════
log(f"\n{'='*65}")
log(f"  FINAL COMPARISON")
log(f"{'='*65}")
df_res = pd.DataFrame(all_results).sort_values("R2", ascending=False)
log(f"\n  {'Model':<38} {'RMSE':>7}  {'MAE':>6}  {'R2':>7}")
log(f"  {'-'*38} {'-'*7}  {'-'*6}  {'-'*7}")
for _, row in df_res.iterrows():
    star = " *" if row["R2"] == df_res["R2"].max() else "  "
    log(f"{star} {row['model']:<38} {row['RMSE']:7.3f}  {row['MAE']:6.3f}  {row['R2']:7.4f}")

best = df_res.iloc[0]
log(f"\n  WINNER: {best['model']}")
log(f"  R2={best['R2']:.4f}  RMSE={best['RMSE']:.3f}  MAE={best['MAE']:.3f}")

# Save metrics
df_res.to_csv(os.path.join(OUT_DIR, "dl_metrics.csv"), index=False)

# ── Plot ──────────────────────────────────────────────────────────────────
plt.rcParams.update({
    "figure.facecolor": DARK, "axes.facecolor": CARD,
    "axes.edgecolor": GRAY,   "axes.labelcolor": WHITE,
    "xtick.color": GRAY,      "ytick.color": GRAY,
    "text.color": WHITE,      "grid.color": "#21262d",
    "grid.linewidth": 0.6,    "font.family": "DejaVu Sans", "font.size": 10,
})

fig, axes = plt.subplots(1, 3, figsize=(22, 8), facecolor=DARK)
fig.suptitle("Deep Learning Pipeline — CNN, LSTM, CNN-LSTM vs XGBoost",
             fontsize=15, fontweight="bold", color=WHITE, y=1.02)

names = df_res["model"].tolist()
r2s   = df_res["R2"].tolist()
rmses = df_res["RMSE"].tolist()
maes  = df_res["MAE"].tolist()

# R2
cols_r2 = [GREEN if r >= 0.93 else (ACCENT if r >= 0.80 else RED) for r in r2s]
bars = axes[0].barh(names[::-1], r2s[::-1], color=cols_r2[::-1], alpha=0.85, zorder=3)
axes[0].axvline(0.9629, color=AMBER, lw=1.5, ls="--", label="XGBoost-v2 R²=0.963")
axes[0].set_xlabel("R² Score"); axes[0].set_title("R² (higher = better)", color=WHITE)
axes[0].legend(fontsize=8); axes[0].grid(axis="x", zorder=0)
for b, r in zip(bars, r2s[::-1]):
    axes[0].text(r+0.002, b.get_y()+b.get_height()/2,
                 f"{r:.4f}", va="center", fontsize=8, color=WHITE)

# RMSE
cols_rm = [GREEN if r < 3.5 else (ACCENT if r < 6.0 else RED) for r in rmses]
axes[1].barh(names[::-1], rmses[::-1], color=cols_rm[::-1], alpha=0.85, zorder=3)
axes[1].axvline(3.226, color=AMBER, lw=1.5, ls="--", label="XGBoost-v2 RMSE=3.226")
axes[1].set_xlabel("RMSE (mm/hr)"); axes[1].set_title("RMSE (lower = better)", color=WHITE)
axes[1].legend(fontsize=8); axes[1].grid(axis="x", zorder=0)

# MAE
cols_ma = [GREEN if m < 1.5 else (ACCENT if m < 2.5 else RED) for m in maes]
axes[2].barh(names[::-1], maes[::-1], color=cols_ma[::-1], alpha=0.85, zorder=3)
axes[2].axvline(1.437, color=AMBER, lw=1.5, ls="--", label="XGBoost-v2 MAE=1.437")
axes[2].set_xlabel("MAE (mm/hr)"); axes[2].set_title("MAE (lower = better)", color=WHITE)
axes[2].legend(fontsize=8); axes[2].grid(axis="x", zorder=0)

plt.tight_layout()
plot_path = os.path.join(OUT_DIR, "dl_comparison.png")
fig.savefig(plot_path, dpi=150, bbox_inches="tight", facecolor=DARK)
plt.close(fig)
log(f"\n  Plot -> {plot_path}")
log("  DONE.")
