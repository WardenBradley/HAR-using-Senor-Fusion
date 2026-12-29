/*
 * ESP32-S3 Wi-Fi CSI Receiver + Multi-Sensor Hub   (DIAGNOSTIC BUILD)
 * ----------------------------------------------
 * RECEIVER / HUB : ESP32-S3 (this sketch)
 *                  - Wi-Fi station + CSI receiver, streamed over serial
 *                  - INMP441 I2S microphone
 *                  - DFRobot C4001 mmWave radar (UART1)
 *                  - DHT22 temperature / humidity
 * SENDER         : ESP32 WROOM DevKit V1 - Wi-Fi access point (separate sketch)
 *
 * Serial stream (921600 baud), one line per record, all written from loop() only
 * so lines can never interleave:
 *   #CSI  {...,"csi":[...]}     Wi-Fi CSI packet          (unchanged format)
 *   #SENS {...}                 sensor snapshot, 10 Hz
 *   #STAT ...                   status every 5 s
 *   #DBG  ...                   dequeue counter
 *   [RX] / [SENS] / [BOOT] / [DIAG] ...   human-readable messages
 *
 * DIAGNOSTICS: after any crash/reboot the [BOOT] line shows the reset reason and
 * the last step each task reached before it died (kept in RTC memory).
 *   sensor steps: 1 mic init, 2 dht init, 3 radar init, 4 loop top, 10 mic read,
 *                 11 radar targets, 12 radar range, 13 radar speed,
 *                 14 radar retry, 15 dht read, 16 publish
 *   main steps  : 1 setup, 2 queue+task, 3 wifi connect, 4 maintain, 5 traffic,
 *                 6 udp drain, 7 emit packet, 8 pumpSensors, 9 status
 *
 * Libraries needed (Library Manager): "DFRobot_C4001", "DHT sensor library" (Adafruit,
 * plus its "Adafruit Unified Sensor" dependency).
 *
 * Arduino IDE settings (Tools menu):
 *   Board                : ESP32S3 Dev Module
 *   USB CDC On Boot      : Disabled  -> use the port labelled UART / COM (baud applies)
 *                          Enabled   -> use the port labelled USB (native, baud ignored)
 *   Core Debug Level     : None
 *   Flash / PSRAM        : match your module (wrong PSRAM setting = boot loop)
 */

#include <WiFi.h>
#include <WiFiUdp.h>
#include "esp_wifi.h"
#include "esp_timer.h"
#include "esp_log.h"
#include "esp_attr.h"
#include "esp_system.h"
#include "esp_idf_version.h"
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <freertos/queue.h>
#include <driver/i2s.h>
#include <DFRobot_C4001.h>
#include <DHT.h>
#include <math.h>

// The dashboard uses the CH343 UART adapter (COM9). Keep output on UART0
// even when Arduino IDE has USB CDC On Boot enabled.
#if ARDUINO_USB_CDC_ON_BOOT
#undef Serial
#define Serial Serial0
#endif

#if !defined(CONFIG_IDF_TARGET_ESP32S3)
#warning "This sketch is tuned for ESP32-S3. Select Tools > Board > ESP32S3 Dev Module."
#endif

enum OutputMode {
  OUTPUT_SERIAL_JSON = 0,
  OUTPUT_SERIAL_CSV  = 1,
  OUTPUT_NONE        = 2
};

// ------------------------- User configuration -------------------------
// ---- Diagnostics (set DIAG_QUIET to 0 once the reboot is fixed) ----
#define DIAG_QUIET          1               // 1 = no #CSI / #SENS lines, so any panic text is easy to read
#define ENABLE_MIC          1               // set one to 0 at a time to bisect the crash
#define ENABLE_RADAR        1
#define ENABLE_DHT          1

// ---- Wi-Fi / CSI ----
#define WIFI_SSID           "CSI Sensing"
#define WIFI_PASSWORD       "12344321"
#define WIFI_CHANNEL        6               // expected AP channel (only used for a warning)
#define TRAFFIC_RATE_HZ     60              // probe rate
#define TRAFFIC_PAYLOAD     "CSI_PROBE"
#define SERIAL_BAUD         921600          // ignored on native USB CDC
#define CONNECT_TIMEOUT_MS  30000UL
#define RECONNECT_PERIOD_MS 5000UL
#define RESTART_AFTER_MS    120000UL
#define STATUS_PERIOD_MS    5000UL
#define CSI_MAX_BYTES       384             // LLTF 128 + HT-LTF 128 + STBC HT-LTF 128
#define CSI_QUEUE_LEN       128
#define FILTER_BY_AP_MAC    1               // 1 = keep only frames sent by the AP
#define DEBUG_DEQUEUE       1               // "#DBG dequeue count=N" every 50 packets
#define OUTPUT_MODE         (DIAG_QUIET ? OUTPUT_NONE : OUTPUT_SERIAL_JSON)
#define FIRMWARE_VERSION    "1.2.2-s3-hub-diag"

