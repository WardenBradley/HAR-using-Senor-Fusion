"""Test on new recordings, or train the final model. Run from the backend folder.

  python har_final.py test
  python har_final.py train
"""
import argparse, glob, os
import joblib
import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, classification_report, confusion_matrix
import har_pipeline as hp


def load(roots):
    segments = []
    for root in roots:
        for folder in sorted(glob.glob(os.path.join(root, "*"))):
            if os.path.isdir(folder):
                segments += hp.load_session(folder)
    if not segments:
        raise SystemExit("No usable sessions in {}".format(roots))
    return hp.build_dataset(segments)


def features(d, valid):
    return np.array([
        list(d["mic"][i]) + list(d["radar"][i])
        + hp.csi_features(d["csi_amp"][i], d["csi_rssi"][i], valid, d["csi_t"][i])
        for i in range(len(d["y"]))])


def fit(d):
    valid = np.vstack(d["csi_amp"]).mean(axis=0) > 0.5   # training data only
    clf = RandomForestClassifier(n_estimators=200, random_state=42)
    clf.fit(features(d, valid), d["y"])
    return clf, valid


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["test", "train"])
    ap.add_argument("--old", default="sessions_old")
    ap.add_argument("--new", default="sessions_new")
    args = ap.parse_args()

    if args.mode == "test":
        train, test = load([args.old]), load([args.new])
        clf, valid = fit(train)
        pred = clf.predict(features(test, valid))
        labels = sorted(set(train["y"]) | set(test["y"]))
        print("train windows:", len(train["y"]), "| test windows:", len(test["y"]))
        print("accuracy: {:.3f}".format(accuracy_score(test["y"], pred)))
        print(classification_report(test["y"], pred, labels=labels, zero_division=0))
        print("rows = true, columns = predicted:", [str(x) for x in labels])
        print(confusion_matrix(test["y"], pred, labels=labels))
    else:
        data = load([args.old, args.new])
        clf, valid = fit(data)
        joblib.dump({"model": clf, "valid": valid}, "har_model.joblib")
        print("saved har_model.joblib from", len(data["y"]), "windows")


if __name__ == "__main__":
    main()
