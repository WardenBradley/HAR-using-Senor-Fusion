"""
har_pipeline.py - windowing, feature extraction and modality ablation.

Reads the folders written by the recorder (sessions/<...>/sens.jsonl, csi.jsonl,
meta.json), cuts them into windows, builds one feature vector per window for each
modality (mic, radar, csi), and evaluates every combination with a Random Forest,
holding out one whole SESSION at a time (so overlapping windows never leak
between train and test).

Usage:
    python har_pipeline.py                       # evaluate all sessions
    python har_pipeline.py --group-by day        # hold out one whole recording DAY at a time
    python har_pipeline.py --group-by subject    # hold out one person at a time
    python har_pipeline.py --no-gait             # same run without the gait features (to compare)
    python har_pipeline.py --summary             # one row of raw statistics per recording
    python har_pipeline.py --save features.npz   # also dump features for a DNN

CSI features are computed INSIDE each cross-validation fold: the usable-subcarrier
mask is learned from the training sessions only, then applied to the held-out one.
The saved .npz therefore holds raw CSI windows (object arrays) instead of finished
CSI features: load with np.load(path, allow_pickle=True), and use csi_features()
with a mask learned from your training split.
"""

import argparse
import glob
import itertools
import json
import os

import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, confusion_matrix, f1_score
from sklearn.model_selection import LeaveOneGroupOut, cross_val_predict

WIN_S = 2.0       # window length, seconds
HOP_S = 1.0       # hop (50 % overlap)
TRIM_S = 3.0      # drop first/last seconds of each recording (getting in position)
MIN_SENS = 12     # minimum #SENS records per window (nominal 20 at 10 Hz)
MIN_CSI = 20      # minimum #CSI packets per window
N_GROUPS = 6      # subcarrier groups for CSI features
# CSI layout of your ESP32-S3 stream (HT20, csi_len = 256): 128 values (64 subcarriers,
# I/Q pairs) of the L-LTF, then 128 values of the HT-LTF. In your recordings the HT-LTF
# amplitudes are ~44 vs ~13 for the L-LTF, so the integer values are ~3x finer.
GAIT = True           # add step-rhythm features (turn off with --no-gait)
GAIT_FS = 30.0        # CSI is resampled to this rate before the FFT
GAIT_BANDS = [(0.7, 1.5), (1.5, 2.5), (2.5, 4.0), (4.0, 8.0)]   # Hz
CSI_BLOCK = "htltf"   # "htltf" or "lltf"; change with --csi-block
BLOCKS = {"lltf": (0, 128), "htltf": (128, 256)}


# ----------------------------------------------------------------------------
# Loading
# ----------------------------------------------------------------------------
def read_jsonl(path):
    rows = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    pass          # a half-written last line is fine to skip
    return rows


def segment_ids(t):
    """A reboot makes the ESP32 clock jump backwards; each reboot starts a new segment."""
    return np.concatenate([[0], np.cumsum(np.diff(t) < 0)])


def load_session(folder):
    """Returns a list of segments (one per uninterrupted run of the ESP32).
    All segments of one recording share the same session name, so they are
    always held out together."""
    with open(os.path.join(folder, "meta.json")) as f:
        meta = json.load(f)

    sens = read_jsonl(os.path.join(folder, "sens.jsonl"))
    csi = read_jsonl(os.path.join(folder, "csi.jsonl"))
    if not sens or not csi:
        return []

    # both streams use the same ESP32 microsecond clock
    t_sens = np.array([r["timestamp"] for r in sens], dtype=np.float64) / 1e6
    t_csi = np.array([r["timestamp"] for r in csi], dtype=np.float64) / 1e6
    sid_s = segment_ids(t_sens)
    sid_c_all = segment_ids(t_csi)

    # CSI: keep packets that contain the chosen block, convert I/Q -> amplitude
    lo, hi = BLOCKS[CSI_BLOCK]
    keep = np.array([i for i, r in enumerate(csi) if len(r["csi"]) >= hi])
    if len(keep) == 0:
        return []
    iq = np.array([csi[i]["csi"][lo:hi] for i in keep], dtype=np.float64)
    amp_all = np.hypot(iq[:, 0::2], iq[:, 1::2])        # ESP32 order is [imag, real]
    rssi_all = np.array([csi[i]["rssi"] for i in keep], dtype=np.float64)
    t_csi_k, sid_c = t_csi[keep], sid_c_all[keep]

    n_s, n_c = sid_s.max() + 1, sid_c_all.max() + 1
    folder_name = os.path.basename(folder.rstrip("/\\"))
    if n_s != n_c:
        print("WARNING {}: {} sensor segments vs {} CSI segments".format(
            folder_name, n_s, n_c))
    if min(n_s, n_c) > 1:
        print("note {}: {} reboot(s) inside this recording, split into segments"
              .format(folder_name, min(n_s, n_c) - 1))

    mic = np.array([r["mic_rms"] for r in sens], dtype=np.float64)
    present = np.array([r["presence"] for r in sens], dtype=np.float64)
    dist = np.array([r["distance"] for r in sens], dtype=np.float64)
    speed = np.array([r["speed"] for r in sens], dtype=np.float64)
    # temp / humidity are deliberately ignored: they drift slowly, so they
    # would identify the recording session instead of the activity.

    out = []
    for k in range(min(n_s, n_c)):
        ms, mc = sid_s == k, sid_c == k
        if ms.sum() < 2 or mc.sum() < 2:
            continue
        t0 = min(t_sens[ms][0], t_csi_k[mc][0])
        out.append({
            "name": folder_name,
            "label": meta["label"],
            "subject": meta.get("subject", "s0"),
            "sens": {"t": t_sens[ms] - t0, "mic": mic[ms], "present": present[ms],
                     "dist": dist[ms], "speed": speed[ms]},
            "csi": {"t": t_csi_k[mc] - t0, "amp": amp_all[mc], "rssi": rssi_all[mc]},
        })
    return out