// ---- Sensor hub ----
#define SENSOR_PERIOD_MS    100UL           // #SENS rate (10 Hz)
#define DHT_PERIOD_MS       2000UL          // DHT22 cannot be polled faster than ~0.5 Hz
#define RADAR_RETRY_MS      3000UL          // retry radar init if it did not answer
#define SENSOR_TASK_STACK   12288           // was 8192; radar/DHT libraries can be stack-hungry
#define SENSOR_TASK_CORE    1               // Wi-Fi runs on core 0

// INMP441 microphone (I2S)
#define I2S_WS_PIN          4
#define I2S_SCK_PIN         5
#define I2S_SD_PIN          6
#define I2S_PORT            I2S_NUM_0
#define MIC_SAMPLE_RATE     16000
#define MIC_BUFFER_LEN      512
#define MIC_CHANNEL_FORMAT  I2S_CHANNEL_FMT_ONLY_LEFT   // L/R pin on GND = left

// C4001 mmWave radar (UART1)
#define RADAR_RX_PIN        17
#define RADAR_TX_PIN        18
#define RADAR_BAUD          9600
#define RADAR_MODE          eSpeedMode      // speed mode: target count, range (m), speed (m/s)

// DHT22
#define DHT_PIN             7
#define DHT_TYPE            DHT22
// ----------------------------------------------------------------------

// ---- Crash breadcrumbs: survive a software/panic reset in RTC memory ----
#define STEP_MAGIC 0xC51A5EEDu
static RTC_NOINIT_ATTR uint32_t rtc_magic;
static RTC_NOINIT_ATTR volatile uint32_t rtc_step_sensor;
static RTC_NOINIT_ATTR volatile uint32_t rtc_step_main;
#define SENS_STEP(n) (rtc_step_sensor = (uint32_t)(n))
#define MAIN_STEP(n) (rtc_step_main = (uint32_t)(n))

typedef struct {
  int64_t  ts_us;
  uint32_t seq;
  int8_t   csi[CSI_MAX_BYTES];
  uint16_t csi_len;
  int8_t   rssi;
  int8_t   noise_floor;
  uint8_t  channel;
  uint8_t  secondary_channel;
  uint8_t  sig_mode;
  uint8_t  mcs;
  uint8_t  cwb;
  uint8_t  rate;
  uint8_t  aggregation;
  uint8_t  stbc;
  uint8_t  fec_coding;
  uint8_t  sgi;
  uint8_t  ampdu_cnt;
  uint16_t sig_len;
  uint8_t  rx_state;
  uint8_t  ant;
  uint32_t ts_wifi_us;
  uint8_t  mac[6];
  uint8_t  first_word_invalid;
} CsiPacket;

// Latest sensor readings, written by sensorTask, read by loop()
typedef struct {
  uint32_t seq;          // 0 = nothing published yet
  int64_t  ts_us;
  float    mic_rms;
  float    distance;     // metres
  float    speed;        // m/s
  float    temp;         // deg C, NAN until first valid read
  float    humidity;     // %,     NAN until first valid read
  uint8_t  presence;
  uint8_t  mic_ok;
  uint8_t  radar_ok;
} SensorSnapshot;

// ---- CSI state ----
static QueueHandle_t s_csi_queue   = nullptr;
static WiFiUDP       s_udp;
static uint32_t      s_rx_seq      = 0;
static uint32_t      s_dropped     = 0;
static uint32_t      s_cb_errors   = 0;
static uint32_t      s_rx_errors   = 0;
static uint32_t      s_filtered    = 0;
static uint32_t      s_probes_sent = 0;
static uint32_t      s_reconnects  = 0;
static uint32_t      s_last_probe_ms     = 0;
static uint32_t      s_last_status_ms    = 0;
static uint32_t      s_last_conn_ms      = 0;
static uint32_t      s_last_reconnect_ms = 0;
static uint32_t      s_last_csi_try_ms   = 0;
static uint16_t      s_probe_id    = 0;
static bool          s_csi_enabled = false;
static bool          s_udp_open    = false;
static bool          s_was_connected = false;

static volatile bool s_ap_bssid_valid = false;
static uint8_t       s_ap_bssid[6]    = {0};

// ---- Sensor state ----
static int32_t             s_mic_samples[MIC_BUFFER_LEN];
static HardwareSerial      mmwaveSerial(1);
static DFRobot_C4001_UART  radar(&mmwaveSerial, RADAR_BAUD, RADAR_RX_PIN, RADAR_TX_PIN);
static DHT                 dht(DHT_PIN, DHT_TYPE);

static SensorSnapshot s_sens;                                   // zero-initialised
static portMUX_TYPE   s_sens_mux = portMUX_INITIALIZER_UNLOCKED;
static uint32_t       s_sens_last_emitted = 0;
static int8_t         s_prev_mic_ok   = -1;
static int8_t         s_prev_radar_ok = -1;
static int8_t         s_prev_dht_ok   = -1;
static TaskHandle_t   s_sensor_task   = nullptr;
static uint32_t       s_last_diag_ms  = 0;

