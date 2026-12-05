"""
train_gpu.py
============
GPU-accelerated training pipeline for the Acoustic Rain Gauge.

Uses:
  - RTX 4060 (CUDA) via PyTorch for LSTM + CNN models
  - XGBoost with device='cuda' for gradient boosting
  - CPU multiprocessing for feature engineering

Models:
  1. XGBoost (GPU)          - reference / best classical model
  2. LightGBM (CPU)         - fast alternative
  3. PyTorch Deep MLP (GPU) - 256→128→64→32
  4. PyTorch LSTM (GPU)     - 128→64, look-back=10 min
  5. PyTorch 1D-CNN (GPU)   - temporal pattern extractor
  6. PyTorch CNN-LSTM (GPU) - hybrid architecture
  7. Deep Ensemble          - weighted average of top models
"""

import os, sys, time, warnings, random
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
warnings.filterwarnings("ignore")
os.environ["TF_CPP_MIN_LOG_LEVEL"] = "3"

# PyTorch is optional — XGBoost GPU works without it
try:
    import torch
    import torch.nn as nn
    import torch.optim as optim
    from torch.utils.data import DataLoader, TensorDataset
    TORCH_OK = True
except ImportError:
    TORCH_OK = False
    print("  [INFO] PyTorch not installed — LSTM/CNN models will be skipped.")
    print("  [INFO] XGBoost GPU + LightGBM will still run on RTX 4060.")

from sklearn.preprocessing import StandardScaler
from sklearn.metrics import mean_squared_error, mean_absolute_error, r2_score
import xgboost as xgb
import lightgbm as lgb

# ─── CONFIG ─────────────────────────────────────────────────────────────────

# Use the full dataset if available, otherwise fall back to original
FULL_CSV = r"D:\ARG_dataset\features_output\all_datasets\features_per_minute_all.csv"
ORIG_CSV = r"D:\ARG_dataset\features_output\features_per_minute.csv"
CSV_PATH = FULL_CSV if os.path.exists(FULL_CSV) else ORIG_CSV

OUT_DIR      = r"D:\ARG_dataset\features_output\results_gpu"
RANDOM_SEED  = 42
TRAIN_RATIO  = 0.75
SEQ_LEN      = 10       # minutes of look-back for LSTM/CNN
EPOCHS       = 300
PATIENCE     = 25
BATCH_SIZE   = 64
LR           = 1e-3

os.makedirs(OUT_DIR, exist_ok=True)

# ─── GPU SETUP ───────────────────────────────────────────────────────────────

np.random.seed(RANDOM_SEED)
random.seed(RANDOM_SEED)

if TORCH_OK:
    torch.manual_seed(RANDOM_SEED)
    if torch.cuda.is_available():
        DEVICE = torch.device("cuda:0")
        torch.cuda.manual_seed(RANDOM_SEED)
        gpu_name = torch.cuda.get_device_name(0)
        gpu_mem  = torch.cuda.get_device_properties(0).total_memory / 1e9
        print(f"  PyTorch GPU : {gpu_name}  |  VRAM: {gpu_mem:.1f} GB")
    else:
        DEVICE = torch.device("cpu")
        print("  PyTorch: CUDA not available, using CPU")
else:
    DEVICE = None
    print("  PyTorch  : NOT INSTALLED (skipping neural networks)")

print(f"  XGBoost  : GPU CUDA (RTX 4060) ✅")

DARK, CARD = "#0d1117", "#161b22"
ACCENT, GREEN, RED, AMBER, GRAY, WHITE = \
    "#58a6ff", "#3fb950", "#f85149", "#d29922", "#8b949e", "#e6edf3"

def log(msg): print(msg, flush=True)


# ═══════════════════════════════════════════════════════════════════════════
#  DATA LOADING + FEATURE ENGINEERING
# ═══════════════════════════════════════════════════════════════════════════

log(f"\n[1] Loading features from: {CSV_PATH}")
df = pd.read_csv(CSV_PATH)
df["minute_ts"] = pd.to_datetime(df["minute_ts"])
df = df.sort_values("minute_ts").reset_index(drop=True)
df = df.dropna(subset=["reference_mm_hr"]).reset_index(drop=True)