# ----------------------------------------------------------------------------
# Features
# ----------------------------------------------------------------------------
def mic_features(w):
    m = w["mic"]
    return [m.mean(), m.std(), m.max(), np.abs(np.diff(m)).mean()]


def radar_features(w):
    pres = w["present"]
    d = w["dist"][pres > 0]
    sp = np.abs(w["speed"])
    feats = [
        pres.mean(),
        d.mean() if len(d) else 0.0,
        d.std() if len(d) else 0.0,
        sp.mean(),
        sp.std(),
        sp.max(),
        (sp > 0.05).mean(),
    ]
    if GAIT:
        # speed only while a target is tracked: the plain mean is diluted by
        # the moments when the radar loses the person
        st = sp[pres > 0]
        feats += [st.mean() if len(st) else 0.0,
                  np.percentile(st, 90) if len(st) else 0.0,
                  st.std() if len(st) else 0.0]
    return feats


def gait_csi(a, t):
    """Rhythm of the CSI fluctuation. a: (packets, usable subcarriers), t: packet times (s).
    Returns [dominant frequency, spectral centroid, power fraction in each GAIT_BAND]."""
    n = int((t[-1] - t[0]) * GAIT_FS)
    if len(t) < 8 or n < 16:
        return [0.0] * (2 + len(GAIT_BANDS))
    x = a / (a.mean(axis=0) + 1e-6)          # remove each subcarrier's own level
    x = x - x.mean(axis=0)
    u, sv, _ = np.linalg.svd(x, full_matrices=False)
    comp = u[:, 0] * sv[0]                   # strongest fluctuation shared by the subcarriers
    grid = t[0] + np.arange(n) / GAIT_FS     # packets arrive unevenly -> uniform grid
    sig = np.interp(grid, t, comp)
    sig = (sig - sig.mean()) * np.hanning(n)
    spec = np.abs(np.fft.rfft(sig, 256)) ** 2
    f = np.fft.rfftfreq(256, 1.0 / GAIT_FS)
    band = (f >= GAIT_BANDS[0][0]) & (f < GAIT_BANDS[-1][1])
    p, fb = spec[band], f[band]
    tot = p.sum() + 1e-12
    fr = [spec[(f >= lo) & (f < hi)].sum() / tot for lo, hi in GAIT_BANDS]
    return [fb[p.argmax()], (fb * p).sum() / tot] + fr


def csi_features(a, rssi, valid, t=None):
    """a: (packets, 64) amplitude; valid: boolean mask of usable subcarriers;
    t: packet times in seconds (needed for the gait features)."""
    a = a[:, valid]
    groups = np.array_split(np.arange(a.shape[1]), N_GROUPS)
    mean_t = a.mean(axis=0) + 1e-6
    feats = []
    for g in groups:
        sub = a[:, g]
        feats.append(sub.mean())                          # level
        feats.append((sub.std(axis=0) / mean_t[g]).mean())  # relative variation
    feats.append(np.abs(np.diff(a, axis=0)).mean())       # packet-to-packet change
    feats.append((a.std(axis=0) / mean_t).mean())         # overall relative variation
    feats.append(rssi.mean())
    feats.append(rssi.std())
    if GAIT and t is not None:
        feats += gait_csi(a, t)
    return feats