// =====================================================================
//  PART 1 - Wi-Fi CSI
// =====================================================================

// ---------------------------------------------------------------------
// CSI callback (runs in the Wi-Fi task - must be fast)
// ---------------------------------------------------------------------
static void csi_rx_callback(void *ctx, wifi_csi_info_t *data) {
  (void)ctx;
  if (data == nullptr || data->buf == nullptr) {
    s_cb_errors++;
    return;
  }
  if (data->rx_ctrl.rx_state != 0) {
    s_rx_errors++;
    return;
  }
#if FILTER_BY_AP_MAC
  if (s_ap_bssid_valid && memcmp(data->mac, s_ap_bssid, 6) != 0) {
    s_filtered++;
    return;
  }
#endif
  if (!s_csi_queue) return;

  CsiPacket pkt;
  memset(&pkt, 0, sizeof(pkt));
  pkt.ts_us  = esp_timer_get_time();
  pkt.seq    = s_rx_seq++;
  pkt.rssi   = (int8_t)data->rx_ctrl.rssi;
  pkt.noise_floor = (int8_t)data->rx_ctrl.noise_floor;
  pkt.channel           = (uint8_t)data->rx_ctrl.channel;
  pkt.secondary_channel = (uint8_t)data->rx_ctrl.secondary_channel;
  pkt.sig_mode    = (uint8_t)data->rx_ctrl.sig_mode;
  pkt.mcs         = (uint8_t)data->rx_ctrl.mcs;
  pkt.cwb         = (uint8_t)data->rx_ctrl.cwb;
  pkt.rate        = (uint8_t)data->rx_ctrl.rate;
  pkt.aggregation = (uint8_t)data->rx_ctrl.aggregation;
  pkt.stbc        = (uint8_t)data->rx_ctrl.stbc;
  pkt.fec_coding  = (uint8_t)data->rx_ctrl.fec_coding;
  pkt.sgi         = (uint8_t)data->rx_ctrl.sgi;
  pkt.ampdu_cnt   = (uint8_t)data->rx_ctrl.ampdu_cnt;
  pkt.sig_len     = (uint16_t)data->rx_ctrl.sig_len;
  pkt.rx_state    = (uint8_t)data->rx_ctrl.rx_state;
  pkt.ant         = (uint8_t)data->rx_ctrl.ant;
  pkt.ts_wifi_us  = (uint32_t)data->rx_ctrl.timestamp;
  memcpy(pkt.mac, data->mac, 6);
  pkt.first_word_invalid = data->first_word_invalid ? 1 : 0;
  uint16_t n = data->len;
  if (n > CSI_MAX_BYTES) n = CSI_MAX_BYTES;
  pkt.csi_len = n;
  memcpy(pkt.csi, data->buf, n);

  if (xQueueSend(s_csi_queue, &pkt, 0) != pdTRUE) {
    s_dropped++;
  }
}

// ---------------------------------------------------------------------
// PHY tuning - call only AFTER WiFi.mode() has initialised the driver
// ---------------------------------------------------------------------
static void applyPhyTuning() {
  esp_err_t err = esp_wifi_set_protocol(
      WIFI_IF_STA, WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N);
  if (err != ESP_OK) {
    Serial.printf("[RX] WARNING: esp_wifi_set_protocol -> %d\n", (int)err);
  }
  err = esp_wifi_set_bandwidth(WIFI_IF_STA, WIFI_BW_HT20);
  if (err != ESP_OK) {
    Serial.printf("[RX] WARNING: esp_wifi_set_bandwidth -> %d\n", (int)err);
  }
  err = esp_wifi_set_ps(WIFI_PS_NONE);
  if (err != ESP_OK) {
    Serial.printf("[RX] WARNING: esp_wifi_set_ps -> %d\n", (int)err);
  }
}

// ---------------------------------------------------------------------
// CSI configuration - safe to call only after Wi-Fi is connected
// ---------------------------------------------------------------------
static bool configureCsi() {
  wifi_csi_config_t csi_config;
  memset(&csi_config, 0, sizeof(csi_config));
  csi_config.lltf_en           = true;
  csi_config.htltf_en          = true;
  csi_config.stbc_htltf2_en    = true;
  csi_config.ltf_merge_en      = true;
  csi_config.channel_filter_en = false;   // keep per-subcarrier detail for sensing
  csi_config.manu_scale        = false;
  csi_config.shift             = 0;
#if ESP_IDF_VERSION >= ESP_IDF_VERSION_VAL(5, 0, 0)
  csi_config.dump_ack_en       = false;
#endif

  esp_err_t err = esp_wifi_set_csi_config(&csi_config);
  if (err != ESP_OK) {
    Serial.printf("[RX] ERROR: esp_wifi_set_csi_config -> %d\n", (int)err);
    return false;
  }
  err = esp_wifi_set_csi_rx_cb(&csi_rx_callback, nullptr);
  if (err != ESP_OK) {
    Serial.printf("[RX] ERROR: esp_wifi_set_csi_rx_cb -> %d\n", (int)err);
    return false;
  }
  err = esp_wifi_set_csi(true);
  if (err != ESP_OK) {
    Serial.printf("[RX] ERROR: esp_wifi_set_csi(true) -> %d\n", (int)err);
    return false;
  }
  s_csi_enabled = true;
  return true;
}

