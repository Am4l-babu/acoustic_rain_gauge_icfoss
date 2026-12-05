"""
extract_all_datasets.py
========================
Unified feature extraction across ALL ARG datasets:

  Dataset 1: Rain_Data_Master_2023
    - 7,251 WAVs (Nov 22 – Dec 02, 2023)
    - SR: 8kHz, Label: rain_data_mechanical_master.csv

  Dataset 2: Rain_Data_Master_8K
    - 36,777 WAVs (Nov 22, 2023 – May 30, 2024)
    - SR: 8kHz, Label: rain_data_mechanical_master.csv
    - Note: some entries use µm (micrometers) → converted to mm

  Dataset 3: Dec 2023 with mech
    - 18,160 WAVs across 5 rain days (Dec 2–18, 2023)
    - SR: varies, Label: December_2023_mechanical_rainfall_data.csv

Total: ~62,188 WAVs → merged, deduplicated, labelled, extracted
Output: D:/ARG_dataset/features_output/all_datasets/features_per_minute.csv
"""

import os, sys, re, glob, warnings, logging, multiprocessing as mp
from pathlib import Path
from datetime import datetime
from collections import defaultdict
from functools import partial

import numpy as np
import pandas as pd
import scipy.signal as signal
import scipy.io.wavfile as wavfile
warnings.filterwarnings("ignore")

try:
    import librosa
    import librosa.feature
except ImportError:
    print("ERROR: librosa not found"); sys.exit(1)

# ─── CONFIG ─────────────────────────────────────────────────────────────────

DATASETS = [
    # ── Dataset 1: Master 8K (largest — Nov 2023 to May 2024) ──────────────
    {
        "name":    "Master_8K",
        "wav_dir": r"D:\ARG_dataset\Rain_Data_Master_8K\rainfall_sound_8k",
        "mech_csv": r"D:\ARG_dataset\Rain_Data_Master_8K\rain_data_mechanical_master.csv",
    },
    # ── Dataset 2: Master 2023 (Nov 22 – Dec 02 2023) ──────────────────────
    {
        "name":    "Master_2023",
        "wav_dir": r"D:\ARG_dataset\Rain_Data_Master_2023\rainfall_sound",
        "mech_csv": r"D:\ARG_dataset\Rain_Data_Master_2023\rain_data_mechanical_master.csv",
    },
    # ── Dataset 3: Dec 2023 rain events (5 separate days) ──────────────────
    {
        "name":    "Dec2023_12_02",
        "wav_dir": r"D:\ARG_dataset\Dec 2023 with mech\2023_12_02",
        "mech_csv": r"D:\ARG_dataset\Dec 2023 with mech\December_2023_mechanical_rainfall_data.csv",
    },
    {
        "name":    "Dec2023_12_08",
        "wav_dir": r"D:\ARG_dataset\Dec 2023 with mech\2023_12_08",
        "mech_csv": r"D:\ARG_dataset\Dec 2023 with mech\December_2023_mechanical_rainfall_data.csv",
    },
    {
        "name":    "Dec2023_12_16",
        "wav_dir": r"D:\ARG_dataset\Dec 2023 with mech\2023_12_16",
        "mech_csv": r"D:\ARG_dataset\Dec 2023 with mech\December_2023_mechanical_rainfall_data.csv",
    },
    {
        "name":    "Dec2023_12_17",
        "wav_dir": r"D:\ARG_dataset\Dec 2023 with mech\2023_12_17",
        "mech_csv": r"D:\ARG_dataset\Dec 2023 with mech\December_2023_mechanical_rainfall_data.csv",
    },
    {
        "name":    "Dec2023_12_18",
        "wav_dir": r"D:\ARG_dataset\Dec 2023 with mech\2023_12_18",
        "mech_csv": r"D:\ARG_dataset\Dec 2023 with mech\December_2023_mechanical_rainfall_data.csv",
    },
    # NOTE: D:\ARG_dataset\features_output\sample_wavs (100 files) is EXCLUDED
    # — it contains test/demo clips, not labelled field recordings
]

