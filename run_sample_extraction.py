"""
Run full feature extraction on a SAMPLE of 100 WAV files to verify
the end-to-end pipeline before running on all 7000+ files.
"""
import sys
sys.path.insert(0, r'd:\Acoustic_raingauge_pendrive')

import glob, os, shutil
import pandas as pd

# Copy first 100 WAV files to a temp location
SRC_WAV = r'D:\ARG_dataset\Rain_Data_Master_2023\rainfall_sound'
SAMPLE_WAV = r'D:\ARG_dataset\features_output\sample_wavs'
SAMPLE_OUT = r'D:\ARG_dataset\features_output\sample_run'

os.makedirs(SAMPLE_WAV, exist_ok=True)
os.makedirs(SAMPLE_OUT, exist_ok=True)

all_wavs = sorted(glob.glob(os.path.join(SRC_WAV, '*.wav')))
print(f'Total WAV files: {len(all_wavs)}')
print(f'Copying first 100 to {SAMPLE_WAV}...')
for wf in all_wavs[:100]:
    dst = os.path.join(SAMPLE_WAV, os.path.basename(wf))
    if not os.path.exists(dst):
        shutil.copy2(wf, dst)

from extract_features import run_extraction, print_column_catalogue

df_drops, df_minutes = run_extraction(
    wav_dir    = SAMPLE_WAV,
    mech_csv   = r'D:\ARG_dataset\Rain_Data_Master_2023\rain_data_mechanical_master.csv',
    output_dir = SAMPLE_OUT,
    env_csv    = None,
    sr_target  = 8000,
    n_mfcc     = 20,
)

print_column_catalogue(df_drops, df_minutes)

print(f'\n[PER-DROP HEAD]')
print(df_drops.head(3).to_string())

print(f'\n[PER-MINUTE HEAD]')
print(df_minutes[['minute_ts','drop_count','mean_energy','p50_amplitude',
                   'iat_mean','mean_dominant_freq','reference_mm_hr']].head(10).to_string())

print('\n[SAMPLE RUN COMPLETE]')