static void ensureCsi() {
  if (s_csi_enabled) return;
  const uint32_t now = millis();
  if (s_last_csi_try_ms != 0 && now - s_last_csi_try_ms < 2000UL) return;
  s_last_csi_try_ms = now;
  if (configureCsi()) {
    Serial.println("[RX] CSI capture enabled");
  } else {
    Serial.println("[RX] ERROR: CSI configuration failed, will retry");
  }
}

// ---------------------------------------------------------------------
// Connection management
// ---------------------------------------------------------------------
static void refreshApBssid() {
  s_ap_bssid_valid = false;
  uint8_t *b = WiFi.BSSID();
  if (b != nullptr) {
    memcpy(s_ap_bssid, b, 6);
    s_ap_bssid_valid = true;
  }
}

static void printConnectionInfo() {
  Serial.println("[RX] ---------------- connection info ----------------");
  Serial.printf("[RX] firmware version : %s\n", FIRMWARE_VERSION);
  Serial.printf("[RX] station MAC      : %s\n", WiFi.macAddress().c_str());
  Serial.printf("[RX] SSID             : %s\n", WIFI_SSID);
  Serial.printf("[RX] AP BSSID         : %s\n", WiFi.BSSIDstr().c_str());
  Serial.printf("[RX] Wi-Fi channel    : %d\n", WiFi.channel());
  if (WiFi.channel() != WIFI_CHANNEL) {
    Serial.printf("[RX] WARNING: AP is on channel %d, expected %d\n",
                  WiFi.channel(), WIFI_CHANNEL);
  }
  Serial.printf("[RX] IP address       : %s\n", WiFi.localIP().toString().c_str());
  Serial.printf("[RX] gateway (AP)     : %s\n", WiFi.gatewayIP().toString().c_str());
  Serial.printf("[RX] probe rate       : %u Hz\n", (unsigned)TRAFFIC_RATE_HZ);
  Serial.printf("[RX] output mode      : %s\n",
                OUTPUT_MODE == OUTPUT_SERIAL_JSON ? "SERIAL_JSON" :
                OUTPUT_MODE == OUTPUT_SERIAL_CSV  ? "SERIAL_CSV"  : "NONE");
  Serial.printf("[RX] AP MAC filter    : %s\n", FILTER_BY_AP_MAC ? "on" : "off");
  Serial.println("[RX] -------------------------------------------------");
}

static bool connectToAp() {
  Serial.printf("[RX] connecting to SSID '%s'...\n", WIFI_SSID);
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);        // initialises the Wi-Fi driver; esp_wifi_* is safe after this
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  applyPhyTuning();
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  const uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED) {
    if (millis() - start > CONNECT_TIMEOUT_MS) {
      Serial.println("[RX] ERROR: connection timeout");
      return false;
    }
    delay(100);
  }
  s_last_conn_ms = millis();
  refreshApBssid();
  printConnectionInfo();
  return true;
}

static void maintainConnection() {
  const uint32_t now = millis();

  if (WiFi.status() == WL_CONNECTED) {
    s_last_conn_ms = now;
    if (!s_was_connected) {
      // Link just came up (first connect or after a drop)
      s_was_connected = true;
      refreshApBssid();
      if (!s_udp_open) {
        s_udp_open = (s_udp.begin(8888) == 1);
        if (!s_udp_open) Serial.println("[RX] WARNING: UDP socket could not be opened");
      }
    }
    ensureCsi();
    return;
  }

  s_was_connected = false;
  if (now - s_last_reconnect_ms >= RECONNECT_PERIOD_MS) {
    s_last_reconnect_ms = now;
    s_reconnects++;
    Serial.println("[RX] WARNING: link down, attempting reconnect");
    WiFi.reconnect();
  }
  if (now - s_last_conn_ms > RESTART_AFTER_MS) {
    Serial.println("[RX] ERROR: offline too long, restarting");
    delay(100);
    ESP.restart();
  }
}

// ---------------------------------------------------------------------
// Traffic generation (UDP probes) - only if connected
// ---------------------------------------------------------------------
static void pumpTraffic() {
  if (WiFi.status() != WL_CONNECTED || TRAFFIC_RATE_HZ == 0) return;
  const uint32_t period_ms = 1000UL / (uint32_t)TRAFFIC_RATE_HZ;
  const uint32_t now = millis();
  if (now - s_last_probe_ms < period_ms) return;
  s_last_probe_ms = now;
  char payload[32];
  snprintf(payload, sizeof(payload), "%s|%u", TRAFFIC_PAYLOAD, (unsigned)(s_probe_id++));
  s_udp.beginPacket(WiFi.gatewayIP(), 8765);
  s_udp.write((const uint8_t *)payload, strlen(payload));
  if (s_udp.endPacket() == 1) {
    s_probes_sent++;
  } else {
    s_cb_errors++;
  }
}