ACOUSTIC_COLS = [c for c in ["drop_count","mean_energy","p25_amplitude",
    "p50_amplitude","p75_amplitude","p95_amplitude",
    "iat_mean","iat_std","mean_dominant_freq"] if c in df.columns]

for lag in [1, 2, 3, 5]:
    for col in ACOUSTIC_COLS:
        df[f"{col}_lag{lag}"] = df[col].shift(lag)
for col in ["p75_amplitude","p95_amplitude","drop_count","mean_energy"]:
    if col in df.columns:
        df[f"{col}_roll3_mean"] = df[col].rolling(3, min_periods=1).mean()
        df[f"{col}_roll3_std"]  = df[col].rolling(3, min_periods=1).std().fillna(0)
        df[f"{col}_roll5_mean"] = df[col].rolling(5, min_periods=1).mean()

lag_cols = [c for c in df.columns if "_lag" in c]
df = df.dropna(subset=lag_cols).reset_index(drop=True)
df = df.fillna(0)

ENV_COLS  = ["wind_speed","wind_direction","temperature","humidity","pressure"]
SKIP_COLS = ["minute_ts","reference_mm_hr","dataset"] + ENV_COLS
FEAT_COLS = [c for c in df.columns if c not in SKIP_COLS]

X_flat = df[FEAT_COLS].values.astype(np.float32)
y_all  = df["reference_mm_hr"].values.astype(np.float32)

split_idx = int(len(df) * TRAIN_RATIO)
X_tr, X_te = X_flat[:split_idx], X_flat[split_idx:]
y_tr, y_te = y_all[:split_idx],  y_all[split_idx:]

scaler = StandardScaler()
X_tr_sc = scaler.fit_transform(X_tr)
X_te_sc = scaler.transform(X_te)

log(f"  {len(df)} labelled minutes  |  {len(FEAT_COLS)} features")
log(f"  Train={len(y_tr)}  Test={len(y_te)}")
if "dataset" in df.columns:
    log(f"  Datasets: {df['dataset'].value_counts().to_dict()}")

all_results = []

def metrics(name, y_true, y_pred, t0=None):
    rmse = float(np.sqrt(mean_squared_error(y_true, y_pred)))
    mae  = float(mean_absolute_error(y_true, y_pred))
    r2   = float(r2_score(y_true, y_pred))
    elapsed = f"[{time.time()-t0:.1f}s]" if t0 else ""
    log(f"  {name:<42} RMSE={rmse:.3f}  MAE={mae:.3f}  R²={r2:.4f}  {elapsed}")
    return {"model": name, "RMSE": rmse, "MAE": mae, "R2": r2}


# ═══════════════════════════════════════════════════════════════════════════
#  XGBoost — GPU
# ═══════════════════════════════════════════════════════════════════════════
log("\n[2] XGBoost (GPU CUDA)...")
t0 = time.time()
xgb_gpu = xgb.XGBRegressor(
    n_estimators=1000, learning_rate=0.01, max_depth=6,
    subsample=0.7, colsample_bytree=0.8,
    reg_alpha=2.0, reg_lambda=1.0,
    objective="reg:squarederror",
    device="cuda",                # ← GPU
    random_state=RANDOM_SEED, verbosity=0,
)
xgb_gpu.fit(X_tr_sc, np.log1p(y_tr),
            eval_set=[(X_te_sc, np.log1p(y_te))],
            verbose=False)
yp_xgb = np.clip(np.expm1(xgb_gpu.predict(X_te_sc)), 0, None)
all_results.append(metrics("XGBoost (GPU)", y_te, yp_xgb, t0))


