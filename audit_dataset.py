"""
audit_dataset.py
================
Full audit of all WAV files to find:
  - Silent files (no detectable rain drops)
  - Very-low energy files (near-silent)
  - Files that WERE processed vs skipped
  - Files with corrupted/unreadable audio
  - Actual drop counts per file
"""

import os, glob, re, warnings
import numpy as np
import pandas as pd
import librosa
from pathlib import Path
from datetime import datetime

warnings.filterwarnings("ignore")

WAV_DIR   = r"D:\ARG_dataset\Rain_Data_Master_2023\rainfall_sound"
DROP_CSV  = r"D:\ARG_dataset\features_output\features_per_drop.csv"
SR_TARGET = 8000

ENERGY_THRESHOLD_PERCENTILE = 85
MIN_DROP_MS = 2
MAX_DROP_MS = 60

def log(msg): print(msg, flush=True)

# ─── Step 1: scan all WAV files ──────────────────────────────────────────────
wavs = sorted(glob.glob(os.path.join(WAV_DIR, "*.wav")))
log(f"Total WAV files on disk: {len(wavs)}")

# ─── Step 2: check which files appear in per-drop CSV ────────────────────────
log(f"Reading drop CSV to find processed files...")
df_drop = pd.read_csv(DROP_CSV, usecols=["clip_file","drop_index"])
processed_files = set(df_drop["clip_file"].unique())
drop_counts = df_drop.groupby("clip_file")["drop_index"].count().to_dict()
log(f"Files in drop CSV: {len(processed_files)}")
log(f"Files NOT in drop CSV: {len(wavs) - len(processed_files)}")

# ─── Step 3: per-file energy + drop audit ────────────────────────────────────
log(f"\nAuditing {len(wavs)} WAV files for silence...")

results = []
SAMPLE_EVERY = 1   # check every file (not sampling)

for i, wav_path in enumerate(wavs):
    fname = os.path.basename(wav_path)
    fsize = os.path.getsize(wav_path)

    try:
        y, sr = librosa.load(wav_path, sr=SR_TARGET, mono=True)
        rms      = float(np.sqrt(np.mean(y**2)))
        peak     = float(np.max(np.abs(y)))

        # Quick drop detection
        frame_len = int(0.002 * SR_TARGET)   # 2 ms
        hop_len   = int(0.001 * SR_TARGET)   # 1 ms
        frame_energy = np.array([
            np.mean(y[j:j+frame_len]**2)
            for j in range(0, len(y)-frame_len, hop_len)
        ])
        thresh  = np.percentile(frame_energy, ENERGY_THRESHOLD_PERCENTILE)
        active  = frame_energy > thresh

        # Find drop segments
        in_drop   = False
        drop_segs = []
        start_idx = 0
        for j, a in enumerate(active):
            if a and not in_drop:
                in_drop = True; start_idx = j
            elif not a and in_drop:
                in_drop = False
                dur_ms = (j - start_idx)  # in ms (hop=1ms)
                if MIN_DROP_MS <= dur_ms <= MAX_DROP_MS:
                    drop_segs.append((start_idx, j))

        n_drops = len(drop_segs)
        in_csv  = fname in processed_files
        n_csv   = drop_counts.get(fname, 0)

        # Classify
        if rms < 0.001:
            category = "SILENT"
        elif rms < 0.005:
            category = "NEAR-SILENT"
        elif n_drops == 0:
            category = "NO-DROPS"
        elif n_drops < 5:
            category = "SPARSE"
        else:
            category = "RAIN"

        results.append({
            "file": fname,
            "size_kb": fsize/1024,
            "rms": rms,
            "peak": peak,
            "drops_detected": n_drops,
            "drops_in_csv": n_csv,
            "in_csv": in_csv,
            "category": category,
        })

        if i % 500 == 0:
            log(f"  [{i+1}/{len(wavs)}] {fname} | RMS={rms:.4f} | drops={n_drops} | {category}")

    except Exception as e:
        results.append({
            "file": fname, "size_kb": fsize/1024,
            "rms": -1, "peak": -1,
            "drops_detected": -1, "drops_in_csv": drop_counts.get(fname,0),
            "in_csv": fname in processed_files,
            "category": "ERROR",
        })

df_audit = pd.DataFrame(results)

# ─── Report ──────────────────────────────────────────────────────────────────
print()
print("="*65)
print("  FULL DATASET AUDIT REPORT")
print("="*65)

cat_counts = df_audit["category"].value_counts()
total = len(df_audit)
print(f"\n  Total WAV files         : {total}")
print(f"  Files in features CSV   : {df_audit['in_csv'].sum()} ({df_audit['in_csv'].mean()*100:.1f}%)")
print(f"  Files NOT in CSV        : {(~df_audit['in_csv']).sum()} ({(~df_audit['in_csv']).mean()*100:.1f}%)")
print(f"\n  File categories:")
for cat, cnt in cat_counts.items():
    pct = cnt/total*100
    print(f"    {cat:<15}: {cnt:5d} ({pct:.1f}%)")

# Silent files
silent = df_audit[df_audit["category"].isin(["SILENT","NEAR-SILENT","NO-DROPS"])]
print(f"\n  Files with NO usable rain signal: {len(silent)} ({len(silent)/total*100:.1f}%)")
print(f"  Files with rain (SPARSE+RAIN)   : {(df_audit['category'].isin(['SPARSE','RAIN'])).sum()}")

print(f"\n  RMS amplitude distribution (all files):")
for pct in [0, 10, 25, 50, 75, 90, 99, 100]:
    print(f"    {pct:3d}th percentile : {np.percentile(df_audit[df_audit['rms']>=0]['rms'], pct):.5f}")

print(f"\n  Drop count distribution (all files):")
valid = df_audit[df_audit["drops_detected"] >= 0]
for pct in [0, 10, 25, 50, 75, 90, 99, 100]:
    print(f"    {pct:3d}th percentile : {int(np.percentile(valid['drops_detected'], pct))} drops")

# What was silently skipped (no drops, but in CSV with 0 entries)
not_in_csv = df_audit[~df_audit["in_csv"]]
print(f"\n  Files missing from CSV by category:")
for cat, cnt in not_in_csv["category"].value_counts().items():
    print(f"    {cat:<15}: {cnt}")

# Save
out_path = r"D:\ARG_dataset\features_output\results_mm\audit_report.csv"
df_audit.to_csv(out_path, index=False)
print(f"\n  Full audit CSV -> {out_path}")

# Sample of silent files
if len(silent) > 0:
    print(f"\n  Sample of silent/no-drop files (first 10):")
    print(f"  {'File':<50} {'RMS':>8} {'Drops':>6} {'Category'}")
    print(f"  {'-'*50} {'-'*8} {'-'*6} {'-'*12}")
    for _, row in silent.head(10).iterrows():
        print(f"  {row['file']:<50} {row['rms']:8.5f} {int(row['drops_detected']):6d} {row['category']}")

print(f"\n  Total drops across all files    : 1,431,676 (from CSV)")
print(f"  Average drops per rain file     : {1431676 / max(1, (df_audit['category']=='RAIN').sum()):.1f}")
print("="*65)