def build_dataset(sessions):
    # No subcarrier selection here: that is done per training fold in evaluate(),
    # so nothing about the held-out sessions influences the features.
    X_mic, X_radar, y, sess, subj, day = [], [], [], [], [], []
    csi_amp, csi_rssi, csi_t = [], [], []
    for s in sessions:
        sn, cs = s["sens"], s["csi"]
        t_end = min(sn["t"][-1], cs["t"][-1]) - TRIM_S
        t = TRIM_S
        while t + WIN_S <= t_end:
            ms = (sn["t"] >= t) & (sn["t"] < t + WIN_S)
            mc = (cs["t"] >= t) & (cs["t"] < t + WIN_S)
            t += HOP_S
            if ms.sum() < MIN_SENS or mc.sum() < MIN_CSI:
                continue
            w = {k: v[ms] for k, v in sn.items()}
            X_mic.append(mic_features(w))
            X_radar.append(radar_features(w))
            csi_amp.append(cs["amp"][mc])        # raw window, features come later
            csi_rssi.append(cs["rssi"][mc])
            csi_t.append(cs["t"][mc])
            y.append(s["label"])
            sess.append(s["name"])
            subj.append(s["subject"])
            day.append(s["name"][:8])        # folder names start with YYYYMMDD

    return {
        "mic": np.array(X_mic), "radar": np.array(X_radar),
        "csi_amp": csi_amp, "csi_rssi": csi_rssi, "csi_t": csi_t,
        "y": np.array(y), "session": np.array(sess), "subject": np.array(subj),
        "day": np.array(day),
    }


def summarize(sessions):
    """One row per recording: lets you spot sessions that differ from the rest."""
    by = {}
    for sg in sessions:
        by.setdefault(sg["name"], []).append(sg)
    print("{:<32}{:>9}{:>6}{:>8}{:>8}{:>6}{:>7}{:>7}{:>7}{:>6}".format(
        "session", "label", "sec", "micMed", "micP95", "pres", "|spd|", "dist", "csi/s", "rssi"))
    for name, segs in by.items():
        sec = sum(g["sens"]["t"][-1] - g["sens"]["t"][0] for g in segs)
        mic = np.concatenate([g["sens"]["mic"] for g in segs])
        pres = np.concatenate([g["sens"]["present"] for g in segs])
        spd = np.abs(np.concatenate([g["sens"]["speed"] for g in segs]))
        dist = np.concatenate([g["sens"]["dist"] for g in segs])
        n_csi = sum(len(g["csi"]["t"]) for g in segs)
        rssi = np.concatenate([g["csi"]["rssi"] for g in segs])
        d_present = dist[pres > 0]
        print("{:<32}{:>9}{:>6.0f}{:>8.0f}{:>8.0f}{:>6.2f}{:>7.2f}{:>7.2f}{:>7.1f}{:>6.1f}".format(
            name[:31], segs[0]["label"][:8], sec, np.median(mic), np.percentile(mic, 95),
            pres.mean(), spd.mean(), d_present.mean() if len(d_present) else 0.0,
            n_csi / max(sec, 1e-9), rssi.mean()))