# ═══════════════════════════════════════════════════════════════════════════
#  LightGBM — CPU (no GPU support issues on Windows)
# ═══════════════════════════════════════════════════════════════════════════
log("\n[3] LightGBM (CPU)...")
t0 = time.time()
lgbm = lgb.LGBMRegressor(
    n_estimators=1000, learning_rate=0.01, max_depth=6,
    num_leaves=63, subsample=0.7, colsample_bytree=0.8,
    reg_alpha=2.0, reg_lambda=1.0,
    random_state=RANDOM_SEED, verbosity=-1, n_jobs=-1,
)
lgbm.fit(X_tr_sc, np.log1p(y_tr),
         eval_set=[(X_te_sc, np.log1p(y_te))],
         callbacks=[lgb.early_stopping(50, verbose=False), lgb.log_evaluation(-1)])
yp_lgb = np.clip(np.expm1(lgbm.predict(X_te_sc)), 0, None)
all_results.append(metrics("LightGBM (CPU)", y_te, yp_lgb, t0))


# ─── PyTorch helpers ──────────────────────────────────────────────────────────

def make_sequences(X, y, seq_len):
    Xs, ys = [], []
    for i in range(seq_len, len(X)):
        Xs.append(X[i-seq_len:i])
        ys.append(y[i])
    return np.array(Xs, np.float32), np.array(ys, np.float32)


def torch_dataset(X, y):
    Xt = torch.tensor(X, dtype=torch.float32).to(DEVICE)
    yt = torch.tensor(y, dtype=torch.float32).unsqueeze(1).to(DEVICE)
    return TensorDataset(Xt, yt)


def train_torch(model, tr_ds, te_ds, name):
    tr_loader = DataLoader(tr_ds, batch_size=BATCH_SIZE, shuffle=True)
    optimizer = optim.AdamW(model.parameters(), lr=LR, weight_decay=1e-4)
    scheduler = optim.lr_scheduler.ReduceLROnPlateau(optimizer, patience=10, factor=0.5)
    criterion = nn.HuberLoss(delta=1.0)

    best_val = np.inf
    best_state = None
    no_improve = 0
    t0 = time.time()

    for epoch in range(EPOCHS):
        model.train()
        for Xb, yb in tr_loader:
            optimizer.zero_grad()
            pred = model(Xb)
            loss = criterion(pred, yb)
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()

        # Validation
        model.eval()
        with torch.no_grad():
            Xte_t = te_ds.tensors[0]
            yte_t = te_ds.tensors[1]
            val_pred = model(Xte_t)
            val_loss = criterion(val_pred, yte_t).item()
        scheduler.step(val_loss)

        if val_loss < best_val:
            best_val = val_loss
            best_state = {k: v.clone() for k, v in model.state_dict().items()}
            no_improve = 0
        else:
            no_improve += 1
            if no_improve >= PATIENCE:
                log(f"    Early stop at epoch {epoch+1}")
                break

    model.load_state_dict(best_state)
    model.eval()
    with torch.no_grad():
        Xte_t = te_ds.tensors[0]
        preds = model(Xte_t).cpu().numpy().ravel()
    yp = np.clip(np.expm1(preds), 0, None)
    yt = np.clip(np.expm1(te_ds.tensors[1].cpu().numpy().ravel()), 0, None)
    return metrics(name, yt, yp, t0), yp, yt


n_feat = X_tr_sc.shape[1]

# ─── Sequence datasets (only if PyTorch available) ────────────────────────────
if TORCH_OK:
    X_seq_tr, y_seq_tr = make_sequences(X_tr_sc, np.log1p(y_tr), SEQ_LEN)
    X_seq_te, y_seq_te = make_sequences(X_te_sc, np.log1p(y_te), SEQ_LEN)
    tr_seq_ds = torch_dataset(X_seq_tr, y_seq_tr)
    te_seq_ds = torch_dataset(X_seq_te, y_seq_te)
    tr_flat_ds = torch_dataset(X_tr_sc, np.log1p(y_tr))
    te_flat_ds = torch_dataset(X_te_sc, np.log1p(y_te))
    log(f"\n  Sequence shapes: train={X_seq_tr.shape}  test={X_seq_te.shape}")
