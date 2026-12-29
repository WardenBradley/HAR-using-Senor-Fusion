"""Your dashboard backend plus live prediction. Run INSTEAD of main.py:  python live.py
Then open http://127.0.0.1:8000/api/activity
"""
import time
from collections import deque
import joblib
import numpy as np
import uvicorn
import har_pipeline as hp
import main

saved = joblib.load("har_model.joblib")
buf = {"sens": deque(maxlen=100), "csi": deque(maxlen=1000)}
last_seen = {"sens": 0.0, "csi": 0.0}
reader = main.serial_reader
original_record = reader._record


def record_and_buffer(kind, data):        # the reader already holds its lock here
    original_record(kind, data)
    if kind == "csi" and len(data.get("csi", [])) < 256:
        return
    q = buf[kind]
    if q and data["timestamp"] < q[-1]["timestamp"]:     # ESP32 rebooted
        buf["sens"].clear()
        buf["csi"].clear()
    q.append(data)
    last_seen[kind] = time.time()


reader._record = record_and_buffer


def predict():
    with reader.lock:
        sens, csi = list(buf["sens"]), list(buf["csi"])
    if not sens or not csi or time.time() - min(last_seen.values()) > 2:
        return {"available": False, "reason": "no fresh data"}
    end = min(sens[-1]["timestamp"], csi[-1]["timestamp"])
    start = end - hp.WIN_S * 1e6
    sens = [r for r in sens if start < r["timestamp"] <= end]
    csi = [r for r in csi if start < r["timestamp"] <= end]
    if len(sens) < hp.MIN_SENS or len(csi) < hp.MIN_CSI:
        return {"available": False, "reason": "not enough data yet"}
    col = lambda key: np.array([r[key] for r in sens], dtype=float)
    w = {"mic": col("mic_rms"), "present": col("presence"),
         "dist": col("distance"), "speed": col("speed")}
    lo, hi = hp.BLOCKS[hp.CSI_BLOCK]
    iq = np.array([r["csi"][lo:hi] for r in csi], dtype=float)
    amp = np.hypot(iq[:, 0::2], iq[:, 1::2])
    rssi = np.array([r["rssi"] for r in csi], dtype=float)
    t = np.array([r["timestamp"] for r in csi], dtype=float) / 1e6
    x = (hp.mic_features(w) + hp.radar_features(w)
         + hp.csi_features(amp, rssi, saved["valid"], t))
    proba = saved["model"].predict_proba([x])[0]
    best = int(proba.argmax())
    return {"available": True, "activity": str(saved["model"].classes_[best]),
            "vote_share": round(float(proba[best]), 2)}


main.app.get("/api/activity")(predict)

if __name__ == "__main__":
    uvicorn.run(main.app, host="127.0.0.1", port=8000)