static void drainUdp() {
  while (s_udp.parsePacket() > 0) {
    s_udp.flush();
  }
}

// ---------------------------------------------------------------------
// Output formatting (CSI)
// ---------------------------------------------------------------------
// JSON line in the shape the Python parser expects:  #CSI {...,"csi":[...]}\n
// Returns the number of bytes written, or 0 if the packet did not fit.
static size_t format_json(const CsiPacket &p, char *out, const size_t cap) {
  int h = snprintf(
      out, cap,
      "#CSI {\"timestamp\":%lld,\"seq\":%lu,\"rssi\":%d,"
      "\"channel\":%u,\"secondary_channel\":%u,\"sig_mode\":%u,"
      "\"mcs\":%u,\"cwb\":%u,\"rate\":%u,\"aggregation\":%u,"
      "\"stbc\":%u,\"fec_coding\":%u,\"sgi\":%u,"
      "\"noise_floor\":%d,\"ampdu_cnt\":%u,\"sig_len\":%u,"
      "\"rx_state\":%u,\"ant\":%u,\"timestamp_wifi\":%lu,"
      "\"mac\":\"%02X%02X%02X%02X%02X%02X\",\"first_word_invalid\":%u,"
      "\"csi_len\":%u,\"csi\":[",
      (long long)p.ts_us, (unsigned long)p.seq, (int)p.rssi,
      (unsigned)p.channel, (unsigned)p.secondary_channel,
      (unsigned)p.sig_mode, (unsigned)p.mcs, (unsigned)p.cwb,
      (unsigned)p.rate, (unsigned)p.aggregation, (unsigned)p.stbc,
      (unsigned)p.fec_coding, (unsigned)p.sgi, (int)p.noise_floor,
      (unsigned)p.ampdu_cnt, (unsigned)p.sig_len, (unsigned)p.rx_state,
      (unsigned)p.ant, (unsigned long)p.ts_wifi_us,
      p.mac[0], p.mac[1], p.mac[2], p.mac[3], p.mac[4], p.mac[5],
      (unsigned)p.first_word_invalid, (unsigned)p.csi_len);
  if (h < 0 || (size_t)h >= cap) return 0;
  size_t n = (size_t)h;

  for (uint16_t i = 0; i < p.csi_len; i++) {
    int w = snprintf(out + n, cap - n, "%s%d", (i == 0) ? "" : ",", (int)p.csi[i]);
    if (w < 0 || (size_t)w >= cap - n) return 0;
    n += (size_t)w;
  }
  if (n + 4 > cap) return 0;
  out[n++] = ']';
  out[n++] = '}';
  out[n++] = '\n';
  out[n]   = '\0';
  return n;
}

static size_t format_csv(const CsiPacket &p, char *out, const size_t cap) {
  int h = snprintf(
      out, cap,
      "%lld,%lu,%d,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%d,%u,%u,%u,%u,%lu,"
      "%02X%02X%02X%02X%02X%02X,%u,%u",
      (long long)p.ts_us, (unsigned long)p.seq, (int)p.rssi,
      (unsigned)p.channel, (unsigned)p.secondary_channel,
      (unsigned)p.sig_mode, (unsigned)p.mcs, (unsigned)p.cwb,
      (unsigned)p.rate, (unsigned)p.aggregation, (unsigned)p.stbc,
      (unsigned)p.fec_coding, (unsigned)p.sgi, (int)p.noise_floor,
      (unsigned)p.ampdu_cnt, (unsigned)p.sig_len, (unsigned)p.rx_state,
      (unsigned)p.ant, (unsigned long)p.ts_wifi_us,
      p.mac[0], p.mac[1], p.mac[2], p.mac[3], p.mac[4], p.mac[5],
      (unsigned)p.first_word_invalid, (unsigned)p.csi_len);
  if (h < 0 || (size_t)h >= cap) return 0;
  size_t n = (size_t)h;

  for (uint16_t i = 0; i < p.csi_len; i++) {
    int w = snprintf(out + n, cap - n, ",%d", (int)p.csi[i]);
    if (w < 0 || (size_t)w >= cap - n) return 0;
    n += (size_t)w;
  }
  if (n + 2 > cap) return 0;
  out[n++] = '\n';
  out[n]   = '\0';
  return n;
}

static void emit_packet(const CsiPacket &p) {
  static char line_buffer[4096];
  if (OUTPUT_MODE == OUTPUT_NONE) return;

  const size_t n = (OUTPUT_MODE == OUTPUT_SERIAL_CSV)
                     ? format_csv(p, line_buffer, sizeof(line_buffer))
                     : format_json(p, line_buffer, sizeof(line_buffer));
  if (n == 0) return;   // never emit a partial line

  Serial.write((const uint8_t *)line_buffer, n);
}

