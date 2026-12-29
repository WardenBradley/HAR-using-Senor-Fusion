"""
har_pipeline.py - windowing, feature extraction and modality ablation.

Reads the folders written by the recorder (sessions/<...>/sens.jsonl, csi.jsonl,
meta.json), cuts them into windows, builds one feature vector per window for each
modality (mic, radar, csi), and evaluates every combination with a Random Forest,
holding out one whole SESSION at a time (so overlapping windows never leak
between train and test).

Usage:
    python har_pipeline.py                       # evaluate all sessions
    python har_pipeline.py --group-by subject    # hold out one person at a time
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
LLTF_VALUES = 128  # first 128 values = 64 subcarriers (I,Q pairs) of the L-LTF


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


def load_session(folder):
    with open(os.path.join(folder, "meta.json")) as f:
        meta = json.load(f)

    sens = read_jsonl(os.path.join(folder, "sens.jsonl"))
    csi = read_jsonl(os.path.join(folder, "csi.jsonl"))
    if not sens or not csi:
        return None

    # both streams use the same ESP32 microsecond clock
    t_sens = np.array([r["timestamp"] for r in sens], dtype=np.float64) / 1e6
    t_csi = np.array([r["timestamp"] for r in csi], dtype=np.float64) / 1e6
    t0 = min(t_sens[0], t_csi[0])

    s = {
        "t": t_sens - t0,
        "mic": np.array([r["mic_rms"] for r in sens], dtype=np.float64),
        "present": np.array([r["presence"] for r in sens], dtype=np.float64),
        "dist": np.array([r["distance"] for r in sens], dtype=np.float64),
        "speed": np.array([r["speed"] for r in sens], dtype=np.float64),
        # temp / humidity are deliberately ignored: they drift slowly, so they
        # would identify the recording session instead of the activity.
    }

    # CSI: keep packets with at least the L-LTF part, convert I/Q -> amplitude
    keep = [i for i, r in enumerate(csi) if len(r["csi"]) >= LLTF_VALUES]
    if not keep:
        return None
    iq = np.array([csi[i]["csi"][:LLTF_VALUES] for i in keep], dtype=np.float64)
    amp = np.hypot(iq[:, 0::2], iq[:, 1::2])        # ESP32 order is [imag, real]
    c = {
        "t": t_csi[keep] - t0,
        "amp": amp,
        "rssi": np.array([csi[i]["rssi"] for i in keep], dtype=np.float64),
    }

    return {
        "name": os.path.basename(folder.rstrip("/\\")),
        "label": meta["label"],
        "subject": meta.get("subject", "s0"),
        "sens": s,
        "csi": c,
    }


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
    return [
        pres.mean(),
        d.mean() if len(d) else 0.0,
        d.std() if len(d) else 0.0,
        sp.mean(),
        sp.std(),
        sp.max(),
        (sp > 0.05).mean(),
    ]


def csi_features(a, rssi, valid):
    """a: (packets, 64) amplitude; valid: boolean mask of usable subcarriers."""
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
    return feats


def build_dataset(sessions):
    # No subcarrier selection here: that is done per training fold in evaluate(),
    # so nothing about the held-out sessions influences the features.
    X_mic, X_radar, y, sess, subj = [], [], [], [], []
    csi_amp, csi_rssi = [], []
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
            y.append(s["label"])
            sess.append(s["name"])
            subj.append(s["subject"])

    return {
        "mic": np.array(X_mic), "radar": np.array(X_radar),
        "csi_amp": csi_amp, "csi_rssi": csi_rssi,
        "y": np.array(y), "session": np.array(sess), "subject": np.array(subj),
    }


# ----------------------------------------------------------------------------
# Evaluation
# ----------------------------------------------------------------------------
def evaluate(data, group_key, show_cm_for):
    y, groups = data["y"], data[group_key]
    labels = sorted(set(y))

    per_label = {str(l): len(set(groups[y == l])) for l in labels}
    print("held-out unit: {} | units per activity: {}".format(group_key, per_label))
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
            return np.array([csi_features(data["csi_amp"][i], data["csi_rssi"][i], valid)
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="sessions")
    ap.add_argument("--group-by", choices=["session", "subject"], default="session")
    ap.add_argument("--save", default=None, help="write features to this .npz")
    args = ap.parse_args()

    sessions = []
    for folder in sorted(glob.glob(os.path.join(args.root, "*"))):
        if os.path.isdir(folder):
            s = load_session(folder)
            if s:
                sessions.append(s)
    if not sessions:
        raise SystemExit("No usable sessions found in '{}'".format(args.root))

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
            y=data["y"], session=data["session"], subject=data["subject"])
        print("saved", args.save)

    evaluate(data, args.group_by, show_cm_for="mic+radar+csi")


if __name__ == "__main__":
    main()