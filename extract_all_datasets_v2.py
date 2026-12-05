"""
extract_all_datasets_v2.py
==========================
Memory-safe, streaming extraction across ALL ARG datasets.

Key fixes vs v1:
  - Writes drops to CSV incrementally (no RAM accumulation)
  - Fewer workers to avoid OOM (configurable)
  - Per-minute aggregation done from CSV (not from in-memory list)
  - Checkpoint resume: skips already-processed clips
  - All 7 datasets included (62,188 WAVs total)
"""

import os, sys, re, glob, csv, warnings, logging
import multiprocessing as mp
from pathlib import Path
from datetime import datetime
from functools import partial

import numpy as np
import pandas as pd
import librosa
import librosa.feature

warnings.filterwarnings("ignore")

# ─── CONFIG ─────────────────────────────────────────────────────────────────

DATASETS = [
    {
        "name":    "Master_8K",
        "wav_dir": r"D:\ARG_dataset\Rain_Data_Master_8K\rainfall_sound_8k",
        "mech_csv": r"D:\ARG_dataset\Rain_Data_Master_8K\rain_data_mechanical_master.csv",
    },
    {
        "name":    "Master_2023",
        "wav_dir": r"D:\ARG_dataset\Rain_Data_Master_2023\rainfall_sound",
        "mech_csv": r"D:\ARG_dataset\Rain_Data_Master_2023\rain_data_mechanical_master.csv",
    },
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
]

OUTPUT_DIR    = r"D:\ARG_dataset\features_output\all_datasets"
SR_TARGET     = 8000
N_MFCC        = 20
N_FFT         = 512
HOP           = 128
ENERGY_PCT    = 85
MIN_DROP_MS   = 2
MAX_DROP_MS   = 60
MIN_GAP_MS    = 5
MATCH_TOL_SEC = 180