# ----------------------------------------------------------------------------
# Evaluation
# ----------------------------------------------------------------------------
def evaluate(data, group_key, show_cm_for):
    y, groups = data["y"], data[group_key]
    labels = sorted(set(y))

    per_label = {str(l): len(set(groups[y == l])) for l in labels}
    print("held-out unit: {} | units per activity: {}".format(group_key, per_label))
    if len(set(groups)) < 2:
        print("Only one {} so far: windows and features were built fine, but "
              "there is nothing to hold out yet. Record more sessions.".format(group_key))
        return
    if min(per_label.values()) < 2:
        print("WARNING: an activity has only one {}. Hold-out results are not "
              "meaningful until every activity has 2+ (ideally 3+).".format(group_key))

    names = ["mic", "radar", "csi"]
    combos = [c for r in range(1, 4) for c in itertools.combinations(names, r)]
    preds = {"+".join(c): np.empty(len(y), dtype=y.dtype) for c in combos}
    n_valid = []

    for train_idx, test_idx in LeaveOneGroupOut().split(y, y, groups):
        # 1. usable subcarriers from TRAINING windows only
        train_amp = np.vstack([data["csi_amp"][i] for i in train_idx])
        valid = train_amp.mean(axis=0) > 0.5
        n_valid.append(int(valid.sum()))

        # 2. CSI features for train and test, using that same mask
        def csi_block(idx):
            return np.array([csi_features(data["csi_amp"][i], data["csi_rssi"][i], valid,
                                     data["csi_t"][i])
                             for i in idx])

        train_blocks = {"mic": data["mic"][train_idx], "radar": data["radar"][train_idx],
                        "csi": csi_block(train_idx)}
        test_blocks = {"mic": data["mic"][test_idx], "radar": data["radar"][test_idx],
                       "csi": csi_block(test_idx)}

        # 3. train on training sessions, predict the untouched held-out one
        for combo in combos:
            X_tr = np.hstack([train_blocks[n] for n in combo])
            X_te = np.hstack([test_blocks[n] for n in combo])
            clf = RandomForestClassifier(n_estimators=200, random_state=42, n_jobs=-1)
            clf.fit(X_tr, y[train_idx])
            preds["+".join(combo)][test_idx] = clf.predict(X_te)

    print("usable CSI subcarriers per fold: {}-{} of {}".format(
        min(n_valid), max(n_valid), data["csi_amp"][0].shape[1]))

    print("\n{:<18}{:>10}{:>12}".format("modalities", "accuracy", "macro F1"))
    for name, p in preds.items():
        print("{:<18}{:>10.3f}{:>12.3f}".format(
            name, accuracy_score(y, p), f1_score(y, p, average="macro")))

    cm = confusion_matrix(y, preds[show_cm_for], labels=labels)
    print("\nconfusion matrix for {} (rows = true, cols = predicted)".format(show_cm_for))
    print("{:<10}".format("") + "".join("{:>9}".format(l[:8]) for l in labels))
    for l, row in zip(labels, cm):
        print("{:<10}".format(l[:9]) + "".join("{:>9d}".format(v) for v in row))

    # which held-out units are responsible for the errors?
    p = preds[show_cm_for]
    print("\nper held-out {} for {} (a bad one shows up here)".format(group_key, show_cm_for))
    if group_key == "session":
        print("{:<32}{:>9}{:>9}{:>8}  {}".format(group_key, "label", "windows", "acc",
                                                  "most common prediction"))
        for g in sorted(set(groups)):
            m = groups == g
            vals, cnt = np.unique(p[m], return_counts=True)
            print("{:<32}{:>9}{:>9d}{:>8.2f}  {}".format(
                str(g)[:31], str(y[m][0])[:8], int(m.sum()), float((p[m] == y[m]).mean()),
                str(vals[cnt.argmax()])))
    else:
        # a day / person holds several activities, so show accuracy per activity inside it
        print("{:<14}{:>9}{:>9}   {}".format(group_key, "windows", "acc",
                                             "accuracy per activity"))
        for g in sorted(set(groups)):
            m = groups == g
            per = ", ".join("{} {:.2f}".format(str(l)[:7], float((p[m & (y == l)] == l).mean()))
                            for l in labels if (m & (y == l)).any())
            print("{:<14}{:>9d}{:>9.2f}   {}".format(
                str(g)[:13], int(m.sum()), float((p[m] == y[m]).mean()), per))


def main():
    global CSI_BLOCK, GAIT
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="sessions")
    ap.add_argument("--group-by", choices=["session", "subject", "day"], default="session")
    ap.add_argument("--save", default=None, help="write features to this .npz")
    ap.add_argument("--no-gait", action="store_true",
                    help="leave out the step-rhythm features (for comparison)")
    ap.add_argument("--summary", action="store_true",
                    help="print one row of raw statistics per recording and exit")
    ap.add_argument("--show-cm", default="mic+radar+csi",
                    help="modality combination for the confusion matrix, e.g. radar+csi")
    ap.add_argument("--csi-block", choices=list(BLOCKS), default=CSI_BLOCK,
                    help="which part of each CSI packet to use")
    args = ap.parse_args()
    CSI_BLOCK = args.csi_block
    GAIT = not args.no_gait
    print("CSI block: {} | gait features: {}".format(CSI_BLOCK, "on" if GAIT else "off"))

    sessions = []
    for folder in sorted(glob.glob(os.path.join(args.root, "*"))):
        if os.path.isdir(folder):
            sessions.extend(load_session(folder))
    if not sessions:
        raise SystemExit("No usable sessions found in '{}'".format(args.root))

    if args.summary:
        summarize(sessions)
        return

    data = build_dataset(sessions)
    classes, counts = np.unique(data["y"], return_counts=True)
    print("{} sessions -> {} windows, classes: {}".format(
        len(sessions), len(data["y"]),
        {str(c): int(n) for c, n in zip(classes, counts)}))

    if args.save:
        np.savez_compressed(
            args.save, X_mic=data["mic"], X_radar=data["radar"],
            csi_amp_windows=np.array(data["csi_amp"], dtype=object),
            csi_rssi_windows=np.array(data["csi_rssi"], dtype=object),
            csi_t_windows=np.array(data["csi_t"], dtype=object),
            y=data["y"], session=data["session"], subject=data["subject"],
            day=data["day"])
        print("saved", args.save)

    evaluate(data, args.group_by, show_cm_for=args.show_cm)


if __name__ == "__main__":
    main()