static void pumpStatus() {
  const uint32_t now = millis();
  if (now - s_last_status_ms < STATUS_PERIOD_MS) return;
  s_last_status_ms = now;
  Serial.printf(
      "#STAT uptime_s=%lu rx=%lu dropped=%lu rx_errors=%lu cb_errors=%lu "
      "probes=%lu reconnects=%lu rssi=%d heap=%u csi=%d filtered=%lu\n",
      (unsigned long)(now / 1000UL), (unsigned long)s_rx_seq,
      (unsigned long)s_dropped, (unsigned long)s_rx_errors,
      (unsigned long)s_cb_errors, (unsigned long)s_probes_sent,
      (unsigned long)s_reconnects,
      WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0,
      (unsigned)ESP.getFreeHeap(), (int)s_csi_enabled,
      (unsigned long)s_filtered);
}

// Diagnostic heartbeat: stack headroom and heap low-water mark
static void pumpDiag() {
#if DIAG_QUIET
  const uint32_t now = millis();
  if (now - s_last_diag_ms < STATUS_PERIOD_MS) return;
  s_last_diag_ms = now;
  Serial.printf("[DIAG] heap_min=%u sensor_stack_free=%u loop_stack_free=%u "
                "sensor_step=%u main_step=%u\n",
                (unsigned)ESP.getMinFreeHeap(),
                s_sensor_task ? (unsigned)uxTaskGetStackHighWaterMark(s_sensor_task) : 0u,
                (unsigned)uxTaskGetStackHighWaterMark(NULL),
                (unsigned)rtc_step_sensor, (unsigned)rtc_step_main);
#endif
}

// =====================================================================
//  PART 2 - Sensor hub (INMP441 mic + C4001 radar + DHT22)
// =====================================================================

// ---------------------------------------------------------------------
// INMP441 microphone (legacy I2S driver)
// ---------------------------------------------------------------------
static bool initMic() {
  i2s_config_t cfg;
  memset(&cfg, 0, sizeof(cfg));
  cfg.mode                 = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX);
  cfg.sample_rate          = MIC_SAMPLE_RATE;
  cfg.bits_per_sample      = I2S_BITS_PER_SAMPLE_32BIT;
  cfg.channel_format       = MIC_CHANNEL_FORMAT;
  cfg.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  cfg.intr_alloc_flags     = ESP_INTR_FLAG_LEVEL1;
  cfg.dma_buf_count        = 8;                 // ~256 ms of DMA headroom
  cfg.dma_buf_len          = MIC_BUFFER_LEN;
  cfg.use_apll             = false;
  cfg.tx_desc_auto_clear   = false;
  cfg.fixed_mclk           = 0;

  i2s_pin_config_t pins;
  memset(&pins, 0, sizeof(pins));
  pins.mck_io_num   = I2S_PIN_NO_CHANGE;        // INMP441 needs no MCLK (do not drive GPIO0)
  pins.bck_io_num   = I2S_SCK_PIN;
  pins.ws_io_num    = I2S_WS_PIN;
  pins.data_out_num = I2S_PIN_NO_CHANGE;
  pins.data_in_num  = I2S_SD_PIN;

  if (i2s_driver_install(I2S_PORT, &cfg, 0, NULL) != ESP_OK) return false;
  if (i2s_set_pin(I2S_PORT, &pins) != ESP_OK) {
    i2s_driver_uninstall(I2S_PORT);
    return false;
  }
  return true;
}

// Reads one DMA chunk and accumulates the sum of squares (same scaling as before: >> 14)
static void micPump(uint64_t &sumsq, uint32_t &count) {
  size_t bytes = 0;
  esp_err_t e = i2s_read(I2S_PORT, (void *)s_mic_samples, sizeof(s_mic_samples),
                         &bytes, pdMS_TO_TICKS(50));
  if (e != ESP_OK || bytes == 0) return;
  const size_t n = bytes / sizeof(int32_t);
  for (size_t i = 0; i < n; i++) {
    const int32_t s = s_mic_samples[i] >> 14;
    sumsq += (uint64_t)((int64_t)s * (int64_t)s);
  }
  count += (uint32_t)n;
}

// ---------------------------------------------------------------------
// C4001 radar
// ---------------------------------------------------------------------
static bool initRadar() {
  if (!radar.begin()) return false;
  radar.setSensorMode(RADAR_MODE);
  return true;
}

