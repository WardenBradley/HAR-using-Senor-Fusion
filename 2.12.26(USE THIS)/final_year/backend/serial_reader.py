import serial
import json
import os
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

        # Dataset recording
        self.rec_dir = None
        self.rec_files = {}
        self.rec_counts = {"sens": 0, "csi": 0}
        self.rec_started = None
        self.rec_label = None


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

                # CH343 UART adapters use DTR/RTS for boot/reset. Opening with
                # both asserted can leave the board in reset or bootloader mode.
                self.serial_connection = serial.Serial(
                    port=None, baudrate=self.baudrate, timeout=1
                )
                self.serial_connection.dtr = False
                self.serial_connection.rts = False
                self.serial_connection.port = self.port
                self.serial_connection.open()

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

                    self._record("sens", data)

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

                    self._record("csi", data)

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
                    self.csi_count,

                "recording": self.rec_dir is not None,

                "record_label": self.rec_label,

                "record_counts": dict(self.rec_counts)
            }

    # ==================================================
    # DATASET RECORDING
    # ==================================================
    #
    # One folder per recording:
    #   sessions/<time>_<label>_<subject>/
    #       meta.json   label, subject, note, start time
    #       sens.jsonl  every #SENS record (mic, radar, DHT)
    #       csi.jsonl   every #CSI record (full packet)
    #
    # The ESP32 timestamps (microseconds) of #SENS and #CSI come from the
    # same clock, so no extra alignment is needed later.
    # Only ONE process can open the COM port, so recording lives here,
    # inside the same reader the dashboard already uses.

    def start_recording(self, label, subject="s0", note="",
                        root="sessions"):

        with self.lock:

            if self.rec_dir is not None:
                return None

            name = "{}_{}_{}".format(
                time.strftime("%Y%m%d_%H%M%S"),
                label,
                subject
            )

            folder = os.path.join(root, name)

            os.makedirs(folder, exist_ok=True)

            with open(
                os.path.join(folder, "meta.json"), "w"
            ) as f:

                json.dump({
                    "label": label,
                    "subject": subject,
                    "note": note,
                    "start_time": time.time()
                }, f)

            self.rec_files = {
                "sens": open(
                    os.path.join(folder, "sens.jsonl"), "w"
                ),
                "csi": open(
                    os.path.join(folder, "csi.jsonl"), "w"
                ),
            }

            self.rec_counts = {"sens": 0, "csi": 0}
            self.rec_started = time.time()
            self.rec_label = label
            self.rec_dir = folder

            return folder


    def stop_recording(self):

        with self.lock:

            if self.rec_dir is None:
                return None

            for f in self.rec_files.values():

                try:
                    f.close()

                except Exception:
                    pass

            result = {
                "folder": self.rec_dir,
                "seconds": round(time.time() - self.rec_started, 1),
                "records": dict(self.rec_counts)
            }

            self.rec_files = {}
            self.rec_dir = None
            self.rec_label = None

            return result


    def _record(self, kind, data):

        # called while self.lock is already held
        if self.rec_dir is None:
            return

        row = dict(data)

        row["pc_ts"] = time.time()

        self.rec_files[kind].write(
            json.dumps(row, separators=(",", ":")) + "\n"
        )

        self.rec_counts[kind] += 1