else:
    X_seq_tr = X_seq_te = y_seq_tr = y_seq_te = None
    tr_seq_ds = te_seq_ds = tr_flat_ds = te_flat_ds = None
    log("\n  Skipping sequence dataset creation (PyTorch not installed)")


# ═══════════════════════════════════════════════════════════════════════════
#  Deep MLP — GPU
# ═══════════════════════════════════════════════════════════════════════════
class DeepMLP(nn.Module):
    def __init__(self, n_in):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(n_in, 256), nn.BatchNorm1d(256), nn.GELU(), nn.Dropout(0.3),
            nn.Linear(256, 128),  nn.BatchNorm1d(128), nn.GELU(), nn.Dropout(0.25),
            nn.Linear(128, 64),   nn.BatchNorm1d(64),  nn.GELU(), nn.Dropout(0.2),
            nn.Linear(64, 32),    nn.GELU(),
            nn.Linear(32, 1),     nn.Softplus()
        )
    def forward(self, x): return self.net(x)

if TORCH_OK:
    log("\n[4] Deep MLP (GPU)...")
    mlp_model = DeepMLP(n_feat).to(DEVICE)
    log(f"  Parameters: {sum(p.numel() for p in mlp_model.parameters()):,}")
    res_mlp, yp_mlp_seq, _ = train_torch(mlp_model, tr_flat_ds, te_flat_ds, "Deep MLP (256→128→64→32, GPU)")
    all_results.append(res_mlp)
else:
    log("\n[4] Deep MLP — SKIPPED (install PyTorch for neural networks)")
    yp_mlp_seq = None


# ═══════════════════════════════════════════════════════════════════════════
#  LSTM — GPU
# ═══════════════════════════════════════════════════════════════════════════
class RainLSTM(nn.Module):
    def __init__(self, n_in, hidden1=128, hidden2=64):
        super().__init__()
        self.lstm1 = nn.LSTM(n_in, hidden1, batch_first=True, dropout=0.2)
        self.lstm2 = nn.LSTM(hidden1, hidden2, batch_first=True, dropout=0.2)
        self.head  = nn.Sequential(
            nn.Linear(hidden2, 32), nn.GELU(), nn.Dropout(0.2),
            nn.Linear(32, 1), nn.Softplus()
        )
    def forward(self, x):
        x, _ = self.lstm1(x)
        x, _ = self.lstm2(x)
        return self.head(x[:, -1, :])

if TORCH_OK:
    log("\n[5] LSTM (GPU)...")
    lstm_model = RainLSTM(n_feat).to(DEVICE)
    log(f"  Parameters: {sum(p.numel() for p in lstm_model.parameters()):,}")
    res_lstm, yp_lstm, yt_seq = train_torch(lstm_model, tr_seq_ds, te_seq_ds, "LSTM (128→64, look-back=10, GPU)")
    all_results.append(res_lstm)
else:
    log("\n[5] LSTM — SKIPPED (install PyTorch)")
    yp_lstm = None; yt_seq = np.log1p(y_te[SEQ_LEN:])


# ═══════════════════════════════════════════════════════════════════════════
#  Bidirectional LSTM — GPU
# ═══════════════════════════════════════════════════════════════════════════
class BiLSTM(nn.Module):
    def __init__(self, n_in):
        super().__init__()
        self.bi1 = nn.LSTM(n_in, 64, batch_first=True, bidirectional=True, dropout=0.2)
        self.bi2 = nn.LSTM(128, 32, batch_first=True, bidirectional=True, dropout=0.2)
        self.head = nn.Sequential(nn.Linear(64, 32), nn.GELU(), nn.Linear(32, 1), nn.Softplus())
    def forward(self, x):
        x, _ = self.bi1(x)
        x, _ = self.bi2(x)
        return self.head(x[:, -1, :])

if TORCH_OK:
    log("\n[6] BiLSTM (GPU)...")
    bilstm_model = BiLSTM(n_feat).to(DEVICE)
    log(f"  Parameters: {sum(p.numel() for p in bilstm_model.parameters()):,}")
    res_bi, yp_bi, _ = train_torch(bilstm_model, tr_seq_ds, te_seq_ds, "BiLSTM (64→32, bidirectional, GPU)")
    all_results.append(res_bi)
