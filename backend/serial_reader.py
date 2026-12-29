import serial
import json
import threading
import time


class SerialReader:

    def __init__(self, port="COM9", baudrate=921600):

        self.port = port
        self.baudrate = baudrate

        self.serial_connection = None

        self.running = False
        self.thread = None

        self.lock = threading.Lock()

        # Latest sensor snapshot
        self.latest_sensor_data = None

        # Latest CSI packet
        self.latest_csi_data = None

        # Connection status
        self.connected = False

        # Statistics
        self.csi_count = 0
        self.sensor_count = 0


    # ==================================================
    # START READER
    # ==================================================

    def start(self):

        self.running = True

        self.thread = threading.Thread(
            target=self._read_loop,
            daemon=True
        )

        self.thread.start()


    # ==================================================
    # STOP READER
    # ==================================================

    def stop(self):

        self.running = False

        if self.serial_connection:

            try:
                self.serial_connection.close()

            except Exception:
                pass


    # ==================================================
    # SERIAL READING LOOP
    # ==================================================

    def _read_loop(self):

        while self.running:

            try:

                print(
                    f"[SERIAL] Connecting to {self.port}..."
                )

                self.serial_connection = serial.Serial(
                    self.port,
                    self.baudrate,
                    timeout=1
                )

                self.connected = True

                print(
                    f"[SERIAL] Connected to {self.port}"
                )

                while self.running:

                    line = (
                        self.serial_connection
                        .readline()
                        .decode(
                            "utf-8",
                            errors="ignore"
                        )
                        .strip()
                    )


                    if not line:
                        continue


                    self._process_line(line)


            except serial.SerialException as error:

                self.connected = False

                print(
                    f"[SERIAL] Connection error: {error}"
                )

                time.sleep(2)


            except Exception as error:

                self.connected = False

                print(
                    f"[SERIAL] Error: {error}"
                )

                time.sleep(2)


            finally:

                self.connected = False

                if self.serial_connection:

                    try:
                        self.serial_connection.close()

                    except Exception:
                        pass


    # ==================================================
    # PROCESS EACH SERIAL LINE
    # ==================================================

    def _process_line(self, line):

        # ----------------------------------------------
        # SENSOR DATA
        # ----------------------------------------------

        if line.startswith("#SENS"):

            try:

                json_text = line[5:].strip()

                data = json.loads(json_text)

                with self.lock:

                    self.latest_sensor_data = data

                    self.sensor_count += 1

                print(
                    "[SENSOR]",
                    data
                )

            except json.JSONDecodeError:

                print(
                    "[SENSOR] Invalid JSON:",
                    line
                )


        # ----------------------------------------------
        # CSI DATA
        # ----------------------------------------------

        elif line.startswith("#CSI"):

            try:

                json_text = line[4:].strip()

                data = json.loads(json_text)

                with self.lock:

                    self.latest_csi_data = data

                    self.csi_count += 1

            except json.JSONDecodeError:

                print(
                    "[CSI] Invalid JSON"
                )


        # ----------------------------------------------
        # STATUS
        # ----------------------------------------------

        elif line.startswith("#STAT"):

            print(
                "[ESP32 STATUS]",
                line
            )


        # ----------------------------------------------
        # DEBUG
        # ----------------------------------------------

        elif line.startswith("#DBG"):

            print(
                "[ESP32 DEBUG]",
                line
            )


        # ----------------------------------------------
        # OTHER ESP32 MESSAGES
        # ----------------------------------------------

        else:

            print(
                "[ESP32]",
                line
            )


    # ==================================================
    # GET LATEST SENSOR DATA
    # ==================================================

    def get_sensor_data(self):

        with self.lock:

            if self.latest_sensor_data is None:

                return None

            return self.latest_sensor_data.copy()


    # ==================================================
    # GET LATEST CSI DATA
    # ==================================================

    def get_csi_data(self):

        with self.lock:

            if self.latest_csi_data is None:

                return None

            return self.latest_csi_data.copy()


    # ==================================================
    # GET STATUS
    # ==================================================

    def get_status(self):

        with self.lock:

            return {

                "serial_connected":
                    self.connected,

                "port":
                    self.port,

                "baudrate":
                    self.baudrate,

                "sensor_packets":
                    self.sensor_count,

                "csi_packets":
                    self.csi_count
            }