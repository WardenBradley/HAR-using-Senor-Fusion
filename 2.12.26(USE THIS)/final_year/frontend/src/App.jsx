import { useEffect, useState } from "react";
import "./App.css";

const ACTIVITY_NAMES = {
  empty: "Empty Room",
  running: "Running",
  sitting: "Sitting",
  standing: "Standing",
  walking: "Walking",
};

function App() {
  const [sensorData, setSensorData] = useState(null);
  const [csiData, setCsiData] = useState(null);
  const [systemStatus, setSystemStatus] = useState(null);
  const [connected, setConnected] = useState(false);

  const [activity, setActivity] = useState(null);

  // Ask the backend (live.py) for the predicted activity once a second.
  useEffect(() => {
    let timer;
    let disposed = false;
    const base = import.meta.env.VITE_API_URL ||
      `http://${window.location.hostname}:8000`;
    const poll = async () => {
      let result;
      try {
        const response = await fetch(`${base}/api/activity`, {
          signal: AbortSignal.timeout(3000),
        });
        result = response.ok
          ? await response.json()
          : { available: false, reason: "start the backend with live.py" };
      } catch {
        result = { available: false, reason: "backend not reachable" };
      }
      if (disposed) return;
      setActivity(result);
      timer = setTimeout(poll, 1000);
    };
    poll();
    return () => {
      disposed = true;
      clearTimeout(timer);
    };
  }, []);

  useEffect(() => {
    let socket;
    let retryTimer;
    let disposed = false;
    // Defer initial connection so React StrictMode can clean up its trial mount.
    const connect = () => {
      if (disposed) return;
      const url = import.meta.env.VITE_WS_URL ||
        `${window.location.protocol === "https:" ? "wss" : "ws"}://${window.location.hostname}:8000/ws/live`;
      socket = new WebSocket(url);
      socket.onopen = () => {
        if (!disposed) setConnected(true);
      };
      socket.onmessage = (event) => {
        if (disposed) return;
        try {
          const message = JSON.parse(event.data);
          setSensorData(message.sensor ?? null);
          setCsiData(message.csi ?? null);
          setSystemStatus(message.status ?? null);
        } catch (error) {
          console.error("Invalid WebSocket data:", error);
        }
      };
      socket.onerror = () => socket.close();
      socket.onclose = () => {
        if (disposed) return;
        setConnected(false);
        setSensorData(null);
        setCsiData(null);
        setSystemStatus(null);
        retryTimer = setTimeout(connect, 2000);
      };
    };
    retryTimer = setTimeout(connect, 0);
    return () => {
      disposed = true;
      clearTimeout(retryTimer);
      socket?.close();
    };
  }, []);

  /* =========================================
     SENSOR VALUES
  ========================================= */

  const detected = sensorData?.presence === 1;

  const distance =
    sensorData?.distance != null && Number.isFinite(Number(sensorData.distance))
      ? Number(sensorData.distance).toFixed(2)
      : "--";

  const speed =
    sensorData?.speed != null && Number.isFinite(Number(sensorData.speed))
      ? Number(sensorData.speed).toFixed(2)
      : "--";

  const mic =
    sensorData?.mic_rms != null && Number.isFinite(Number(sensorData.mic_rms))
      ? Number(sensorData.mic_rms).toFixed(0)
      : "--";

  const temperature =
    sensorData?.temp != null && Number.isFinite(Number(sensorData.temp))
      ? Number(sensorData.temp).toFixed(1)
      : "--";

  const humidity =
    sensorData?.humidity != null && Number.isFinite(Number(sensorData.humidity))
      ? Number(sensorData.humidity).toFixed(1)
      : "--";

  /* =========================================
     CSI STATUS
  ========================================= */

  const csiPacketCount =
    systemStatus?.csi_packets ?? 0;

  const serialConnected = connected && Boolean(systemStatus?.serial_connected);
  const csiActive = serialConnected && csiData !== null;

  return (
    <div className="app">

      {/* =========================================
          HEADER
      ========================================= */}

      <header className="topbar">

        <div className="brand">

          <div className="brand-icon">
            ◎
          </div>

          <div>
            <h1>Smart Human Detection</h1>

            <p>
              Camera-Free Multi-Sensor Monitoring
            </p>
          </div>

        </div>


        <div className="live-status">

          <span
            className={`live-dot ${
              connected ? "online" : "offline"
            }`}
          ></span>

          {connected
            ? "SYSTEM ONLINE"
            : "DISCONNECTED"}

        </div>

      </header>


      {/* =========================================
          MAIN
      ========================================= */}

      <main className="main-container">


        {/* =========================================
            OVERVIEW
        ========================================= */}

        <section className="section-heading">

          <div>

            <p className="eyebrow">
              LIVE MONITORING
            </p>

            <h2>
              Detection Overview
            </h2>

          </div>


          <div className="update-info">
            Updates every 500 ms
          </div>

        </section>


        {/* =========================================
            HUMAN DETECTION
        ========================================= */}

        <section
          className={`detection-card ${
            detected ? "detected" : "clear"
          }`}
        >

          <div className="detection-left">

            <div className="detection-icon">
              {detected ? "●" : "○"}
            </div>


            <div>

              <p className="card-label">
                HUMAN PRESENCE
              </p>

              <h2>
                {detected
                  ? "Person Detected"
                  : sensorData ? "No Person Detected" : "Waiting for sensor data"}
              </h2>

              <p className="detection-description">

                {detected
                  ? "The mmWave radar currently reports a target in the monitored area."
                  : sensorData ? "No radar target is currently being reported in the monitored area." : "Waiting for live measurements from the ESP32."}

              </p>

            </div>

          </div>


          <div className="detection-status">

            <span>
              RADAR STATUS
            </span>

            <strong>
              {sensorData?.radar_ok
                ? "ONLINE"
                : "CHECK SENSOR"}
            </strong>

          </div>

        </section>


        {/* =========================================
            ACTIVITY RECOGNITION
        ========================================= */}

        <section className="detection-card clear activity-card">
          <div>
            <p className="card-label">PREDICTED ACTIVITY</p>
            <h2>
              {activity?.available
                ? ACTIVITY_NAMES[activity.activity] ?? activity.activity
                : "Waiting for prediction"}
            </h2>
            <p className="detection-description">
              {activity?.available
                ? "Random Forest on Wi-Fi CSI, mmWave radar and sound (last 2 seconds)."
                : activity?.reason ?? "Connecting to the backend."}
            </p>
          </div>
          <div className="detection-status">
            <span>VOTE SHARE</span>
            <strong>
              {activity?.available
                ? `${Math.round(activity.vote_share * 100)}%`
                : "--"}
            </strong>
          </div>
        </section>


        {/* =========================================
            SENSOR DATA HEADING
        ========================================= */}

        <section className="section-heading sensor-heading">

          <div>

            <p className="eyebrow">
              SENSOR DATA
            </p>

            <h2>
              Live Measurements
            </h2>

          </div>

        </section>


        {/* =========================================
            SENSOR GRID
        ========================================= */}

        <div className="sensor-grid">


          {/* DISTANCE */}

          <div className="metric-card">

            <div className="metric-top">

              <span className="metric-icon">
                ↔
              </span>

              <span className="metric-name">
                DISTANCE
              </span>

            </div>


            <div className="metric-value">

              {distance}

              <span>
                m
              </span>

            </div>


            <div className="metric-footer">
              mmWave Radar
            </div>

          </div>


          {/* SPEED */}

          <div className="metric-card">

            <div className="metric-top">

              <span className="metric-icon">
                ⇄
              </span>

              <span className="metric-name">
                SPEED
              </span>

            </div>


            <div className="metric-value">

              {speed}

              <span>
                m/s
              </span>

            </div>


            <div className="metric-footer">
              Target movement
            </div>

          </div>


          {/* MICROPHONE */}

          <div className="metric-card">

            <div className="metric-top">

              <span className="metric-icon">
                ♫
              </span>

              <span className="metric-name">
                MIC RMS
              </span>

            </div>


            <div className="metric-value">
              {mic}
            </div>


            <div className="metric-footer">
              INMP441 acoustic sensor
            </div>

          </div>


          {/* TEMPERATURE */}

          <div className="metric-card">

            <div className="metric-top">

              <span className="metric-icon">
                °C
              </span>

              <span className="metric-name">
                TEMPERATURE
              </span>

            </div>


            <div className="metric-value">

              {temperature}

              <span>
                °C
              </span>

            </div>


            <div className="metric-footer">
              DHT22
            </div>

          </div>


          {/* HUMIDITY */}

          <div className="metric-card">

            <div className="metric-top">

              <span className="metric-icon">
                %
              </span>

              <span className="metric-name">
                HUMIDITY
              </span>

            </div>


            <div className="metric-value">

              {humidity}

              <span>
                %
              </span>

            </div>


            <div className="metric-footer">
              DHT22
            </div>

          </div>


          {/* RADAR TARGET */}

          <div className="metric-card">

            <div className="metric-top">

              <span className="metric-icon">
                ◉
              </span>

              <span className="metric-name">
                RADAR TARGET
              </span>

            </div>


            <div
              className={`target-value ${
                detected
                  ? "target-yes"
                  : "target-no"
              }`}
            >
              {sensorData ? (detected ? "YES" : "NO") : "--"}
            </div>


            <div className="metric-footer">
              C4001 mmWave sensor
            </div>

          </div>

        </div>


        {/* =========================================
            WIFI CSI MONITORING
        ========================================= */}

        <section className="csi-panel">

          <div className="csi-header">

            <div>

              <p className="eyebrow">
                WIRELESS SENSING
              </p>

              <h2>
                Wi-Fi CSI Monitoring
              </h2>

              <p>
                Channel State Information received
                from the ESP32-S3
              </p>

            </div>


            <div className="csi-live">

              <span
                className={`csi-dot ${
                  csiActive
                    ? "active"
                    : "inactive"
                }`}
              ></span>

              {csiActive
                ? "CSI ACTIVE"
                : "WAITING FOR CSI"}

            </div>

          </div>


          {/* CSI SUMMARY */}

          <div className="csi-stats">


            <div className="csi-stat">

              <span>
                CSI Packets
              </span>

              <strong>
                {csiPacketCount}
              </strong>

            </div>


            <div className="csi-stat">

              <span>
                CSI Connection
              </span>

              <strong
                className={
                  csiActive
                    ? "status-good"
                    : "status-bad"
                }
              >
                {csiActive
                  ? "ACTIVE"
                  : "WAITING"}
              </strong>

            </div>


            <div className="csi-stat">

              <span>
                ESP32
              </span>

              <strong
                className={
                  serialConnected
                    ? "status-good"
                    : "status-bad"
                }
              >
                {serialConnected
                  ? "CONNECTED"
                  : "DISCONNECTED"}
              </strong>

            </div>

          </div>


          {/* LATEST CSI DATA */}

          <div className="csi-data">

            <div className="csi-data-title">
              Latest CSI Data
            </div>


            <pre>
              {csiData
                ? JSON.stringify(
                    csiData,
                    null,
                    2
                  )
                : "Waiting for CSI data..."}
            </pre>

          </div>

        </section>


        {/* =========================================
            BOTTOM SECTION
        ========================================= */}

        <div className="bottom-grid">


          {/* SENSOR HEALTH */}

          <section className="panel">

            <div className="panel-header">

              <div>

                <p className="eyebrow">
                  HARDWARE
                </p>

                <h2>
                  Sensor Health
                </h2>

              </div>

            </div>


            <div className="health-list">

              <HealthRow
                name="mmWave Radar"
                status={sensorData?.radar_ok}
                description="C4001"
              />


              <HealthRow
                name="Microphone"
                status={sensorData?.mic_ok}
                description="INMP441"
              />


              <HealthRow
                name="Temperature & Humidity"
                status={sensorData?.dht_ok}
                description="DHT22"
              />

            </div>

          </section>


          {/* SYSTEM INFORMATION */}

          <section className="panel">

            <div className="panel-header">

              <div>

                <p className="eyebrow">
                  SYSTEM
                </p>

                <h2>
                  Connection Information
                </h2>

              </div>

            </div>


            <div className="system-info">


              <div>

                <span>
                  Backend
                </span>

                <strong
                  className={
                    connected
                      ? "status-good"
                      : "status-bad"
                  }
                >
                  {connected
                    ? "ONLINE"
                    : "OFFLINE"}
                </strong>

              </div>


              <div>

                <span>
                  ESP32 Serial
                </span>

                <strong
                  className={
                    serialConnected
                      ? "status-good"
                      : "status-bad"
                  }
                >
                  {serialConnected
                    ? "CONNECTED"
                    : "DISCONNECTED"}
                </strong>

              </div>


              <div>

                <span>
                  Sensor Packets
                </span>

                <strong>
                  {systemStatus?.sensor_packets ??
                    "--"}
                </strong>

              </div>


              <div>

                <span>
                  CSI Packets
                </span>

                <strong>
                  {systemStatus?.csi_packets ??
                    "--"}
                </strong>

              </div>


              <div>

                <span>
                  Packet Sequence
                </span>

                <strong>
                  {sensorData?.seq ??
                    "--"}
                </strong>

              </div>

            </div>

          </section>

        </div>


        {/* =========================================
            FOOTER
        ========================================= */}

        <footer>

          <span>
            Smart Human Detection System
          </span>

          <span>
            ESP32-S3 • Wi-Fi CSI • mmWave •
            Acoustic • Environmental
          </span>

        </footer>


      </main>

    </div>
  );
}


/* =========================================
   SENSOR HEALTH COMPONENT
========================================= */

function HealthRow({
  name,
  status,
  description
}) {

  return (
    <div className="health-row">

      <div className="health-info">

        <span
          className={`health-dot ${
            status
              ? "healthy"
              : "unhealthy"
          }`}
        ></span>


        <div>

          <strong>
            {name}
          </strong>

          <small>
            {description}
          </small>

        </div>

      </div>


      <span
        className={`health-status ${
          status
            ? "status-good"
            : "status-bad"
        }`}
      >
        {status
          ? "WORKING"
          : status == null ? "WAITING" : "ERROR"}
      </span>

    </div>
  );
}


export default App;