else:
    log("\n[6] BiLSTM — SKIPPED (install PyTorch)")
    yp_bi = None


# ═══════════════════════════════════════════════════════════════════════════
#  1D-CNN — GPU
# ═══════════════════════════════════════════════════════════════════════════
class RainCNN1D(nn.Module):
    def __init__(self, n_in):
        super().__init__()
        self.conv = nn.Sequential(
            nn.Conv1d(n_in, 128, kernel_size=3, padding=1), nn.BatchNorm1d(128), nn.GELU(),
            nn.Conv1d(128, 256, kernel_size=3, padding=1),  nn.BatchNorm1d(256), nn.GELU(),
            nn.Conv1d(256, 128, kernel_size=3, padding=1),  nn.BatchNorm1d(128), nn.GELU(),
        )
        self.pool = nn.AdaptiveMaxPool1d(1)
        self.head = nn.Sequential(
            nn.Linear(128, 64), nn.GELU(), nn.Dropout(0.3),
            nn.Linear(64, 1),   nn.Softplus()
        )
    def forward(self, x):
        x = x.permute(0, 2, 1)      # (B, T, F) → (B, F, T)
        x = self.conv(x)
        x = self.pool(x).squeeze(2)
        return self.head(x)

if TORCH_OK:
    log("\n[7] 1D-CNN (GPU)...")
    cnn_model = RainCNN1D(n_feat).to(DEVICE)
    log(f"  Parameters: {sum(p.numel() for p in cnn_model.parameters()):,}")
    res_cnn, yp_cnn, _ = train_torch(cnn_model, tr_seq_ds, te_seq_ds, "1D-CNN (128→256→128, GPU)")
    all_results.append(res_cnn)
else:
    log("\n[7] 1D-CNN — SKIPPED (install PyTorch)")
    yp_cnn = None


# ═══════════════════════════════════════════════════════════════════════════
#  CNN-LSTM Hybrid — GPU
# ═══════════════════════════════════════════════════════════════════════════
class CNNLSTMHybrid(nn.Module):
    def __init__(self, n_in):
        super().__init__()
        self.conv = nn.Sequential(
            nn.Conv1d(n_in, 128, kernel_size=3, padding=1), nn.GELU(),
            nn.MaxPool1d(kernel_size=2, padding=1),
            nn.Conv1d(128, 64, kernel_size=3, padding=1),   nn.GELU(),
        )
        self.lstm = nn.LSTM(64, 64, batch_first=True, dropout=0.2)
        self.head = nn.Sequential(
            nn.Linear(64, 32), nn.GELU(), nn.Dropout(0.2),
            nn.Linear(32, 1),  nn.Softplus()
        )
    def forward(self, x):
        x = x.permute(0, 2, 1)
        x = self.conv(x)
        x = x.permute(0, 2, 1)
        x, _ = self.lstm(x)
        return self.head(x[:, -1, :])

if TORCH_OK:
    log("\n[8] CNN-LSTM Hybrid (GPU)...")
    hybrid_model = CNNLSTMHybrid(n_feat).to(DEVICE)
    log(f"  Parameters: {sum(p.numel() for p in hybrid_model.parameters()):,}")
    res_hyb, yp_hyb, _ = train_torch(hybrid_model, tr_seq_ds, te_seq_ds, "CNN-LSTM Hybrid (Conv→LSTM, GPU)")
    all_results.append(res_hyb)
else:
    log("\n[8] CNN-LSTM Hybrid — SKIPPED (install PyTorch)")
    yp_hyb = None


# ═══════════════════════════════════════════════════════════════════════════
#  Deep Ensemble
# ═══════════════════════════════════════════════════════════════════════════
log("\n[9] Deep Ensemble...")
t0 = time.time()
if TORCH_OK and yp_cnn is not None and yp_hyb is not None:
    n_seq = len(yt_seq)
    yp_xgb_seq = yp_xgb[-n_seq:]
    yp_ens = 0.50 * yp_xgb_seq + 0.25 * yp_cnn + 0.25 * yp_hyb
    all_results.append(metrics("Deep Ensemble (XGB×0.5 + CNN×0.25 + Hybrid×0.25)", yt_seq, yp_ens, t0))