// ---------------------------------------------------------------------
// Sensor task - owns the mic, radar and DHT22 (no other task touches them)
// Never prints to Serial: results go to s_sens and loop() prints them.
// ---------------------------------------------------------------------
static void sensorTask(void *arg) {
  (void)arg;

  bool mic_ok = false;
  if (ENABLE_MIC) { SENS_STEP(1); mic_ok = initMic(); }
  if (ENABLE_DHT) { SENS_STEP(2); dht.begin(); }
  bool radar_ok = false;
  if (ENABLE_RADAR) { SENS_STEP(3); radar_ok = initRadar(); }

  uint32_t last_radar_try = millis();
  uint32_t last_dht       = millis();   // first DHT read after DHT_PERIOD_MS
  uint32_t last_pub       = millis();
  uint32_t seq            = 0;
  float    temp           = NAN;
  float    hum            = NAN;
  uint64_t sumsq          = 0;
  uint32_t cnt            = 0;

  for (;;) {
    SENS_STEP(4);
    // --- Microphone: blocks until a DMA chunk is ready (~32 ms) ---
    if (mic_ok) {
      SENS_STEP(10);
      micPump(sumsq, cnt);
    } else {
      vTaskDelay(pdMS_TO_TICKS(20));
    }

    const uint32_t now = millis();
    if (now - last_pub < SENSOR_PERIOD_MS) continue;
    last_pub = now;

    // RMS over everything captured since the last snapshot (~100 ms window)
    const float rms = (cnt > 0) ? (float)sqrt((double)sumsq / (double)cnt) : 0.0f;
    sumsq = 0;
    cnt   = 0;

    // --- Radar ---
    uint8_t present = 0;
    float   dist    = 0.0f;
    float   spd     = 0.0f;
    if (radar_ok) {
      SENS_STEP(11);
      present = (radar.getTargetNumber() > 0) ? 1 : 0;
      if (present) {
        SENS_STEP(12);
        dist = radar.getTargetRange();
        SENS_STEP(13);
        spd  = radar.getTargetSpeed();
      }
    } else if (ENABLE_RADAR && now - last_radar_try >= RADAR_RETRY_MS) {
      last_radar_try = now;
      SENS_STEP(14);
      radar_ok = initRadar();
    }

    // --- DHT22 (slow sensor: every 2 s, keep last valid value on failure) ---
    if (ENABLE_DHT && now - last_dht >= DHT_PERIOD_MS) {
      last_dht = now;
      SENS_STEP(15);
      const float t = dht.readTemperature();
      const float h = dht.readHumidity();
      if (!isnan(t)) temp = t;
      if (!isnan(h)) hum  = h;
    }

    // --- Publish snapshot ---
    SENS_STEP(16);
    const int64_t ts = esp_timer_get_time();
    seq++;
    portENTER_CRITICAL(&s_sens_mux);
    s_sens.ts_us    = ts;
    s_sens.mic_rms  = rms;
    s_sens.distance = dist;
    s_sens.speed    = spd;
    s_sens.temp     = temp;
    s_sens.humidity = hum;
    s_sens.presence = present;
    s_sens.mic_ok   = mic_ok ? 1 : 0;
    s_sens.radar_ok = radar_ok ? 1 : 0;
    s_sens.seq      = seq;
    portEXIT_CRITICAL(&s_sens_mux);
  }
}

static void fmtOptFloat(char *buf, size_t cap, float v, int decimals) {
  if (isnan(v)) {
    snprintf(buf, cap, "null");
  } else {
    snprintf(buf, cap, "%.*f", decimals, (double)v);
  }
}

// Called from loop(): prints status changes and the latest snapshot as "#SENS {...}"
static void pumpSensors() {
  MAIN_STEP(8);
  SensorSnapshot s;
  portENTER_CRITICAL(&s_sens_mux);
  s = s_sens;
  portEXIT_CRITICAL(&s_sens_mux);

  if (s.seq == 0 || s.seq == s_sens_last_emitted) return;
  s_sens_last_emitted = s.seq;

  // One-time messages when a sensor changes state
  const int8_t dht_ok = isnan(s.temp) ? 0 : 1;
  if ((int8_t)s.mic_ok != s_prev_mic_ok) {
    s_prev_mic_ok = (int8_t)s.mic_ok;
    Serial.printf("[SENS] microphone %s\n",
                  s.mic_ok ? "ready" :
                  (ENABLE_MIC ? "NOT available (check I2S wiring)" : "disabled"));
  }
  if ((int8_t)s.radar_ok != s_prev_radar_ok) {
    s_prev_radar_ok = (int8_t)s.radar_ok;
    Serial.printf("[SENS] radar %s\n",
                  s.radar_ok ? "ready" :
                  (ENABLE_RADAR ? "not responding (check wiring/power), retrying" : "disabled"));
  }
  if (dht_ok != s_prev_dht_ok) {
    s_prev_dht_ok = dht_ok;
    Serial.printf("[SENS] DHT22 %s\n",
                  dht_ok ? "reading OK" :
                  (ENABLE_DHT ? "no valid reading yet" : "disabled"));
  }

  if (OUTPUT_MODE == OUTPUT_NONE) return;

  char t[16], h[16];
  fmtOptFloat(t, sizeof(t), s.temp, 1);
  fmtOptFloat(h, sizeof(h), s.humidity, 1);

  char line[256];
  const int n = snprintf(
      line, sizeof(line),
      "#SENS {\"timestamp\":%lld,\"seq\":%lu,\"mic_rms\":%.2f,\"presence\":%u,"
      "\"distance\":%.2f,\"speed\":%.2f,\"temp\":%s,\"humidity\":%s,"
      "\"mic_ok\":%u,\"radar_ok\":%u,\"dht_ok\":%d}\n",
      (long long)s.ts_us, (unsigned long)s.seq, (double)s.mic_rms,
      (unsigned)s.presence, (double)s.distance, (double)s.speed, t, h,
      (unsigned)s.mic_ok, (unsigned)s.radar_ok, (int)dht_ok);
  if (n > 0 && (size_t)n < sizeof(line)) {
    Serial.write((const uint8_t *)line, (size_t)n);
  }
}