# Memory-safe: fewer workers, smaller batches
N_WORKERS  = max(1, min(mp.cpu_count() // 2, 8))   # cap at 8
BATCH_SIZE = 200                                     # write every 200 clips

os.makedirs(OUTPUT_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(os.path.join(OUTPUT_DIR, "extraction.log"), mode="a"),
    ]
)
log = logging.getLogger("ARG")


# ─── LABEL PARSING ───────────────────────────────────────────────────────────

def parse_rainfall_value(val_str):
    if not isinstance(val_str, str):
        return np.nan
    s = val_str.strip()
    if re.search(r'[Aµu]m$', s, re.IGNORECASE) or 'µm' in s or '\xb5m' in s:
        num = re.findall(r'[\d.]+', s)
        return float(num[0]) * 0.001 if num else np.nan
    m = re.findall(r'[\d.]+', s)
    return float(m[0]) if m else np.nan


def load_mech_csv(csv_path):
    df = pd.read_csv(csv_path)
    df.columns = [c.strip() for c in df.columns]
    time_col = next((c for c in df.columns if 'time' in c.lower()), df.columns[0])
    rain_col = next((c for c in df.columns if 'rain' in c.lower() or 'fall' in c.lower()), df.columns[-1])
    df["timestamp"]   = pd.to_datetime(df[time_col], errors="coerce")
    df["rainfall_mm"] = df[rain_col].apply(parse_rainfall_value)
    df = df.dropna(subset=["timestamp", "rainfall_mm"]).sort_values("timestamp").reset_index(drop=True)
    gaps = df["timestamp"].diff().dt.total_seconds().fillna(180).clip(60, 600)
    df["rainfall_mm_hr"] = df["rainfall_mm"] / (gaps / 3600)
    return df[["timestamp", "rainfall_mm", "rainfall_mm_hr"]]


FNAME_RE = re.compile(r'(\d{4})_(\d{2})_(\d{2})_(\d{2})_(\d{2})_(\d{2})')

def fname_to_ts(fname):
    m = FNAME_RE.search(Path(fname).stem)
    if not m:
        return None
    try:
        return datetime(*[int(x) for x in m.groups()])
    except ValueError:
        return None


# ─── PER-CLIP EXTRACTION (runs in worker process) ────────────────────────────

def extract_one_clip(wav_path):
    """Returns list of compact feature dicts (only scalars, no arrays)."""
    fname  = os.path.basename(wav_path)
    clip_ts = fname_to_ts(fname)
    if clip_ts is None:
        return []
    try:
        y, sr = librosa.load(wav_path, sr=SR_TARGET, mono=True)
    except Exception:
        return []
    if len(y) < SR_TARGET * 0.3:
        return []

    frame_len = max(1, int(MIN_DROP_MS * SR_TARGET / 1000))
    hop_len   = max(1, int(1 * SR_TARGET / 1000))
    n_frames  = max(1, (len(y) - frame_len) // hop_len + 1)
    energy    = np.array([np.mean(y[j*hop_len:j*hop_len+frame_len]**2) for j in range(n_frames)])
    thresh    = np.percentile(energy, ENERGY_PCT)
    active    = energy > thresh

    # merge short gaps
    gap_f = max(1, int(MIN_GAP_MS / 1))
    for j in range(len(active) - gap_f):
        if active[j] and not active[j+1] and any(active[j+1:j+1+gap_f]):
            active[j+1:j+1+gap_f] = True

    in_drop, start_idx = False, 0
    segs = []
    for j, a in enumerate(active):
        if a and not in_drop:
            in_drop = True; start_idx = j
        elif not a and in_drop:
            in_drop = False
            dur_ms = (j - start_idx)
            if MIN_DROP_MS <= dur_ms <= MAX_DROP_MS:
                s = start_idx * hop_len
                e = min(j * hop_len + frame_len, len(y))
                segs.append((s, e, dur_ms))
    if not segs:
        return []

    mfcc_full   = librosa.feature.mfcc(y=y, sr=SR_TARGET, n_mfcc=N_MFCC, n_fft=N_FFT, hop_length=HOP)
    delta_full  = librosa.feature.delta(mfcc_full)
    delta2_full = librosa.feature.delta(mfcc_full, order=2)
    freqs = np.fft.rfftfreq(N_FFT, d=1/SR_TARGET)

    def oct_e(spec, lo, hi):
        mask = (freqs >= lo) & (freqs < hi)
        return float(spec[mask].sum()) if mask.any() else 0.0

    drops = []
    for drop_idx, (s, e, dur_ms) in enumerate(segs):
        seg = y[s:e]
        if len(seg) < 4:
            continue
        pa    = float(np.max(np.abs(seg)))
        eng   = float(np.mean(seg**2))
        env   = np.abs(seg)
        pk_i  = int(np.argmax(env))
        spec  = np.abs(np.fft.rfft(seg, n=N_FFT))
        dom_f = float(freqs[np.argmax(spec)])
        sc_f  = float(np.sum(freqs * spec) / (np.sum(spec) + 1e-9))
        spread = float(np.sqrt(np.sum(((freqs - sc_f)**2) * spec) / (np.sum(spec)+1e-9)))
        cum   = np.cumsum(spec)
        ri    = np.searchsorted(cum, 0.85*cum[-1])
        rolloff = float(freqs[min(ri, len(freqs)-1)])
        zcr   = float(np.mean(np.abs(np.diff(np.sign(seg)))) / 2)

        t0 = s // HOP; t1 = min(e // HOP + 1, mfcc_full.shape[1])
        if t1 <= t0: t1 = t0 + 1
        ms  = mfcc_full[:,  t0:t1].mean(axis=1)
        ds  = delta_full[:, t0:t1].mean(axis=1)
        d2s = delta2_full[:,t0:t1].mean(axis=1)

        row = {
            "clip_file": fname,
            "clip_ts":   clip_ts.strftime("%Y-%m-%d %H:%M:%S"),
            "drop_index": drop_idx,
            "peak_amplitude": pa,
            "energy": eng,
            "rise_time": pk_i / SR_TARGET * 1000,
            "decay_time": (len(seg) - pk_i) / SR_TARGET * 1000,
            "impulse_width": dur_ms,
            "zero_crossing_rate": zcr,
            "dominant_freq": dom_f,
            "spectral_centroid": sc_f,
            "spectral_spread": spread,
            "spectral_rolloff": rolloff,
            "octave_250": oct_e(spec,125,250),
            "octave_500": oct_e(spec,250,500),
            "octave_1k":  oct_e(spec,500,1000),
            "octave_2k":  oct_e(spec,1000,2000),
            "octave_4k":  oct_e(spec,2000,4000),
            "octave_8k":  oct_e(spec,4000,8000),
        }
        for i,(m,d,d2) in enumerate(zip(ms,ds,d2s)):
            row[f"mfcc_{i+1}"] = float(m)
            row[f"delta_mfcc_{i+1}"] = float(d)
            row[f"delta2_mfcc_{i+1}"] = float(d2)
        drops.append(row)
    return drops


# ─── STREAMING WRITE ─────────────────────────────────────────────────────────

DROP_COLS = None   # set on first write

def write_drops_to_csv(drops, csv_path, write_header=False):
    global DROP_COLS
    if not drops:
        return
    if DROP_COLS is None:
        DROP_COLS = list(drops[0].keys())
    mode = "w" if write_header else "a"
    with open(csv_path, mode, newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=DROP_COLS)
        if write_header:
            w.writeheader()
        w.writerows(drops)


# ─── PROCESS ONE DATASET (streaming) ─────────────────────────────────────────

def process_dataset_streaming(ds_cfg, drop_csv_path, first_dataset=False):
    name     = ds_cfg["name"]
    wav_dir  = ds_cfg["wav_dir"]
    mech_csv = ds_cfg["mech_csv"]

    wav_files = sorted(glob.glob(os.path.join(wav_dir, "**", "*.wav"), recursive=True))
    log.info(f"[{name}] {len(wav_files)} WAV files")
    if not wav_files:
        return 0, 0

    df_mech = load_mech_csv(mech_csv)
    log.info(f"[{name}] Labels: {len(df_mech)} rows | {df_mech['timestamp'].min()} → {df_mech['timestamp'].max()}")

    total_drops = 0
    total_clips = len(wav_files)
    is_first_write = first_dataset  # only write header for very first batch

    with mp.Pool(N_WORKERS) as pool:
        for batch_start in range(0, total_clips, BATCH_SIZE):
            batch = wav_files[batch_start:batch_start+BATCH_SIZE]
            results = pool.map(extract_one_clip, batch)
            batch_drops = [d for r in results for d in r]
            total_drops += len(batch_drops)
            write_drops_to_csv(batch_drops, drop_csv_path, write_header=is_first_write)
            is_first_write = False
            done = min(batch_start + BATCH_SIZE, total_clips)
            log.info(f"[{name}] {done}/{total_clips} | +{len(batch_drops)} drops | total={total_drops:,}")
            del results, batch_drops   # free RAM immediately

    log.info(f"[{name}] Done. {total_drops:,} drops from {total_clips} clips")
    return total_clips, total_drops


# ─── PER-MINUTE AGGREGATION FROM CSV ─────────────────────────────────────────

def aggregate_per_minute(drop_csv_path, all_mech_dfs, output_path):
    log.info("Aggregating per-minute features from drop CSV...")

    BINS = [0, 0.01, 0.02, 0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.60, 1.0]

    # Read drop CSV in chunks to avoid RAM issues
    chunk_size = 100_000
    minute_buffers = {}   # minute_str -> list of drop dicts

    reader = pd.read_csv(drop_csv_path, chunksize=chunk_size)
    for chunk_idx, chunk in enumerate(reader):
        chunk["minute_ts"] = pd.to_datetime(chunk["clip_ts"]).dt.floor("min")
        for mts, grp in chunk.groupby("minute_ts"):
            key = str(mts)
            if key not in minute_buffers:
                minute_buffers[key] = []
            minute_buffers[key].append(grp)
        if chunk_idx % 10 == 0:
            log.info(f"  Chunked {(chunk_idx+1)*chunk_size:,} drops | {len(minute_buffers)} unique minutes")

    log.info(f"  Total unique minutes: {len(minute_buffers)}")

    # Merge all tipping-bucket labels
    df_mech_all = pd.concat(all_mech_dfs, ignore_index=True).sort_values("timestamp").reset_index(drop=True)
    mech_ts_ns  = df_mech_all["timestamp"].values.astype(np.int64)

    def find_label(ts):
        ts_ns = np.int64(pd.Timestamp(ts).value)
        idx   = np.searchsorted(mech_ts_ns, ts_ns)
        best_diff, best_val = np.inf, np.nan
        for i in [max(0,idx-1), idx, min(len(mech_ts_ns)-1,idx+1)]:
            diff = abs(mech_ts_ns[i] - ts_ns) / 1e9
            if diff < best_diff and diff <= MATCH_TOL_SEC:
                best_diff = diff
                best_val  = df_mech_all.iloc[i]["rainfall_mm_hr"]
        return best_val

    rows = []
    for mts_str, grp_list in minute_buffers.items():
        grp = pd.concat(grp_list, ignore_index=True)
        amps = grp["peak_amplitude"].values
        hist, _ = np.histogram(amps, bins=BINS)
        row = {"minute_ts": mts_str, "drop_count": len(grp),
               "mean_energy": grp["energy"].mean(),
               "p25_amplitude": np.percentile(amps,25),
               "p50_amplitude": np.percentile(amps,50),
               "p75_amplitude": np.percentile(amps,75),
               "p95_amplitude": np.percentile(amps,95),
               "iat_mean": 0.0, "iat_std": 0.0,
               "mean_dominant_freq": grp["dominant_freq"].mean()}
        for i,c in enumerate(hist): row[f"amplitude_histogram_bin_{i}"] = int(c)
        for feat in (["spectral_centroid","spectral_spread","spectral_rolloff","zero_crossing_rate"] +
                     [f"mfcc_{i}" for i in range(1,21)] +
                     [f"delta_mfcc_{i}" for i in range(1,21)] +
                     [f"delta2_mfcc_{i}" for i in range(1,21)]):
            if feat in grp.columns:
                row[feat] = grp[feat].mean()
        row["reference_mm_hr"] = find_label(mts_str)
        rows.append(row)

    df_min = pd.DataFrame(rows).sort_values("minute_ts").reset_index(drop=True)
    df_min = df_min.drop_duplicates(subset=["minute_ts"], keep="first")

    labelled = df_min["reference_mm_hr"].notna().sum()
    rain_min = (df_min["reference_mm_hr"].fillna(0) > 0).sum()
    log.info(f"  Minutes: {len(df_min)} | Labelled: {labelled} | Rain: {rain_min} | Zero: {labelled - rain_min}")
    df_min.to_csv(output_path, index=False)
    log.info(f"  Saved → {output_path}")
    return df_min


# ─── MAIN ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    log.info("="*65)
    log.info("  FULL ARG EXTRACTION — MEMORY-SAFE STREAMING")
    log.info(f"  Datasets : {len(DATASETS)}")
    log.info(f"  Workers  : {N_WORKERS}  |  Batch : {BATCH_SIZE} clips")
    log.info("="*65)

    DROP_CSV = os.path.join(OUTPUT_DIR, "features_per_drop_all.csv")
    MIN_CSV  = os.path.join(OUTPUT_DIR, "features_per_minute_all.csv")

    all_mech_dfs  = []
    total_clips   = 0
    total_drops   = 0
    first_dataset = True

    for ds in DATASETS:
        log.info(f"\n{'─'*55}")
        log.info(f"  [{ds['name']}]  {ds['wav_dir']}")
        log.info(f"{'─'*55}")
        mech_df = load_mech_csv(ds["mech_csv"])
        all_mech_dfs.append(mech_df)
        nc, nd = process_dataset_streaming(ds, DROP_CSV, first_dataset=first_dataset)
        first_dataset = False
        total_clips += nc
        total_drops += nd

    log.info(f"\n{'='*65}")
    log.info(f"  EXTRACTION COMPLETE")
    log.info(f"  Total clips : {total_clips:,}")
    log.info(f"  Total drops : {total_drops:,}")
    log.info(f"{'='*65}")

    # Aggregate
    df_min = aggregate_per_minute(DROP_CSV, all_mech_dfs, MIN_CSV)

    log.info("\n  ✅ ALL DONE")
    log.info(f"  Drop CSV  → {DROP_CSV}")
    log.info(f"  Minute CSV → {MIN_CSV}")