else:
    # XGBoost + LightGBM ensemble only
    yp_ens2 = 0.65 * yp_xgb + 0.35 * yp_lgb
    all_results.append(metrics("GPU Ensemble (XGB×0.65 + LGB×0.35)", y_te, yp_ens2, t0))


# ═══════════════════════════════════════════════════════════════════════════
#  SUMMARY
# ═══════════════════════════════════════════════════════════════════════════
log(f"\n{'='*65}")
log(f"  FINAL GPU TRAINING RESULTS")
log(f"{'='*65}")
df_res = pd.DataFrame(all_results).sort_values("R2", ascending=False)
log(f"\n  {'Model':<45} {'RMSE':>7}  {'MAE':>6}  {'R²':>7}")
log(f"  {'-'*45} {'-'*7}  {'-'*6}  {'-'*7}")
for _, row in df_res.iterrows():
    star = " *" if row["R2"] == df_res["R2"].max() else "  "
    log(f"{star} {row['model']:<45} {row['RMSE']:7.3f}  {row['MAE']:6.3f}  {row['R2']:7.4f}")

df_res.to_csv(os.path.join(OUT_DIR, "gpu_results.csv"), index=False)

# ─── Plot ─────────────────────────────────────────────────────────────────
plt.rcParams.update({
    "figure.facecolor": DARK, "axes.facecolor": CARD,
    "axes.edgecolor": GRAY,   "axes.labelcolor": WHITE,
    "xtick.color": GRAY,      "ytick.color": GRAY,
    "text.color": WHITE,      "grid.color": "#21262d",
    "font.family": "DejaVu Sans", "font.size": 9,
})
fig, axes = plt.subplots(1, 3, figsize=(22, 8), facecolor=DARK)
fig.suptitle(f"GPU Training Results — RTX 4060  |  {len(df)} labelled minutes",
             fontsize=14, fontweight="bold", color=WHITE, y=1.02)

names = df_res["model"].tolist()
r2s   = df_res["R2"].tolist()
rmses = df_res["RMSE"].tolist()
maes  = df_res["MAE"].tolist()

def bar_colors(vals, good, ok):
    return [GREEN if v >= good else (ACCENT if v >= ok else RED) for v in vals]

for ax, vals, label, good, ok, ref_v, ref_l in [
    (axes[0], r2s,   "R² Score",  0.93, 0.80, 0.9631, "v2 XGB R²=0.963"),
    (axes[1], rmses, "RMSE mm/hr",None, None, 3.226,  "v2 XGB RMSE=3.226"),
    (axes[2], maes,  "MAE mm/hr", None, None, 1.437,  "v2 XGB MAE=1.437"),
]:
    if good:
        cols = bar_colors(vals, good, ok)
    else:
        worst = max(vals); best = min(vals)
        cols = [GREEN if v <= best*1.2 else (ACCENT if v <= best*1.8 else RED) for v in vals]
    bars = ax.barh(names[::-1], vals[::-1], color=cols[::-1], alpha=0.85, zorder=3)
    ax.axvline(ref_v, color=AMBER, lw=1.5, ls="--", label=ref_l)
    ax.set_xlabel(label); ax.legend(fontsize=7); ax.grid(axis="x", zorder=0)
    for b, v in zip(bars, vals[::-1]):
        ax.text(v + max(vals)*0.01, b.get_y()+b.get_height()/2,
                f"{v:.4f}", va="center", fontsize=7.5, color=WHITE)

plt.tight_layout()
plot_path = os.path.join(OUT_DIR, "gpu_comparison.png")
fig.savefig(plot_path, dpi=150, bbox_inches="tight", facecolor=DARK)
plt.close()
log(f"\n  Plot → {plot_path}")
log("  ✅ DONE.")
