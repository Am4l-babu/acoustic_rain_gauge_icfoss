"""Quick smoke-test for extract_features.py"""
import sys, os, glob
sys.path.insert(0, r'd:\Acoustic_raingauge_pendrive')

from extract_features import (
    load_wav, detect_drops, extract_drop_features,
    parse_timestamp_from_filename, load_mech_csv
)

# --- timestamp parsing
fname = '2023_11_22_18_22_35_519353.wav'
ts = parse_timestamp_from_filename(fname)
print(f'Timestamp parsed: {ts}')
assert ts is not None, "Timestamp parse failed"

# --- audio loading + drop detection on first 5 files
wav_files = sorted(glob.glob(r'D:\ARG_dataset\Rain_Data_Master_2023\rainfall_sound\*.wav'))
print(f'\nTotal WAV files: {len(wav_files)}  – testing first 5')

for wf in wav_files[:5]:
    y, sr = load_wav(wf, 8000)
    drops = detect_drops(y, sr)
    n_feats = 0
    if drops:
        feats = extract_drop_features(y[drops[0][0]:drops[0][1]], sr)
        n_feats = len(feats)
        pa = feats['peak_amplitude']
        en = feats['energy']
        df = feats['dominant_freq']
        m1 = feats['mfcc_1']
        m20 = feats['mfcc_20']
        dm1 = feats['delta_mfcc_1']
        d2m1 = feats['delta2_mfcc_1']
        print(f'  {os.path.basename(wf)}: sr={sr}, samples={len(y)}, drops={len(drops)}, feats={n_feats}')
        print(f'    peak_amp={pa:.5f} energy={en:.7f} dom_freq={df:.1f}Hz mfcc_1={m1:.3f} mfcc_20={m20:.3f}')
        print(f'    delta_mfcc_1={dm1:.4f} delta2_mfcc_1={d2m1:.4f}')

# --- tipping bucket CSV
mech = load_mech_csv(r'D:\ARG_dataset\Rain_Data_Master_2023\rain_data_mechanical_master.csv')
if mech is not None:
    print(f'\nTipping bucket: {len(mech)} rows')
    print(f'  Columns: {list(mech.columns)}')
    print(f'  reference_mm_hr range: {mech.reference_mm_hr.min():.3f} – {mech.reference_mm_hr.max():.3f}')
    print(f'  First 3 rows:')
    print(mech.head(3).to_string())

print('\n[SMOKE TEST PASSED]')
