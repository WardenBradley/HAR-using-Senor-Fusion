// =====================================================
// ESP32 SETTINGS
// =====================================================

const ESP32_IP = "192.168.4.1";

const API_URL =
    `http://${ESP32_IP}/api/sensor-data`;


// =====================================================
// GET SENSOR DATA
// =====================================================

async function getSensorData() {

    try {

        const response =
            await fetch(API_URL);


        // Check if ESP32 responded correctly

        if (!response.ok) {

            throw new Error(
                "ESP32 API response error"
            );

        }


        // Convert JSON response

        const data =
            await response.json();


        // =================================================
        // HUMAN / RADAR PRESENCE
        // =================================================

        const presenceElement =
            document.getElementById(
                "presence"
            );


        if (data.presence === 1) {

            presenceElement.innerText =
                "🟢 TARGET DETECTED";

            presenceElement.className =
                "detected";

        }
        else {

            presenceElement.innerText =
                "🔴 NO TARGET";

            presenceElement.className =
                "not-detected";

        }


        // =================================================
        // NUMBER OF TARGETS
        // =================================================

        document.getElementById(
            "targets"
        ).innerText =
            data.targets;


        document.getElementById(
            "radarTargets"
        ).innerText =
            data.targets;


        // =================================================
        // RADAR DISTANCE
        // =================================================

        document.getElementById(
            "distance"
        ).innerText =
            Number(data.distance).toFixed(2);


        // =================================================
        // RADAR SPEED
        // =================================================

        document.getElementById(
            "speed"
        ).innerText =
            Number(data.speed).toFixed(2);


        // =================================================
        // MICROPHONE RMS
        // =================================================

        document.getElementById(
            "mic"
        ).innerText =
            Math.round(data.micRMS);


        // =================================================
        // TEMPERATURE
        // =================================================

        if (
            data.temperature !== null &&
            data.temperature !== undefined
        ) {

            document.getElementById(
                "temperature"
            ).innerText =
                Number(
                    data.temperature
                ).toFixed(1);

        }
        else {

            document.getElementById(
                "temperature"
            ).innerText =
                "--";

        }


        // =================================================
        // HUMIDITY
        // =================================================

        if (
            data.humidity !== null &&
            data.humidity !== undefined
        ) {

            document.getElementById(
                "humidity"
            ).innerText =
                Number(
                    data.humidity
                ).toFixed(1);

        }
        else {

            document.getElementById(
                "humidity"
            ).innerText =
                "--";

        }


        // =================================================
        // CONNECTION STATUS
        // =================================================

        document.getElementById(
            "connection"
        ).innerText =
            "🟢 ESP32 Connected";


        document.getElementById(
            "connection"
        ).className =
            "connected";

    }


    catch (error) {

        console.log(
            "ESP32 connection error:",
            error
        );


        // =================================================
        // CONNECTION ERROR
        // =================================================

        document.getElementById(
            "connection"
        ).innerText =
            "🔴 ESP32 Disconnected";


        document.getElementById(
            "connection"
        ).className =
            "disconnected";

    }

}


// =====================================================
// UPDATE EVERY 500 ms
// =====================================================

setInterval(
    getSensorData,
    500
);


// =====================================================
// GET DATA IMMEDIATELY
// =====================================================

getSensorData();