OUTPUT_DIR   = r"D:\ARG_dataset\features_output\all_datasets"
SR_TARGET    = 8000
N_MFCC       = 20
N_FFT        = 512
HOP          = 128
ENERGY_THRESHOLD_PERCENTILE = 85
MIN_DROP_MS  = 2
MAX_DROP_MS  = 60
MIN_DROP_GAP_MS = 5
N_WORKERS    = max(1, mp.cpu_count() - 1)
MATCH_TOL_SEC = 180   # 3-minute tipping-bucket tolerance

os.makedirs(OUTPUT_DIR, exist_ok=True)
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s | %(levelname)s | %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("ARG")


# ─── LABEL PARSING ──────────────────────────────────────────────────────────

def parse_rainfall_value(val_str):
    """
    Parse rainfall strings like '1.40 mm', '200 µm', '0 mm'.
    µm → mm conversion: 1 µm = 0.001 mm
    Returns float mm per 3-min interval, or NaN.
    """
    if not isinstance(val_str, str):
        return np.nan
    s = val_str.strip()
    # micrometres  e.g. "200 µm" or "200 Aµm" (garbled encoding)
    if re.search(r'[Aµu]m$', s, re.IGNORECASE) or 'µm' in s or '\xb5m' in s:
        num = re.findall(r'[\d.]+', s)
        return float(num[0]) * 0.001 if num else np.nan
    # millimetres  e.g. "1.40 mm" or "0 mm"
    m = re.findall(r'[\d.]+', s)
    if m:
        return float(m[0])
    return np.nan


def load_mech_csv(csv_path):
    """
    Load tipping-bucket CSV → DataFrame with:
      timestamp (datetime), rainfall_mm (per 3-min), rainfall_mm_hr (rate)
    """
    df = pd.read_csv(csv_path)
    df.columns = [c.strip() for c in df.columns]

    # find time column
    time_col = next((c for c in df.columns if 'time' in c.lower()), df.columns[0])
    rain_col = next((c for c in df.columns if 'rain' in c.lower() or 'fall' in c.lower()),
                    df.columns[-1])

    df["timestamp"]    = pd.to_datetime(df[time_col], errors="coerce")
    df["rainfall_mm"]  = df[rain_col].apply(parse_rainfall_value)
    df = df.dropna(subset=["timestamp", "rainfall_mm"]).reset_index(drop=True)
    df = df.sort_values("timestamp").reset_index(drop=True)

    # Inter-bucket gap to compute mm/hr rate
    if len(df) > 1:
        gaps = df["timestamp"].diff().dt.total_seconds().fillna(180)
        gaps = gaps.clip(60, 600)          # clamp between 1–10 min
        df["interval_sec"] = gaps
    else:
        df["interval_sec"] = 180

    df["rainfall_mm_hr"] = df["rainfall_mm"] / (df["interval_sec"] / 3600)
    df = df[["timestamp", "rainfall_mm", "rainfall_mm_hr", "interval_sec"]]
    return df


# ─── FILENAME → TIMESTAMP ────────────────────────────────────────────────────

FNAME_RE = re.compile(r'(\d{4})_(\d{2})_(\d{2})_(\d{2})_(\d{2})_(\d{2})')

def fname_to_ts(fname):
    m = FNAME_RE.search(Path(fname).stem)
    if not m:
        return None
    yr, mo, dy, hr, mi, sc = [int(x) for x in m.groups()]
    try:
        return datetime(yr, mo, dy, hr, mi, sc)
    except ValueError:
        return None


# ─── PER-CLIP FEATURE EXTRACTION ─────────────────────────────────────────────

