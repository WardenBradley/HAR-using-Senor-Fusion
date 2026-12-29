# Running the live dashboard

1. Connect the ESP32-S3 through its CH343 UART USB socket (COM9).
2. Close Arduino Serial Monitor before running the backend; only one app can use COM9.
3. Double-click start-backend.cmd in this folder. Keep the backend running.
4. In frontend, run npm run dev and open http://localhost:5173.

First-time backend setup: python -m pip install -r backend\requirements.txt

The frontend retries its WebSocket every 2 seconds. Backend ONLINE means FastAPI is reachable; ESP32 CONNECTED means the serial port opened. Sensor and CSI packet counts confirm actual data receipt.

The firmware explicitly sends Serial output through UART0 (CH343), including when USB CDC On Boot is enabled. Re-upload this sketch after editing it. A separate Wi-Fi sender/access point matching the configured SSID is needed for CSI; sensor packets can arrive without CSI.

Backend logs: backend\logs\backend.log and backend\logs\backend-error.log.
Health endpoint: http://127.0.0.1:8000/api/health
Latest status: http://127.0.0.1:8000/api/status

To change the serial port, set ESP32_PORT before starting the backend. Default baud is 921600; ESP32_BAUD can override it.