// =====================================================================
//  Arduino setup / loop
// =====================================================================
void setup() {
  Serial.begin(SERIAL_BAUD);
  delay(3000);  // allow time to open Serial Monitor / USB to enumerate

  // Keep IDF log lines from being interleaved into the "#CSI" data stream
  esp_log_level_set("*", ESP_LOG_ERROR);

  // ---- Report what happened before this boot, THEN reset the breadcrumbs ----
  const esp_reset_reason_t rr = esp_reset_reason();
  if (rtc_magic != STEP_MAGIC || rr == ESP_RST_POWERON) {
    rtc_magic = STEP_MAGIC;
    rtc_step_sensor = 0;
    rtc_step_main = 0;
  }
  Serial.println();
  Serial.printf("[BOOT] reset_reason=%d (1=POWERON 3=SW 4=PANIC 5=INT_WDT 6=TASK_WDT "
                "7=WDT 9=BROWNOUT)  last_step sensor=%u main=%u\n",
                (int)rr, (unsigned)rtc_step_sensor, (unsigned)rtc_step_main);
  rtc_step_sensor = 0;
  rtc_step_main = 0;
  MAIN_STEP(1);

  Serial.println("[RX] ===============================================");
  Serial.println("[RX]  ESP32-S3 Wi-Fi CSI receiver + sensor hub");
  Serial.printf("[RX]  firmware version: %s\n", FIRMWARE_VERSION);
  Serial.printf("[RX]  chip: %s rev %d, %d core(s) @ %u MHz, SDK %s\n",
                ESP.getChipModel(), (int)ESP.getChipRevision(),
                (int)ESP.getChipCores(), (unsigned)ESP.getCpuFreqMHz(),
                ESP.getSdkVersion());
  if (strncmp(ESP.getChipModel(), "ESP32-S3", 8) != 0) {
    Serial.println("[RX]  WARNING: this is not an ESP32-S3 - check Tools > Board");
  }
  Serial.printf("[RX]  diag: quiet=%d mic=%d radar=%d dht=%d\n",
                (int)DIAG_QUIET, (int)ENABLE_MIC, (int)ENABLE_RADAR, (int)ENABLE_DHT);
  Serial.println("[RX] ===============================================");

  MAIN_STEP(2);
  s_csi_queue = xQueueCreate(CSI_QUEUE_LEN, sizeof(CsiPacket));
  if (s_csi_queue == nullptr) {
    Serial.println("[RX] ERROR: could not create CSI queue");
  }

  // Start the sensor hub first: it initialises independently of Wi-Fi and a
  // missing/unplugged sensor can never block the CSI pipeline.
  if (xTaskCreatePinnedToCore(sensorTask, "sensors", SENSOR_TASK_STACK,
                              nullptr, 1, &s_sensor_task, SENSOR_TASK_CORE) == pdPASS) {
    Serial.println("[SENS] sensor task started (mic, radar, DHT22)");
  } else {
    Serial.println("[SENS] ERROR: could not start sensor task");
  }

  // Bring up Wi-Fi. UDP socket and CSI are (re)configured by maintainConnection()
  // once the link is up, so a failed first attempt still recovers in loop().
  MAIN_STEP(3);
  if (!connectToAp()) {
    Serial.println("[RX] will keep retrying in loop()...");
  }
}

void loop() {
  MAIN_STEP(4);
  maintainConnection();   // reconnects, opens UDP, enables CSI, refreshes AP MAC
  MAIN_STEP(5);
  pumpTraffic();
  MAIN_STEP(6);
  drainUdp();

  if (s_csi_queue != nullptr) {
    CsiPacket pkt;
    while (xQueueReceive(s_csi_queue, &pkt, 0) == pdTRUE) {
#if DEBUG_DEQUEUE
      static uint32_t debug_count = 0;
      debug_count++;
      if (debug_count % 50 == 0) {
        Serial.printf("#DBG dequeue count=%u\n", (unsigned)debug_count);
      }
#endif
      MAIN_STEP(7);
      emit_packet(pkt);
      pumpSensors();      // keep #SENS on time even while a CSI backlog drains
    }
  }

  pumpSensors();
  MAIN_STEP(9);
  pumpStatus();
  pumpDiag();
  delay(2);
}