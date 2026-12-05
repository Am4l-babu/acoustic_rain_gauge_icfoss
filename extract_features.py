"""
extract_features.py
====================
Full feature extraction pipeline for the Acoustic Rain Gauge project.

Produces TWO output CSVs:
  1. features_per_drop.csv   — one row per detected rain drop (per 10-s WAV clip)
  2. features_per_minute.csv — one row per minute, with aggregated acoustic
                               features + environmental stubs + tipping bucket target

Features extracted
------------------
Time-domain (per drop):
    peak_amplitude, energy, rise_time, decay_time,
    impulse_width, zero_crossing_rate

Frequency-domain (per drop):
    dominant_freq, spectral_centroid, spectral_spread,
    spectral_rolloff, octave_250, octave_500, octave_1k,
    octave_2k, octave_4k, octave_8k

MFCC (per drop):
    mfcc_1..20, delta_mfcc_1..20, delta2_mfcc_1..20

Window aggregates (per minute):
    drop_count, mean_energy, p25/p50/p75/p95_amplitude,
    iat_mean, iat_std, mean_dominant_freq,
    amplitude_histogram_bin_0..9

Environmental (per minute) — filled with NaN stubs unless a CSV is provided:
    wind_speed, wind_direction, temperature, humidity, pressure

Target (per minute):
    reference_mm_hr  ← converted from tipping-bucket readings

USAGE
-----
Edit the CONFIG section below, then run:
    python extract_features.py

Or call from another script:
    from extract_features import run_extraction
    df_drop, df_min = run_extraction(WAV_DIR, MECH_CSV, OUTPUT_DIR)
"""

import os
import sys
import re
import glob
import warnings
import logging
import multiprocessing as mp
from pathlib import Path
from datetime import datetime, timedelta
from collections import defaultdict
from functools import partial

import numpy as np
import pandas as pd
import scipy.signal as signal
import scipy.io.wavfile as wavfile

warnings.filterwarnings("ignore")

# ── Try importing librosa (required) ──────────────────────────────────────────
try:
    import librosa
    import librosa.feature
    import librosa.effects
    LIBROSA_OK = True
except ImportError:
    LIBROSA_OK = False
    print("ERROR: librosa not found. Install with:  pip install librosa")
    sys.exit(1)

# ─────────────────────────────────────────────────────────────────────────────
# ▶▶▶  EDIT THIS CONFIG SECTION  ◀◀◀
# ─────────────────────────────────────────────────────────────────────────────

# Directory containing the 10-second WAV files
# The filenames must encode timestamps, e.g.:  2023_11_22_18_22_35_519353.wav
WAV_DIR = r"D:\ARG_dataset\Rain_Data_Master_2023\rainfall_sound"

# Tipping bucket CSV — columns: 'Time' and the rainfall column (auto-detected)
# Set to None to skip label merging (you'll still get acoustic features)
MECH_CSV = r"D:\ARG_dataset\Rain_Data_Master_2023\rain_data_mechanical_master.csv"

# Optional environmental CSV with columns:
#   timestamp, wind_speed, wind_direction, temperature, humidity, pressure
# Set to None if not available (columns will be NaN)
ENV_CSV = None

# Output directory
OUTPUT_DIR = r"D:\ARG_dataset\features_output"

# Audio parameters
SR_TARGET = 8000          # Hz — resample everything to this rate
CLIP_DURATION_SEC = 10    # Each WAV file covers ~10 seconds

# Drop detection parameters
ENERGY_THRESHOLD_PERCENTILE = 85   # Short-time energy percentile for drop gate
MIN_DROP_DURATION_MS = 2           # Minimum drop event duration (ms)
MAX_DROP_DURATION_MS = 60          # Maximum drop event duration (ms)
MIN_DROP_GAP_MS = 5                # Minimum silence gap between drops (ms)

# MFCC
N_MFCC = 20
N_FFT  = 512
HOP    = 128

# Parallelism — use all logical CPU cores (set to 1 to disable)
N_WORKERS = max(1, mp.cpu_count())

# Tipping bucket interval tolerance (seconds) for timestamp matching
MATCH_TOLERANCE_SEC = 120

# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════════
#  SECTION 1 — Timestamp parsing from filename
# ═══════════════════════════════════════════════════════════════════════════

_TS_PATTERNS = [
    # 2023_11_22_18_22_35_519353  or  2023_11_22_18_22_35
    re.compile(r"(\d{4})_(\d{2})_(\d{2})_(\d{2})_(\d{2})_(\d{2})"),
    # 2023-11-22_18-22-35  or  2023-11-22T18:22:35
    re.compile(r"(\d{4})[-](\d{2})[-](\d{2})[_T](\d{2})[-:](\d{2})[-:](\d{2})"),
    # 20231122182235 (14 digits compact)
    re.compile(r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})"),
]

def parse_timestamp_from_filename(fname: str) -> pd.Timestamp | None:
    """Extract datetime from a WAV filename. Returns None if undetected."""
    stem = Path(fname).stem
    for pat in _TS_PATTERNS:
        m = pat.search(stem)
        if m:
            try:
                yr, mo, dy, hr, mn, sc = [int(g) for g in m.groups()[:6]]
                return pd.Timestamp(yr, mo, dy, hr, mn, sc)
            except Exception:
                continue
    # Unix epoch fallback (10 or 13 digits)
    ep = re.search(r"(\d{10,13})", stem)
    if ep:
        try:
            val = int(ep.group(1))
            if val > 1e12:
                val //= 1000  # milliseconds
            return pd.Timestamp(val, unit="s")
        except Exception:
            pass
    return None


# ═══════════════════════════════════════════════════════════════════════════
#  SECTION 2 — Audio loading
# ═══════════════════════════════════════════════════════════════════════════

def load_wav(path: str, sr_target: int) -> tuple[np.ndarray, int]:
    """Load a WAV file, convert to mono float32, and resample to sr_target."""
    try:
        y, sr = librosa.load(path, sr=sr_target, mono=True)
        return y.astype(np.float32), sr_target
    except Exception:
        pass
    # Fallback: scipy
    try:
        sr, y = wavfile.read(path)
        if y.ndim > 1:
            y = y.mean(axis=1)
        y = y.astype(np.float32)
        max_v = np.abs(y).max()
        if max_v > 0:
            y /= max_v
        if sr != sr_target:
            n_out = int(len(y) * sr_target / sr)
            y = np.interp(np.linspace(0, len(y) - 1, n_out),
                          np.arange(len(y)), y).astype(np.float32)
        return y, sr_target
    except Exception as e:
        raise RuntimeError(f"Cannot load {path}: {e}")


# ═══════════════════════════════════════════════════════════════════════════
#  SECTION 3 — Drop detection (energy-based segmentation)
# ═══════════════════════════════════════════════════════════════════════════

def detect_drops(y: np.ndarray, sr: int,
                 energy_pct: float = ENERGY_THRESHOLD_PERCENTILE,
                 min_dur_ms: float = MIN_DROP_DURATION_MS,
                 max_dur_ms: float = MAX_DROP_DURATION_MS,
                 min_gap_ms: float = MIN_DROP_GAP_MS) -> list[tuple[int, int]]:
    """
    Segment rain drop events using short-time energy thresholding.

    Returns a list of (start_sample, end_sample) tuples.
    """
    frame_len = max(16, int(sr * 0.002))   # 2 ms frames
    hop = frame_len // 2

    # Short-time energy
    frames = librosa.util.frame(y, frame_length=frame_len, hop_length=hop)
    energy = np.mean(frames ** 2, axis=0)

    # Adaptive threshold
    threshold = np.percentile(energy, energy_pct)

    # Binary mask on frames
    active = energy > threshold

    # Convert frame indices → sample indices and merge
    min_dur_frames = max(1, int(min_dur_ms / 1000 * sr / hop))
    max_dur_frames = int(max_dur_ms / 1000 * sr / hop)
    min_gap_frames = max(1, int(min_gap_ms / 1000 * sr / hop))

    drops = []
    in_drop = False
    start_f = 0
    gap_count = 0

    for i, a in enumerate(active):
        if a:
            if not in_drop:
                in_drop = True
                start_f = i
            gap_count = 0
        else:
            if in_drop:
                gap_count += 1
                if gap_count > min_gap_frames:
                    dur = i - start_f - gap_count
                    if min_dur_frames <= dur <= max_dur_frames:
                        s = start_f * hop
                        e = min((i - gap_count) * hop + frame_len, len(y))
                        drops.append((s, e))
                    in_drop = False
                    gap_count = 0

    # Handle drop that runs to end
    if in_drop:
        dur = len(active) - start_f
        if min_dur_frames <= dur <= max_dur_frames:
            s = start_f * hop
            e = len(y)
            drops.append((s, e))

    return drops


