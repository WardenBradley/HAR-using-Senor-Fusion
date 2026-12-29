from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware

from serial_reader import SerialReader

import asyncio


# ==================================================
# FASTAPI APPLICATION
# ==================================================

app = FastAPI(
    title="Camera-Free Human Detection API",
    version="1.0.0"
)


# ==================================================
# CORS
# ==================================================

app.add_middleware(
    CORSMiddleware,

    allow_origins=["*"],

    allow_credentials=True,

    allow_methods=["*"],

    allow_headers=["*"],
)


# ==================================================
# SERIAL READER
# ==================================================

# CHANGE COM PORT IF NECESSARY

serial_reader = SerialReader(
    port="COM9",
    baudrate=921600
)


# ==================================================
# STARTUP
# ==================================================

@app.on_event("startup")
def startup_event():

    print(
        "Starting ESP32 serial reader..."
    )

    serial_reader.start()


# ==================================================
# SHUTDOWN
# ==================================================

@app.on_event("shutdown")
def shutdown_event():

    print(
        "Stopping ESP32 serial reader..."
    )

    serial_reader.stop()


# ==================================================
# ROOT
# ==================================================

@app.get("/")
def root():

    return {

        "system":
            "Camera-Free Human Detection",

        "backend":
            "FastAPI",

        "status":
            "running"

    }


# ==================================================
# HEALTH CHECK
# ==================================================

@app.get("/api/health")
def health():

    return {

        "backend":
            "online",

        "esp32_serial":
            serial_reader.connected,

        "port":
            serial_reader.port

    }


# ==================================================
# LATEST SENSOR DATA
# ==================================================

@app.get("/api/sensors/latest")
def latest_sensor_data():

    data = serial_reader.get_sensor_data()


    if data is None:

        return {

            "available":
                False,

            "message":
                "No sensor data received yet."

        }


    return {

        "available":
            True,

        "data":
            data

    }


# ==================================================
# LATEST CSI DATA
# ==================================================

@app.get("/api/csi/latest")
def latest_csi_data():

    data = serial_reader.get_csi_data()


    if data is None:

        return {

            "available":
                False,

            "message":
                "No CSI data received yet."

        }


    return {

        "available":
            True,

        "data":
            data

    }


# ==================================================
# BACKEND STATUS
# ==================================================

@app.get("/api/status")
def system_status():

    return serial_reader.get_status()


# ==================================================
# DATASET RECORDING
# ==================================================
#
# Example (PowerShell / curl):
#   curl -X POST "http://127.0.0.1:8000/api/record/start?label=walking&subject=a"
#   ... perform the activity for 3-5 minutes ...
#   curl -X POST "http://127.0.0.1:8000/api/record/stop"

@app.post("/api/record/start")
def record_start(label: str, subject: str = "s0", note: str = ""):

    folder = serial_reader.start_recording(label, subject, note)

    if folder is None:

        return {
            "started": False,
            "message": "Already recording. Stop it first."
        }

    return {
        "started": True,
        "folder": folder
    }


@app.post("/api/record/stop")
def record_stop():

    result = serial_reader.stop_recording()

    if result is None:

        return {
            "stopped": False,
            "message": "Not recording."
        }

    return {
        "stopped": True,
        **result
    }


# ==================================================
# WEBSOCKET
# ==================================================

@app.websocket("/ws/live")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    print("[WEBSOCKET] Client connected")

    try:
        while True:
            sensor_data = serial_reader.get_sensor_data()
            csi_data = serial_reader.get_csi_data()
            status = serial_reader.get_status()

            message = {
                "type": "live_update",

                "sensor": sensor_data,

                "csi": csi_data,

                "status": status
            }

            await websocket.send_json(message)

            await asyncio.sleep(0.5)

    except Exception as error:
        print("[WEBSOCKET] Client disconnected:", error)