def extract_one_clip(wav_path, sr_target=SR_TARGET):
    """Return list of per-drop feature dicts for one WAV clip."""
    fname = os.path.basename(wav_path)
    clip_ts = fname_to_ts(fname)
    if clip_ts is None:
        return []

    try:
        y, sr = librosa.load(wav_path, sr=sr_target, mono=True)
    except Exception:
        return []

    if len(y) < sr_target * 0.5:   # skip clips shorter than 0.5 s
        return []

    # ── Drop detection via short-time energy ─────────────────────────────
    frame_ms  = 2
    hop_ms    = 1
    frame_len = max(1, int(frame_ms * sr_target / 1000))
    hop_len   = max(1, int(hop_ms   * sr_target / 1000))

    n_frames = max(1, (len(y) - frame_len) // hop_len + 1)
    energy   = np.array([
        np.mean(y[j*hop_len : j*hop_len + frame_len] ** 2)
        for j in range(n_frames)
    ])
    thresh  = np.percentile(energy, ENERGY_THRESHOLD_PERCENTILE)
    active  = energy > thresh

    # merge short gaps
    min_gap_frames = max(1, int(MIN_DROP_GAP_MS / hop_ms))
    for j in range(len(active) - min_gap_frames):
        if active[j] and not active[j+1]:
            if any(active[j+1:j+1+min_gap_frames]):
                active[j+1:j+1+min_gap_frames] = True

    # find segments
    in_drop, start_idx = False, 0
    segs = []
    for j, a in enumerate(active):
        if a and not in_drop:
            in_drop = True; start_idx = j
        elif not a and in_drop:
            in_drop = False
            dur_ms = (j - start_idx) * hop_ms
            if MIN_DROP_MS <= dur_ms <= MAX_DROP_MS:
                s = start_idx * hop_len
                e = min(j * hop_len + frame_len, len(y))
                segs.append((s, e, dur_ms))

    if not segs:
        return []

    # ── MFCC of whole clip for delta computation ──────────────────────────
    mfcc_full   = librosa.feature.mfcc(y=y, sr=sr_target, n_mfcc=N_MFCC,
                                        n_fft=N_FFT, hop_length=HOP)
    delta_full  = librosa.feature.delta(mfcc_full)
    delta2_full = librosa.feature.delta(mfcc_full, order=2)

    drops = []
    for drop_idx, (s, e, dur_ms) in enumerate(segs):
        seg = y[s:e]
        if len(seg) < 4:
            continue

        # Time-domain
        pa    = float(np.max(np.abs(seg)))
        eng   = float(np.mean(seg**2))
        env   = np.abs(seg)
        peak_i = int(np.argmax(env))
        rise_t = peak_i / sr_target * 1000
        decay_t = (len(seg) - peak_i) / sr_target * 1000
        zcr   = float(librosa.feature.zero_crossing_rate(seg).mean())

        # Frequency-domain
        spec  = np.abs(np.fft.rfft(seg, n=N_FFT))
        freqs = np.fft.rfftfreq(N_FFT, d=1/sr_target)
        dom_f = float(freqs[np.argmax(spec)])
        sc_f  = float(np.sum(freqs * spec) / (np.sum(spec) + 1e-9))
        spread = float(np.sqrt(np.sum(((freqs - sc_f)**2) * spec) / (np.sum(spec) + 1e-9)))
        cum   = np.cumsum(spec)
        rolloff_idx = np.searchsorted(cum, 0.85 * cum[-1])
        rolloff = float(freqs[min(rolloff_idx, len(freqs)-1)])

        def octave_energy(flo, fhi):
            mask = (freqs >= flo) & (freqs < fhi)
            return float(spec[mask].sum()) if mask.any() else 0.0

        # MFCC for this drop segment
        t_start = s // HOP
        t_end   = min(e // HOP + 1, mfcc_full.shape[1])
        if t_end <= t_start:
            t_end = t_start + 1
        mfcc_seg   = mfcc_full[:, t_start:t_end].mean(axis=1)
        delta_seg  = delta_full[:, t_start:t_end].mean(axis=1)
        delta2_seg = delta2_full[:, t_start:t_end].mean(axis=1)

        row = {
            "clip_file": fname,
            "clip_ts":   clip_ts,
            "drop_index": drop_idx,
            "peak_amplitude": pa,
            "energy":         eng,
            "rise_time":      rise_t,
            "decay_time":     decay_t,
            "impulse_width":  dur_ms,
            "zero_crossing_rate": zcr,
            "dominant_freq":  dom_f,
            "spectral_centroid": sc_f,
            "spectral_spread":   spread,
            "spectral_rolloff":  rolloff,
            "octave_250":  octave_energy(125, 250),
            "octave_500":  octave_energy(250, 500),
            "octave_1k":   octave_energy(500, 1000),
            "octave_2k":   octave_energy(1000, 2000),
            "octave_4k":   octave_energy(2000, 4000),
            "octave_8k":   octave_energy(4000, 8000),
        }
        for i, v in enumerate(mfcc_seg):
            row[f"mfcc_{i+1}"] = float(v)
        for i, v in enumerate(delta_seg):
            row[f"delta_mfcc_{i+1}"] = float(v)
        for i, v in enumerate(delta2_seg):
            row[f"delta2_mfcc_{i+1}"] = float(v)
        drops.append(row)

    return drops


# ─── PROCESS ONE DATASET ─────────────────────────────────────────────────────

def process_dataset(ds_cfg):
    name     = ds_cfg["name"]
    wav_dir  = ds_cfg["wav_dir"]
    mech_csv = ds_cfg["mech_csv"]

    wav_files = sorted(glob.glob(os.path.join(wav_dir, "**", "*.wav"), recursive=True))
    log.info(f"[{name}] {len(wav_files)} WAV files found")

    if not wav_files:
        return pd.DataFrame(), pd.DataFrame()

    # Load labels
    df_mech = load_mech_csv(mech_csv)
    log.info(f"[{name}] {len(df_mech)} label rows ({df_mech['timestamp'].min()} → {df_mech['timestamp'].max()})")

    # Extract drops in parallel
    worker_fn = partial(extract_one_clip, sr_target=SR_TARGET)
    all_drops = []
    batch_size = 500
    total = len(wav_files)

    with mp.Pool(N_WORKERS) as pool:
        for batch_start in range(0, total, batch_size):
            batch = wav_files[batch_start:batch_start+batch_size]
            results = pool.map(worker_fn, batch)
            for r in results:
                all_drops.extend(r)
            done = min(batch_start + batch_size, total)
            log.info(f"[{name}] {done}/{total} clips | {len(all_drops)} drops so far")

    if not all_drops:
        log.warning(f"[{name}] No drops extracted!")
        return pd.DataFrame(), pd.DataFrame()

    df_drop = pd.DataFrame(all_drops)
    df_drop["clip_ts"] = pd.to_datetime(df_drop["clip_ts"])
    df_drop["dataset"] = name

    # ── Aggregate per minute ──────────────────────────────────────────────
    df_drop["minute_ts"] = df_drop["clip_ts"].dt.floor("min")

    AMPLITUDE_BINS = [0, 0.01, 0.02, 0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.60, 1.0]

    def agg_minute(grp):
        amps = grp["peak_amplitude"].values
        hist, _ = np.histogram(amps, bins=AMPLITUDE_BINS)
        row = {
            "drop_count":       len(grp),
            "mean_energy":      grp["energy"].mean(),
            "p25_amplitude":    np.percentile(amps, 25),
            "p50_amplitude":    np.percentile(amps, 50),
            "p75_amplitude":    np.percentile(amps, 75),
            "p95_amplitude":    np.percentile(amps, 95),
            "iat_mean":         grp["clip_ts"].diff().dt.total_seconds().mean() or 0,
            "iat_std":          grp["clip_ts"].diff().dt.total_seconds().std() or 0,
            "mean_dominant_freq": grp["dominant_freq"].mean(),
        }
        for i, c in enumerate(hist):
            row[f"amplitude_histogram_bin_{i}"] = int(c)
        for feat in ["spectral_centroid","spectral_spread","spectral_rolloff",
                     "zero_crossing_rate"] + \
                    [f"mfcc_{i}" for i in range(1,21)] + \
                    [f"delta_mfcc_{i}" for i in range(1,21)] + \
                    [f"delta2_mfcc_{i}" for i in range(1,21)]:
            if feat in grp.columns:
                row[feat] = grp[feat].mean()
        return pd.Series(row)

    df_min = df_drop.groupby("minute_ts").apply(agg_minute, include_groups=False).reset_index()

    # ── Merge tipping-bucket labels ───────────────────────────────────────
    df_mech_sorted = df_mech.sort_values("timestamp").reset_index(drop=True)
    mech_ts = df_mech_sorted["timestamp"].values.astype(np.int64)

    def find_label(ts):
        ts_ns = np.int64(pd.Timestamp(ts).value)
        idx = np.searchsorted(mech_ts, ts_ns)
        best_diff = np.inf
        best_val  = np.nan
        for i in [max(0, idx-1), idx, min(len(mech_ts)-1, idx+1)]:
            diff = abs(mech_ts[i] - ts_ns) / 1e9
            if diff < best_diff and diff <= MATCH_TOL_SEC:
                best_diff = diff
                best_val  = df_mech_sorted.iloc[i]["rainfall_mm_hr"]
        return best_val

    df_min["reference_mm_hr"] = df_min["minute_ts"].apply(find_label)
    df_min["dataset"] = name

    matched = df_min["reference_mm_hr"].notna().sum()
    log.info(f"[{name}] {len(df_min)} minutes | {matched} labelled ({matched/len(df_min)*100:.1f}%)")
    return df_drop, df_min


# ─── MAIN ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    log.info("=" * 65)
    log.info("  FULL ARG DATASET EXTRACTION")
    log.info(f"  Datasets: {len(DATASETS)}")
    log.info(f"  Workers : {N_WORKERS}")
    log.info("=" * 65)

    all_drops_list = []
    all_mins_list  = []

    for ds in DATASETS:
        log.info(f"\n{'─'*55}")
        log.info(f"  Processing: {ds['name']}")
        log.info(f"  WAV dir  : {ds['wav_dir']}")
        log.info(f"{'─'*55}")
        df_d, df_m = process_dataset(ds)
        if not df_d.empty:
            all_drops_list.append(df_d)
        if not df_m.empty:
            all_mins_list.append(df_m)

    # ── Merge all datasets ────────────────────────────────────────────────
    log.info("\n" + "="*65)
    log.info("  MERGING ALL DATASETS")
    log.info("="*65)

    df_drops_all = pd.concat(all_drops_list, ignore_index=True) if all_drops_list else pd.DataFrame()
    df_mins_all  = pd.concat(all_mins_list,  ignore_index=True) if all_mins_list  else pd.DataFrame()

    if not df_mins_all.empty:
        df_mins_all = df_mins_all.sort_values("minute_ts").reset_index(drop=True)
        # deduplicate same minute across overlapping datasets (keep first)
        df_mins_all = df_mins_all.drop_duplicates(subset=["minute_ts"], keep="first")
        log.info(f"  Total minutes (after dedup): {len(df_mins_all)}")
        log.info(f"  Labelled minutes            : {df_mins_all['reference_mm_hr'].notna().sum()}")
        log.info(f"  Date range: {df_mins_all['minute_ts'].min()} → {df_mins_all['minute_ts'].max()}")
        log.info(f"  Datasets  : {df_mins_all['dataset'].value_counts().to_dict()}")

        rain_min = (df_mins_all["reference_mm_hr"].fillna(0) > 0).sum()
        log.info(f"  Rain minutes (>0 mm/hr) : {rain_min}")
        log.info(f"  Zero minutes            : {len(df_mins_all) - rain_min}")

    # ── Save ──────────────────────────────────────────────────────────────
    drops_path = os.path.join(OUTPUT_DIR, "features_per_drop_all.csv")
    mins_path  = os.path.join(OUTPUT_DIR, "features_per_minute_all.csv")

    if not df_drops_all.empty:
        df_drops_all.to_csv(drops_path, index=False)
        log.info(f"\n  Per-drop CSV  → {drops_path}")
        log.info(f"  Total drops   : {len(df_drops_all):,}")

    if not df_mins_all.empty:
        df_mins_all.to_csv(mins_path, index=False)
        log.info(f"  Per-minute CSV → {mins_path}")

    log.info("\n  ✅ EXTRACTION COMPLETE")
    log.info("="*65)