# ═══════════════════════════════════════════════════════════════════════════
#  SECTION 4 — Per-drop feature extraction
# ═══════════════════════════════════════════════════════════════════════════

def octave_band_energy(y: np.ndarray, sr: int, center_hz: float) -> float:
    """
    Compute RMS energy in an octave band centred at center_hz.
    Pass-band: [center_hz / sqrt(2), center_hz * sqrt(2)]
    """
    low  = center_hz / np.sqrt(2)
    high = min(center_hz * np.sqrt(2), sr / 2 - 1)
    if low >= sr / 2:
        return 0.0
    sos = signal.butter(4, [low, high], btype="bandpass",
                        fs=sr, output="sos")
    y_filt = signal.sosfilt(sos, y)
    return float(np.sqrt(np.mean(y_filt ** 2)))


def extract_drop_features(drop: np.ndarray, sr: int,
                          n_mfcc: int = N_MFCC,
                          n_fft: int = N_FFT,
                          hop: int = HOP) -> dict:
    """
    Extract all per-drop features from a short audio segment.

    Returns a flat dict.
    """
    if len(drop) < 4:
        return {}

    feats = {}
    abs_y = np.abs(drop)

    # ── Time-domain ──────────────────────────────────────────────────────
    feats["peak_amplitude"]    = float(abs_y.max())
    feats["energy"]            = float(np.mean(drop ** 2))

    # Rise time: sample of peak
    peak_idx = int(np.argmax(abs_y))
    feats["rise_time"]         = float(peak_idx / sr)            # seconds

    # Decay time: from peak to last sample > 10% of peak
    peak_val = abs_y[peak_idx]
    tail = abs_y[peak_idx:]
    decay_end = np.where(tail < 0.1 * peak_val)[0]
    feats["decay_time"] = float(decay_end[0] / sr) if len(decay_end) else float(len(tail) / sr)

    feats["impulse_width"]     = float(len(drop) / sr)           # total duration (s)
    feats["zero_crossing_rate"] = float(
        librosa.feature.zero_crossing_rate(drop, hop_length=len(drop))[0, 0]
    )

    # ── Frequency-domain ─────────────────────────────────────────────────
    n_fft_use = min(n_fft, len(drop))
    # Make n_fft_use a power-of-two for speed
    n_fft_use = 2 ** int(np.floor(np.log2(n_fft_use))) if n_fft_use >= 4 else 4

    S = np.abs(librosa.stft(drop, n_fft=n_fft_use, hop_length=max(1, n_fft_use // 4)))
    freqs = librosa.fft_frequencies(sr=sr, n_fft=n_fft_use)
    power = S ** 2

    # Dominant frequency (peak of mean power spectrum)
    mean_power = power.mean(axis=1)
    feats["dominant_freq"] = float(freqs[np.argmax(mean_power)])

    # Spectral centroid (mean across frames)
    sc = librosa.feature.spectral_centroid(S=S + 1e-10, sr=sr, n_fft=n_fft_use)
    feats["spectral_centroid"] = float(sc.mean())

    # Spectral spread (weighted std of frequency around centroid)
    weights = mean_power / (mean_power.sum() + 1e-10)
    spread = np.sqrt(np.sum(weights * (freqs - feats["spectral_centroid"]) ** 2))
    feats["spectral_spread"] = float(spread)

    # Spectral roll-off at 85%
    ro = librosa.feature.spectral_rolloff(S=S + 1e-10, sr=sr,
                                           n_fft=n_fft_use, roll_percent=0.85)
    feats["spectral_rolloff"] = float(ro.mean())

    # Octave-band energies (250 Hz, 500 Hz, 1k, 2k, 4k, 8k)
    for centre in [250, 500, 1000, 2000, 4000, 8000]:
        key = f"octave_{centre // 1000}k" if centre >= 1000 else f"octave_{centre}"
        feats[key] = octave_band_energy(drop, sr, float(centre))

    # ── MFCC (mean of 20 + delta + delta2) ───────────────────────────────
    hop_use = max(1, min(hop, len(drop) // 4))
    mfcc = librosa.feature.mfcc(y=drop, sr=sr, n_mfcc=n_mfcc,
                                  n_fft=n_fft_use, hop_length=hop_use)
    # delta width must be odd and <= number of frames; default width=9
    n_frames = mfcc.shape[1]
    delta_width = min(9, n_frames)
    if delta_width % 2 == 0:
        delta_width = max(1, delta_width - 1)   # ensure odd
    d1   = librosa.feature.delta(mfcc, width=delta_width)
    d2   = librosa.feature.delta(mfcc, order=2, width=delta_width)

    for i in range(n_mfcc):
        feats[f"mfcc_{i+1}"]         = float(mfcc[i].mean())
        feats[f"delta_mfcc_{i+1}"]   = float(d1[i].mean())
        feats[f"delta2_mfcc_{i+1}"]  = float(d2[i].mean())

    return feats


# ═══════════════════════════════════════════════════════════════════════════
#  SECTION 5 — Per-minute window aggregation
# ═══════════════════════════════════════════════════════════════════════════

def aggregate_minute_window(drop_rows: pd.DataFrame,
                             minute_ts: pd.Timestamp) -> dict:
    """
    Aggregate per-drop rows belonging to one 1-minute window.
    Returns a dict of per-minute features.
    """
    agg = {"minute_ts": minute_ts}

    n = len(drop_rows)
    agg["drop_count"] = n

    if n == 0:
        # No drops detected — fill with zeros / NaN
        agg["mean_energy"]          = 0.0
        agg["p25_amplitude"]        = 0.0
        agg["p50_amplitude"]        = 0.0
        agg["p75_amplitude"]        = 0.0
        agg["p95_amplitude"]        = 0.0
        agg["iat_mean"]             = np.nan
        agg["iat_std"]              = np.nan
        agg["mean_dominant_freq"]   = np.nan
        for b in range(10):
            agg[f"amplitude_histogram_bin_{b}"] = 0
        return agg

    amps   = drop_rows["peak_amplitude"].values
    energy = drop_rows["energy"].values
    times  = drop_rows["drop_abs_time"].values   # float seconds since epoch

    agg["mean_energy"]        = float(energy.mean())
    agg["p25_amplitude"]      = float(np.percentile(amps, 25))
    agg["p50_amplitude"]      = float(np.percentile(amps, 50))
    agg["p75_amplitude"]      = float(np.percentile(amps, 75))
    agg["p95_amplitude"]      = float(np.percentile(amps, 95))

    # Inter-arrival times
    if n > 1:
        iats = np.diff(np.sort(times))
        agg["iat_mean"] = float(iats.mean())
        agg["iat_std"]  = float(iats.std())
    else:
        agg["iat_mean"] = np.nan
        agg["iat_std"]  = np.nan

    agg["mean_dominant_freq"] = float(drop_rows["dominant_freq"].mean()) \
        if "dominant_freq" in drop_rows.columns else np.nan

    # Amplitude histogram (10 bins, 0 → global 99th percentile)
    amp_max = float(np.percentile(amps, 99)) if n > 1 else float(amps.max())
    amp_max = max(amp_max, 1e-6)
    hist, _ = np.histogram(amps, bins=10, range=(0.0, amp_max))
    for b in range(10):
        agg[f"amplitude_histogram_bin_{b}"] = int(hist[b])

    return agg


# ═══════════════════════════════════════════════════════════════════════════
#  SECTION 6 — Tipping bucket CSV loading
# ═══════════════════════════════════════════════════════════════════════════

_RAIN_UNIT_PATTERN = re.compile(
    r"^\s*([\d.]+)\s*(mm|µm|um|μm|micrometer|micrometre)?\s*$",
    re.IGNORECASE,
)

def parse_rainfall_value(val) -> float:
    """
    Convert tipping bucket strings like '200 µm', '1.20 mm', '0 mm' → float mm.
    """
    if pd.isna(val):
        return np.nan
    s = str(val).strip()
    m = _RAIN_UNIT_PATTERN.match(s)
    if not m:
        try:
            return float(s)
        except ValueError:
            return np.nan
    num = float(m.group(1))
    unit = (m.group(2) or "mm").lower()
    if "µm" in unit or "um" in unit or "μm" in unit or "micro" in unit:
        num /= 1000.0   # µm → mm
    return num


def load_mech_csv(path: str) -> pd.DataFrame | None:
    """Load tipping bucket CSV, auto-detect columns, return cleaned DataFrame."""
    if not path or not os.path.exists(path):
        log.warning(f"Tipping bucket CSV not found: {path}")
        return None

    df = pd.read_csv(path)
    log.info(f"  Tipping bucket columns: {list(df.columns)}")

    # Detect time column
    time_col = None
    for c in ["Time", "time", "checkpoint", "timestamp", "datetime", "Timestamp"]:
        if c in df.columns:
            time_col = c; break

    # Detect rainfall column
    rain_col = None
    for c in ["device_frmpayload_data_rainfall", "rainfall", "Rainfall",
              "rain", "rain_mm", "value", "target"]:
        if c in df.columns:
            rain_col = c; break

    if time_col is None or rain_col is None:
        log.error(f"Cannot detect time/rainfall columns. Found: {list(df.columns)}")
        return None

    df[time_col] = pd.to_datetime(df[time_col])
    df[rain_col] = df[rain_col].apply(parse_rainfall_value)
    df = df[[time_col, rain_col]].rename(columns={time_col: "time", rain_col: "rainfall_mm"})
    df = df.dropna(subset=["time"]).sort_values("time").reset_index(drop=True)

    # Derive mm/hr from mm/interval
    # First, figure out the measurement interval in minutes
    if len(df) > 1:
        diffs = df["time"].diff().dt.total_seconds().dropna()
        median_interval_sec = diffs.median()
    else:
        median_interval_sec = 180.0   # assume 3 min

    intervals_per_hour = 3600.0 / median_interval_sec
    df["reference_mm_hr"] = df["rainfall_mm"] * intervals_per_hour

    log.info(f"  Tipping bucket: {len(df)} rows, interval ~{median_interval_sec:.0f}s")
    return df


# ═══════════════════════════════════════════════════════════════════════════
#  SECTION 7 — Environmental CSV loading
# ═══════════════════════════════════════════════════════════════════════════

def load_env_csv(path: str | None) -> pd.DataFrame | None:
    """Load optional environmental CSV. Returns None if not provided."""
    if not path or not os.path.exists(path):
        return None
    df = pd.read_csv(path)
    # Detect timestamp column
    for c in ["timestamp", "time", "Time", "datetime"]:
        if c in df.columns:
            df = df.rename(columns={c: "env_time"})
            df["env_time"] = pd.to_datetime(df["env_time"])
            break
    env_cols = ["wind_speed", "wind_direction", "temperature", "humidity", "pressure"]
    present  = [c for c in env_cols if c in df.columns]
    for c in env_cols:
        if c not in df.columns:
            df[c] = np.nan
    return df[["env_time"] + env_cols].sort_values("env_time").reset_index(drop=True)


# ═══════════════════════════════════════════════════════════════════════════
#  SECTION 8a — Parallel worker functions (must be top-level for pickling)
# ═══════════════════════════════════════════════════════════════════════════

def _worker_init():
    """Suppress warnings inside worker processes."""
    import warnings
    warnings.filterwarnings("ignore")


def _process_clip(args: tuple) -> list[dict]:
    """
    Worker function: load one WAV clip, detect drops, extract features.
    Returns a list of row dicts (one per drop).
    """
    wav_path, clip_ts, sr_target, n_mfcc = args

    try:
        y, sr = load_wav(wav_path, sr_target)
    except Exception:
        return []

    drop_segs = detect_drops(y, sr)

    # If no drops but signal is present, treat whole clip as one event
    if len(drop_segs) == 0:
        rms = float(np.sqrt(np.mean(y ** 2)))
        if rms > 1e-5:
            drop_segs = [(0, len(y))]

    rows = []
    for seg_idx, (s, e) in enumerate(drop_segs):
        segment = y[s:e]
        if len(segment) < 4:
            continue
        feats = extract_drop_features(segment, sr, n_mfcc=n_mfcc)
        if not feats:
            continue

        offset_sec = s / sr
        drop_time  = clip_ts + pd.Timedelta(seconds=offset_sec)

        rows.append({
            "clip_file":      Path(wav_path).name,
            "clip_timestamp": clip_ts,
            "drop_index":     seg_idx,
            "drop_time":      drop_time,
            "drop_abs_time":  drop_time.timestamp(),
            **feats,
        })

    return rows


# ═══════════════════════════════════════════════════════════════════════════
#  SECTION 8b — Main extraction driver
# ═══════════════════════════════════════════════════════════════════════════

def run_extraction(wav_dir:    str,
                   mech_csv:   str | None = None,
                   output_dir: str = ".",
                   env_csv:    str | None = None,
                   sr_target:  int = SR_TARGET,
                   n_mfcc:     int = N_MFCC) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Main entry point.

    Parameters
    ----------
    wav_dir    : path to folder containing 10-second WAV files
    mech_csv   : path to tipping bucket CSV (optional)
    output_dir : where to write the output CSVs
    env_csv    : optional environmental CSV path
    sr_target  : target sample rate
    n_mfcc     : number of MFCC coefficients

    Returns
    -------
    df_drops   : per-drop feature DataFrame
    df_minutes : per-minute aggregated feature DataFrame
    """
    os.makedirs(output_dir, exist_ok=True)
    log.info("=" * 65)
    log.info("  ACOUSTIC RAIN GAUGE — FULL FEATURE EXTRACTION PIPELINE")
    log.info("=" * 65)

    # ── Step 1: Scan WAV files ────────────────────────────────────────────
    log.info(f"\n[1] Scanning WAV files in: {wav_dir}")
    wav_files = sorted(glob.glob(os.path.join(wav_dir, "**", "*.wav"), recursive=True))
    log.info(f"    Found {len(wav_files)} WAV files")
    if len(wav_files) == 0:
        raise FileNotFoundError(f"No WAV files found under: {wav_dir}")

    # Parse timestamps
    wav_ts = {}
    unparsed = 0
    for wf in wav_files:
        ts = parse_timestamp_from_filename(wf)
        if ts is not None:
            wav_ts[wf] = ts
        else:
            unparsed += 1
    log.info(f"    Parsed timestamps: {len(wav_ts)}, unrecognised: {unparsed}")
    if len(wav_ts) == 0:
        raise RuntimeError("Could not parse timestamps from any filename.")

    # ── Step 2: Load reference data ───────────────────────────────────────
    log.info("\n[2] Loading reference data...")
    mech_df = load_mech_csv(mech_csv)
    env_df  = load_env_csv(env_csv)

    # ── Step 3: Per-drop extraction (parallel) ───────────────────────────
    n_workers = min(N_WORKERS, len(wav_ts))
    log.info(f"\n[3] Extracting per-drop features from {len(wav_ts)} clips"
             f" using {n_workers} parallel workers...")

    sorted_wavs = sorted(wav_ts.items(), key=lambda x: x[1])
    job_args    = [(wp, ts, sr_target, n_mfcc) for wp, ts in sorted_wavs]

    all_drop_rows = []
    processed     = 0

    # Use a pool — each worker processes one WAV file fully
    with mp.Pool(processes=n_workers,
                 initializer=_worker_init) as pool:
        for rows in pool.imap_unordered(_process_clip, job_args,
                                         chunksize=4):
            all_drop_rows.extend(rows)
            processed += 1
            if processed % 100 == 0 or processed == len(sorted_wavs):
                log.info(f"    Processed {processed}/{len(wav_ts)} clips"
                         f" — {len(all_drop_rows)} drops so far")

    # Sort by absolute drop time so per-minute windows are chronological
    all_drop_rows.sort(key=lambda r: r["drop_abs_time"])
    log.info(f"    Total drops extracted: {len(all_drop_rows)}")

    if len(all_drop_rows) == 0:
        log.warning("  ⚠ No drops detected in any clip. Check threshold settings.")

    df_drops = pd.DataFrame(all_drop_rows)

    # ── Step 4: Per-minute aggregation ───────────────────────────────────
    log.info("\n[4] Aggregating per-minute window features...")

    # Build a set of 1-minute windows from the clip timestamps
    all_timestamps = [ts for _, ts in sorted_wavs]
    ts_min_global  = min(all_timestamps).floor("min")
    ts_max_global  = max(all_timestamps).ceil("min")

    minute_rows = []
    minute_index = pd.date_range(ts_min_global, ts_max_global, freq="min")

    for minute_ts in minute_index:
        window_end = minute_ts + pd.Timedelta(minutes=1)

        # Drops belonging to this minute window
        if len(df_drops) > 0:
            mask = (df_drops["drop_time"] >= minute_ts) & \
                   (df_drops["drop_time"] <  window_end)
            window_drops = df_drops[mask]
        else:
            window_drops = pd.DataFrame()

        agg = aggregate_minute_window(window_drops, minute_ts)
        minute_rows.append(agg)

    df_minutes = pd.DataFrame(minute_rows)

    # ── Step 5: Merge tipping bucket target ──────────────────────────────
    log.info("\n[5] Merging tipping bucket reference labels...")

    env_cols = ["wind_speed", "wind_direction", "temperature", "humidity", "pressure"]
    for col in env_cols:
        df_minutes[col] = np.nan

    df_minutes["reference_mm_hr"] = np.nan

    if mech_df is not None:
        tol = pd.Timedelta(seconds=MATCH_TOLERANCE_SEC)
        mech_times = mech_df["time"].values

        for idx, row in df_minutes.iterrows():
            mt = row["minute_ts"]
            diffs = np.abs(mech_times - np.datetime64(mt))
            nearest_idx = int(np.argmin(diffs))
            nearest_diff = pd.Timedelta(diffs[nearest_idx])
            if nearest_diff <= tol:
                df_minutes.at[idx, "reference_mm_hr"] = \
                    mech_df.iloc[nearest_idx]["reference_mm_hr"]

        matched = df_minutes["reference_mm_hr"].notna().sum()
        log.info(f"    Matched tipping bucket labels: {matched}/{len(df_minutes)} minutes")

    # ── Step 6: Merge environmental data ─────────────────────────────────
    if env_df is not None:
        log.info("\n[6] Merging environmental data...")
        env_times = env_df["env_time"].values
        for col in env_cols:
            df_minutes[col] = np.nan

        for idx, row in df_minutes.iterrows():
            mt = row["minute_ts"]
            diffs = np.abs(env_times - np.datetime64(mt))
            nearest_idx = int(np.argmin(diffs))
            nearest_diff = pd.Timedelta(diffs[nearest_idx])
            if nearest_diff <= pd.Timedelta(minutes=5):
                for col in env_cols:
                    df_minutes.at[idx, col] = env_df.iloc[nearest_idx].get(col, np.nan)
        log.info(f"    Environmental merge done.")

    # ── Step 7: Save outputs ──────────────────────────────────────────────
    log.info("\n[7] Saving output CSVs...")

    drop_path = os.path.join(output_dir, "features_per_drop.csv")
    min_path  = os.path.join(output_dir, "features_per_minute.csv")

    df_drops.to_csv(drop_path, index=False)
    df_minutes.to_csv(min_path, index=False)

    log.info(f"    features_per_drop.csv   → {drop_path}  ({len(df_drops)} rows, {len(df_drops.columns)} cols)")
    log.info(f"    features_per_minute.csv → {min_path}  ({len(df_minutes)} rows, {len(df_minutes.columns)} cols)")

    # ── Step 8: Summary ───────────────────────────────────────────────────
    log.info("\n" + "=" * 65)
    log.info("  EXTRACTION COMPLETE — SUMMARY")
    log.info("=" * 65)
    log.info(f"  WAV clips processed          : {processed}")
    log.info(f"  Rain drops detected          : {len(df_drops)}")
    log.info(f"  Minute windows               : {len(df_minutes)}")
    log.info(f"  Minutes with label (mm/hr)   : {df_minutes['reference_mm_hr'].notna().sum()}")
    log.info(f"  Per-drop feature columns     : {len(df_drops.columns)}")
    log.info(f"  Per-minute feature columns   : {len(df_minutes.columns)}")

    if len(df_minutes) > 0 and df_minutes["reference_mm_hr"].notna().any():
        rval = df_minutes["reference_mm_hr"].dropna()
        log.info(f"  Rainfall label stats (mm/hr) :")
        log.info(f"    min={rval.min():.3f}  max={rval.max():.3f}  mean={rval.mean():.3f}")
        log.info(f"    % zero = {(rval == 0).mean()*100:.1f}%")

    log.info(f"\n  Outputs saved to: {output_dir}")
    return df_drops, df_minutes


# ═══════════════════════════════════════════════════════════════════════════
#  SECTION 9 — Column catalogue (printed at end for documentation)
# ═══════════════════════════════════════════════════════════════════════════

def print_column_catalogue(df_drops: pd.DataFrame, df_minutes: pd.DataFrame):
    """Print a neat column catalogue to stdout."""
    print("\n" + "=" * 65)
    print("  COLUMN CATALOGUE")
    print("=" * 65)

    groups = {
        "Metadata (drop)":    [c for c in df_drops.columns if c in
                               ["clip_file","clip_timestamp","drop_index","drop_time","drop_abs_time"]],
        "Time-domain":        ["peak_amplitude","energy","rise_time","decay_time",
                               "impulse_width","zero_crossing_rate"],
        "Frequency-domain":   ["dominant_freq","spectral_centroid","spectral_spread",
                               "spectral_rolloff","octave_250","octave_500",
                               "octave_1k","octave_2k","octave_4k","octave_8k"],
        "MFCC (1-20)":        [f"mfcc_{i}" for i in range(1, 21)],
        "Delta-MFCC (1-20)":  [f"delta_mfcc_{i}" for i in range(1, 21)],
        "Delta2-MFCC (1-20)": [f"delta2_mfcc_{i}" for i in range(1, 21)],
    }

    print("\n  --- features_per_drop.csv ---")
    for grp, cols in groups.items():
        present = [c for c in cols if c in df_drops.columns]
        print(f"  [{grp}]  ({len(present)} cols)")
        for c in present:
            print(f"    {c}")

    print("\n  --- features_per_minute.csv ---")
    agg_groups = {
        "Window aggregates": ["minute_ts","drop_count","mean_energy",
                              "p25_amplitude","p50_amplitude","p75_amplitude","p95_amplitude",
                              "iat_mean","iat_std","mean_dominant_freq"]
                             + [f"amplitude_histogram_bin_{b}" for b in range(10)],
        "Environmental":      ["wind_speed","wind_direction","temperature","humidity","pressure"],
        "Target":             ["reference_mm_hr"],
    }
    for grp, cols in agg_groups.items():
        present = [c for c in cols if c in df_minutes.columns]
        print(f"  [{grp}]  ({len(present)} cols)")
        for c in present:
            print(f"    {c}")


# ═══════════════════════════════════════════════════════════════════════════
#  Entry point
# ═══════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    df_drops, df_minutes = run_extraction(
        wav_dir    = WAV_DIR,
        mech_csv   = MECH_CSV,
        output_dir = OUTPUT_DIR,
        env_csv    = ENV_CSV,
        sr_target  = SR_TARGET,
        n_mfcc     = N_MFCC,
    )
    print_column_catalogue(df_drops, df_minutes)
    print("\nDone.")
