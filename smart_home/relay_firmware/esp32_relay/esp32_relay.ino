/*
 * smart-home BLE relay firmware for ESP32
 *
 * Active BLE scanner + GATT relay on request.
 *
 * Every 30 s (NTP-aligned to :00 or :30; multiple relays stagger their offsets):
 *   1. Active BLE scan for 15 s — collects advertisements + scan responses.
 *   2. POST batch to /api/ble-relay — server returns relay_offset + any pending tasks.
 *   3. On GATT cycle (:30 slot): connect to pool monitor, read characteristic, POST.
 *   4. If pair_mode received: advertise as "SmHome-{id}", wait for iPhone to bond.
 *
 * Offline resilience:
 *   - NTP-synced clock (UTC) stamps every scan batch.
 *   - Scanning continues while WiFi is down; those batches, and any the server
 *     doesn't accept, are stored in flash (LittleFS), packed several per
 *     segment file, up to MAX_BUFFER of them. They survive reboots and firmware
 *     updates. Once the server answers again they're sent oldest-first, one
 *     segment per POST, to /api/ble-relay/buffered, a few segments per cycle.
 *   - g_presence_last_seen tracks when each named device was last seen locally.
 *
 * Presence detection:
 *   - Active scanning causes iPhones to respond with their name in SCAN_RSP,
 *     but only after they have bonded with this relay.
 *   - Use `smart-home pair-relay <name> <label>` to trigger bonding.
 *
 * On first boot (or after RESET_CONFIG command on serial): waits for JSON
 * config over serial, stores in NVS, reboots.
 *
 * Provisioned via: smart-home add-relay
 * Build via:       cd relay_firmware && ./build.sh
 * Monitor via:     smart-home relay-log  (on the server)
 *
 * Requires: ArduinoJson >= 7.0, ESP32 Arduino core >= 2.0
 */

#include <Arduino.h>
#include <WiFi.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <BLEDevice.h>
#include <BLEScan.h>
#include <BLEAdvertisedDevice.h>
#include <BLEClient.h>
#include <BLEServer.h>
#include <BLESecurity.h>
#include <Preferences.h>
#include <LittleFS.h>
#include <ArduinoJson.h>
#include <time.h>
#include <esp_system.h>
#include <algorithm>
#include <map>
#include <string>
#include <vector>

// Flash-buffer index types. Defined up here because the Arduino builder
// generates function prototypes before the first function in the file.
struct BufSeg { uint16_t id; uint16_t count; uint16_t bytes; };
struct SegInfo { uint16_t count; uint16_t bytes; uint32_t last_ts; };   // segFilter() result

#define FIRMWARE_VERSION      "1.7.72"
#define FIRMWARE_REV          79
#define BAUD_RATE              115200
#define SCAN_SECONDS           15
#define PROVISION_TIMEOUT_MS   60000UL
#define BOOT_PROBE_MS          3000UL
#define HTTP_TIMEOUT_MS        2000
// Offline buffer, kept in the LittleFS ("spiffs") partition: 896 KB with the
// huge_app scheme. RAM can't hold it: free heap is only ~30 KB with WiFi + BLE
// running. Batches (~600 bytes of JSON each with 4 tracked sensors) are
// appended one per line to segment files of at most SEG_BYTES: ~3 per segment
// instead of every batch taking a flash block of its own. A segment is also the
// unit sent back to the server. Segments are 2 KB rather than a full 4 KB block
// because sending a 4 KB segment took free heap down to ~8 KB (the network
// stack buffers the whole request); the cost is half-empty flash blocks.
// With ~600-byte batches, 3 fit per segment and ~207 segments fit in flash
// (~620 batches). The cap sits below that so, normally, the count is the limit
// and thinning stays even; flash only becomes the limit with bigger batches.
#define MAX_BUFFER             540           // 4.5 h at 30 s; the RAM index costs 4 bytes per batch
#define BUF_DIR                "/seg"
#define LEGACY_BUF_DIR         "/buf"        // rev77 stored one file per batch here
#define SEG_BYTES              2000
#define BUF_MIN_FREE_BYTES     (16 * 1024)   // flash kept free for LittleFS metadata
#define DRAIN_MAX_SEGMENTS     10            // drain POSTs per cycle
#define DRAIN_MAX_MS           6000UL        // and at most this long per cycle

// GATT UUIDs — full 128-bit form matches what Python pool.py uses and avoids
// 16-bit→128-bit expansion mismatches in the Bluedroid BLEUUID comparator.
static const char* YC01_SVC_UUID  = "0000ff00-0000-1000-8000-00805f9b34fb";
static const char* YC01_CHAR_UUID = "0000ff02-0000-1000-8000-00805f9b34fb";

static char g_ssid[64];
static char g_pass[64];
static char g_url[128];
static char g_token[64];
static char g_id[32];

// ── Tracked-device filter (populated from /api/relay-startup on boot) ─────────

static std::vector<std::string> g_tracked_macs;   // lowercase colon-separated
static std::vector<std::string> g_tracked_names;  // exact BLE advertised names

// Returns true if this device should be included in POST payloads.
// When both lists are empty (startup call not yet made / failed), pass everything.
static bool isTracked(const std::string& addr_lower, const String& name) {
    if (g_tracked_macs.empty() && g_tracked_names.empty()) return true;
    for (const auto& m : g_tracked_macs)
        if (m == addr_lower) return true;
    if (name.length() > 0)
        for (const auto& n : g_tracked_names)
            if (name == n.c_str()) return true;
    return false;
}

// ── Advertisement buffer ──────────────────────────────────────────────────────

struct DevInfo {
    String name;
    int8_t rssi;
    esp_ble_addr_type_t addr_type;
    bool has_mfr;
    uint16_t mfr_company;
    String mfr_hex;
    bool has_svc;
    String svc_uuid;
    String svc_hex;
};

static std::map<std::string, DevInfo> g_seen;

// ── Offline resilience state ──────────────────────────────────────────────────

static String g_scan_ts;
static std::map<std::string, String> g_presence_last_seen;
// RAM index of the flash buffer. g_buf_ts holds the epoch time of every stored
// batch, oldest first; g_segs lists the segment files (BUF_DIR/<id>) in the same
// order, so batch i lives in the segment whose running count first exceeds i.
static std::vector<uint32_t> g_buf_ts;
static std::vector<BufSeg>   g_segs;
static bool   g_fs_ok = false;
static String g_buf_error;             // reported to the server in every POST until it clears
static size_t g_max_payload_len = 0;   // largest POST body built since boot (bytes)

// ── Persistent pool monitor state ─────────────────────────────────────────────

static String              g_pool_addr;    // configured address (from server/NVS)
static String              g_pool_label;
static BLEClient*          g_pool_client        = nullptr;
static int                 g_pool_fails         = 0;
static volatile bool       g_pool_seen_in_scan  = false;  // set by AdvCallback, cleared by main task
static unsigned long       g_pool_retry_after_ms = 0;     // millis() after which next connect is allowed
static String              g_pool_status;                  // last outcome, sent in POST for relay-log
static int                 g_relay_offset = 0;             // seconds offset within 30-s period (0–29)
static int                 g_poll_skip_cycles = 1;         // cycles to skip between pool reads when stable
static int                 g_shutoff_skip_remaining = 0;   // countdown when server sends stop
#define POOL_RETRY_INTERVAL_MS 30000UL
#define SHUTOFF_SKIP_TOTAL     2

// ── App watchdog state ────────────────────────────────────────────────────────

static String         g_current_op;
static String         g_pending_crash_reason;
static unsigned long  g_last_post_ok_ms   = 0;  // gate for maybeSendPendingCrash only
static unsigned long  g_last_cycle_start_ms = 0; // watchdog reference: set after each cycle begins
static unsigned long  g_startup_ms         = 0;
#define APP_WDT_MS (2UL * 60UL * 1000UL)

// ── Pair mode state ───────────────────────────────────────────────────────────

static bool   g_pair_mode   = false;  // set by server response; cleared when mode starts
static String g_pair_label;           // label to assign to the newly bonded device
static volatile bool g_bonded = false; // set by security callback on success

// ── Helpers ───────────────────────────────────────────────────────────────────

static String hexEncode(const uint8_t* data, size_t len) {
    String out;
    out.reserve(len * 2);
    char buf[3];
    for (size_t i = 0; i < len; i++) {
        sprintf(buf, "%02x", data[i]);
        out += buf;
    }
    return out;
}

static String getTimestamp() {
    struct tm ti;
    if (!getLocalTime(&ti)) return "";
    char buf[20];
    strftime(buf, sizeof(buf), "%Y-%m-%d %H:%M:%S", &ti);
    return String(buf);
}

// ── BLE advertisement callback ────────────────────────────────────────────────

class AdvCallback : public BLEAdvertisedDeviceCallbacks {
    void onResult(BLEAdvertisedDevice dev) override {
        std::string addr = dev.getAddress().toString().c_str();
        DevInfo info;
        info.name      = dev.haveName() ? dev.getName().c_str() : "";
        info.rssi      = dev.getRSSI();
        info.addr_type = (esp_ble_addr_type_t)dev.getAddressType();
        info.has_mfr   = false;
        info.has_svc   = false;

        if (dev.haveManufacturerData()) {
            String mfr = dev.getManufacturerData();
            if (mfr.length() >= 2) {
                info.has_mfr     = true;
                info.mfr_company = (uint8_t)mfr[0] | ((uint8_t)mfr[1] << 8);
                info.mfr_hex     = hexEncode((const uint8_t*)mfr.c_str() + 2, mfr.length() - 2);
            }
        }
        if (dev.haveServiceData()) {
            info.has_svc = true;
            String uuid  = dev.getServiceDataUUID().toString().c_str();
            uuid.toLowerCase();
            info.svc_uuid = uuid;
            String svc   = dev.getServiceData();
            info.svc_hex = hexEncode((const uint8_t*)svc.c_str(), svc.length());
        }
        g_seen[addr] = info;

        if (info.name.length() && g_scan_ts.length())
            g_presence_last_seen[info.name.c_str()] = g_scan_ts;

        // Signal main task to stop the scan early so we connect immediately.
        // Only when we are allowed to attempt a connection (cooldown expired).
        // Do NOT call BLE APIs here — stop() from a GAP callback causes a panic.
        if (g_pool_addr.length() > 0 &&
            !(g_pool_client && g_pool_client->isConnected()) &&
            millis() >= g_pool_retry_after_ms &&
            (info.name.startsWith("BLE_YC01") || info.name.startsWith("BLE-YC01"))) {
            g_pool_seen_in_scan = true;
        }
    }
};

static AdvCallback g_cb;

// ── Config helpers ────────────────────────────────────────────────────────────

static void loadConfig() {
    Preferences p;
    p.begin("relay", true);
    strlcpy(g_ssid,  p.getString("ssid",  "").c_str(), sizeof(g_ssid));
    strlcpy(g_pass,  p.getString("pass",  "").c_str(), sizeof(g_pass));
    strlcpy(g_url,   p.getString("url",   "").c_str(), sizeof(g_url));
    strlcpy(g_token, p.getString("token", "").c_str(), sizeof(g_token));
    strlcpy(g_id,    p.getString("id", "esp32-relay").c_str(), sizeof(g_id));
    g_relay_offset = p.getInt("relay_offset", 0);
    p.end();
}

static void clearConfig() {
    Preferences p;
    p.begin("relay", false);
    p.clear();
    p.end();
}

static void loadPoolMonitor() {
    Preferences p;
    p.begin("relay", true);
    g_pool_addr        = p.getString("pool_addr",  "");
    g_pool_label       = p.getString("pool_label", "");
    g_poll_skip_cycles = p.getInt("poll_skip",  1);
    p.end();
}

static void savePoolMonitor(const String& addr, const String& label) {
    Preferences p;
    p.begin("relay", false);
    p.putString("pool_addr",  addr);
    p.putString("pool_label", label);
    p.end();
}

static void savePollSkipCycles(int cycles) {
    Preferences p;
    p.begin("relay", false);
    p.putInt("poll_skip", cycles);
    p.end();
}

// ── BLE bonding / pair mode ───────────────────────────────────────────────────

class PairServerCallbacks : public BLEServerCallbacks {
    void onConnect(BLEServer*, esp_ble_gatts_cb_param_t* param) override {
        Serial.println("Pair: device connected — requesting encryption...");
        // Peripheral-initiated security request triggers Just-Works SMP pairing
        // in the connecting central (nRF Connect, iOS, etc.) without needing a
        // protected characteristic to prompt it.
        esp_bd_addr_t bda;
        memcpy(bda, param->connect.remote_bda, sizeof(esp_bd_addr_t));
        esp_ble_set_encryption(bda, ESP_BLE_SEC_ENCRYPT_NO_MITM);
    }
    void onDisconnect(BLEServer*) override {
        Serial.println("Pair: device disconnected.");
    }
};

class PairSecCallbacks : public BLESecurityCallbacks {
    bool     onSecurityRequest()            override { return true; }
    uint32_t onPassKeyRequest()             override { return 0; }
    void     onPassKeyNotify(uint32_t pin)  override { Serial.printf("Pair PIN: %06u\n", pin); }
    bool     onConfirmPIN(uint32_t)         override { return true; }
    bool     onAuthorizationRequest(uint16_t, uint16_t, bool) override { return true; }
    void     onAuthenticationComplete(esp_ble_auth_cmpl_t cmpl) override {
        if (cmpl.success) {
            g_bonded = true;
            Serial.println("Pair: bonding successful!");
        } else {
            Serial.printf("Pair: bonding failed (reason %d)\n", (int)cmpl.fail_reason);
        }
    }
};

static PairServerCallbacks g_pair_srv_cb;
static PairSecCallbacks    g_pair_sec_cb;
static BLEServer*          g_ble_server = nullptr;

// Advertise as "SmHome-{relay_id}" and wait for the user's iPhone to bond.
// After bonding, iOS will respond to our active-scan SCAN_REQ with its name,
// enabling name-based presence detection.
static void pairModeStart(const String& label) {
    g_pair_mode = false;  // consumed
    g_bonded    = false;

    Serial.printf("=== Pair mode: label='%s' ===\n", label.c_str());
    Serial.println("Stopping scanner...");
    BLEDevice::getScan()->stop();
    delay(300);

    // Configure security: bonding, Just Works (no MITM), Secure Connections
    BLESecurity::setAuthenticationMode(true, false, true);
    BLESecurity::setCapability(ESP_IO_CAP_NONE);
    BLESecurity::setInitEncryptionKey(ESP_BLE_ENC_KEY_MASK | ESP_BLE_ID_KEY_MASK);
    BLESecurity::setRespEncryptionKey(ESP_BLE_ENC_KEY_MASK | ESP_BLE_ID_KEY_MASK);
    BLEDevice::setSecurityCallbacks(&g_pair_sec_cb);

    if (!g_ble_server) {
        g_ble_server = BLEDevice::createServer();
        g_ble_server->setCallbacks(&g_pair_srv_cb);
    }

    // Advertise using the device name set at init ("SmHome-{relay_id}").
    // Calling startAdvertising() with no custom data avoids the async race in
    // setAdvertisementData() / setScanResponseData() + start().
    BLEDevice::startAdvertising();

    Serial.printf("Advertising as 'SmHome-%s'\n", g_id);
    Serial.printf("On iPhone: Settings > Bluetooth > tap 'SmHome-%s' to pair\n", g_id);
    Serial.println("Waiting up to 60 seconds...");

    unsigned long deadline = millis() + 60000;
    while (millis() < deadline && !g_bonded) {
        delay(100);
    }

    BLEDevice::getAdvertising()->stop();
    delay(200);

    if (g_bonded) {
        Serial.printf("Pair complete! '%s' will now appear in presence detection.\n",
                      label.c_str());
    } else {
        Serial.println("Pair mode timed out (60 s) — no bonding occurred.");
    }
}

// ── Provisioning mode ─────────────────────────────────────────────────────────

static void provisionMode() {
    Serial.println("SMHOME_RELAY " FIRMWARE_VERSION);
    Serial.println("WAITING_FOR_CONFIG");
    Serial.flush();
    unsigned long deadline = millis() + PROVISION_TIMEOUT_MS;
    while (millis() < deadline) {
        if (!Serial.available()) { delay(50); continue; }
        String line = Serial.readStringUntil('\n');
        line.trim();
        JsonDocument doc;
        if (deserializeJson(doc, line) != DeserializationError::Ok) {
            Serial.println("ERR:BAD_JSON");
            Serial.flush();
            continue;
        }
        Preferences p;
        p.begin("relay", false);
        p.putString("ssid",  doc["ssid"]  | "");
        p.putString("pass",  doc["pass"]  | "");
        p.putString("url",   doc["url"]   | "");
        p.putString("token", doc["token"] | "");
        p.putString("id",    doc["id"]    | "esp32-relay");
        p.end();
        Serial.println("CONFIG_SAVED");
        Serial.flush();
        delay(500);
        ESP.restart();
    }
    Serial.println("ERR:PROVISION_TIMEOUT");
    Serial.flush();
}

// ── WiFi + NTP ────────────────────────────────────────────────────────────────

// SNTP has to be configured once WiFi is up. connectWiFi() does it at boot, but
// a relay that boots during a WiFi outage would otherwise never get the time,
// and without it, batches can't be stamped or buffered.
static bool g_time_configured = false;

static void ensureTimeSync() {
    if (g_time_configured || WiFi.status() != WL_CONNECTED) return;
    configTime(0, 0, "pool.ntp.org", "time.nist.gov");
    g_time_configured = true;
    Serial.println("NTP configured after WiFi came up");
}

static void connectWiFi() {
    String hostname = String("smart-home-relay-") + g_id;
    hostname.replace("_", "-");
    WiFi.setHostname(hostname.c_str());
    WiFi.begin(g_ssid, g_pass);
    Serial.printf("Connecting to WiFi '%s'", g_ssid);
    for (int i = 0; i < 40 && WiFi.status() != WL_CONNECTED; i++) {
        delay(500);
        Serial.print(".");
    }
    if (WiFi.status() != WL_CONNECTED) {
        Serial.println("\nWiFi connect failed — will retry");
        return;
    }

    Serial.printf("\nWiFi OK: %s\n", WiFi.localIP().toString().c_str());
    // Modem sleep lets the coexistence manager interleave WiFi and BLE timeslots.
    WiFi.setSleep(true);
    MDNS.begin(WiFi.getHostname());
    Serial.printf("Server URL: %s\n", g_url);

    // NTP time sync (UTC, no DST offset)
    configTime(0, 0, "pool.ntp.org", "time.nist.gov");
    g_time_configured = true;
    Serial.print("NTP sync");
    struct tm ti;
    int ntpTries = 0;
    while (!getLocalTime(&ti) && ntpTries++ < 20) {
        delay(500);
        Serial.print(".");
    }
    if (getLocalTime(&ti)) {
        char buf[20];
        strftime(buf, sizeof(buf), "%Y-%m-%d %H:%M:%S", &ti);
        Serial.printf("\nNTP OK: %s UTC\n", buf);
    } else {
        Serial.println("\nNTP FAILED — batch timestamps will be omitted");
    }

    // DNS diagnostic
    String host = String(g_url);
    int schemeEnd = host.indexOf("://");
    if (schemeEnd >= 0) host = host.substring(schemeEnd + 3);
    int slashPos = host.indexOf('/');
    if (slashPos >= 0) host = host.substring(0, slashPos);
    int colonPos = host.indexOf(':');
    if (colonPos >= 0) host = host.substring(0, colonPos);
    IPAddress resolved;
    if (WiFi.hostByName(host.c_str(), resolved))
        Serial.printf("DNS OK: %s -> %s\n", host.c_str(), resolved.toString().c_str());
    else
        Serial.printf("DNS FAILED: could not resolve '%s'\n", host.c_str());
}

static void poolDisconnect();  // forward declaration

// ── Startup: fetch tracked-device list from server ───────────────────────────

static void fetchTrackedDevices() {
    if (WiFi.status() != WL_CONNECTED || strlen(g_url) == 0) return;
    HTTPClient http;
    http.begin(String(g_url) + "/api/relay-startup?rev=" + String(FIRMWARE_REV));
    http.addHeader("Authorization", String("Bearer ") + g_token);
    http.setTimeout(10000);
    int code = http.GET();
    if (code == 200) {
        String resp = http.getString();
        JsonDocument doc;
        if (deserializeJson(doc, resp) == DeserializationError::Ok) {
            g_tracked_macs.clear();
            g_tracked_names.clear();
            for (JsonVariant v : doc["tracked_macs"].as<JsonArray>()) {
                std::string mac = v.as<String>().c_str();
                for (char& c : mac) c = tolower((unsigned char)c);
                g_tracked_macs.push_back(mac);
            }
            for (JsonVariant v : doc["tracked_names"].as<JsonArray>())
                g_tracked_names.push_back(v.as<String>().c_str());
            Serial.printf("Startup: tracking %u MACs, %u BLE names\n",
                          (unsigned)g_tracked_macs.size(),
                          (unsigned)g_tracked_names.size());
        }
    } else {
        Serial.printf("Startup: relay-startup returned %d — sending all devices\n", code);
    }
    http.end();
}

// ── Crash reporting ───────────────────────────────────────────────────────────

static void sendCrashReport(const String& reason) {
    if (WiFi.status() != WL_CONNECTED || strlen(g_url) == 0) return;
    JsonDocument doc;
    doc["relay_id"] = g_id;
    doc["reason"]   = reason;
    doc["uptime_s"] = millis() / 1000;
    if (g_current_op.length()) doc["op"] = g_current_op;
    String payload;
    serializeJson(doc, payload);
    HTTPClient http;
    http.begin(String(g_url) + "/api/ble-relay/crash");
    http.addHeader("Content-Type", "application/json");
    http.addHeader("Authorization", String("Bearer ") + g_token);
    http.setTimeout(10000);
    int code = http.POST(payload);
    Serial.printf("Crash report POST -> %d\n", code);
    http.end();
}

static void checkAppWatchdog() {
    // Use cycle-start time so a server outage (failed POSTs, healthy cycles)
    // does not trigger a restart. Only fire when a cycle itself takes too long,
    // which indicates the relay is hung inside a BLE or HTTP operation.
    unsigned long ref = g_last_cycle_start_ms > 0 ? g_last_cycle_start_ms : g_startup_ms;
    if (ref == 0) return;
    unsigned long elapsed = millis() - ref;
    if (elapsed > APP_WDT_MS) {
        String msg = "cycle took " + String(elapsed / 1000) + "s";
        if (g_current_op.length()) msg += "; stuck in: " + g_current_op;
        Serial.println("App watchdog: " + msg);
        // Save to NVS so it's sent after reboot if sendCrashReport fails now
        {
            Preferences p;
            p.begin("relay", false);
            p.putString("crash_reason", msg);
            p.end();
        }
        sendCrashReport(msg);
        delay(3000);
        ESP.restart();
    }
}

static void maybeSendPendingCrash() {
    if (g_pending_crash_reason.length() == 0 || g_last_post_ok_ms == 0) return;
    sendCrashReport(g_pending_crash_reason);
    g_pending_crash_reason = "";
}

// ── HTTP POST to /api/ble-relay ───────────────────────────────────────────────

static bool httpPost(const String& payload, bool parse_gatt) {
    HTTPClient http;
    http.begin(String(g_url) + "/api/ble-relay");
    http.addHeader("Content-Type", "application/json");
    http.addHeader("Authorization", String("Bearer ") + g_token);
    http.setTimeout(HTTP_TIMEOUT_MS);
    int code = http.POST(const_cast<String&>(payload));

    if (code == 200) {
        g_last_post_ok_ms = millis();
        if (parse_gatt) {
            String resp = http.getString();
            JsonDocument rdoc;
            if (deserializeJson(rdoc, resp) == DeserializationError::Ok) {
                // Check for pair mode instruction from server
                if (rdoc["pair_mode"].is<JsonObject>()) {
                    g_pair_label = rdoc["pair_mode"]["label"].as<String>();
                    g_pair_mode  = true;
                    Serial.printf("Pair mode requested for label: '%s'\n",
                                  g_pair_label.c_str());
                }
                // Check for BLE-YC01 assignment change
                if (!rdoc["ble_yc01"].isNull()) {
                    if (rdoc["ble_yc01"]["stop"].as<bool>()) {
                        // Server requests shutoff — skip GATT for SHUTOFF_SKIP_TOTAL cycles so
                        // the device can go offline naturally. Address kept for auto-reconnect.
                        if (g_pool_addr.length() > 0 && g_shutoff_skip_remaining == 0) {
                            Serial.printf("BLE-YC01: shutoff requested — skipping GATT for %d cycles\n",
                                          SHUTOFF_SKIP_TOTAL);
                            poolDisconnect();
                            g_shutoff_skip_remaining = SHUTOFF_SKIP_TOTAL;
                        }
                    } else {
                        bool resuming = rdoc["ble_yc01"]["cancel_shutoff"].as<bool>();
                        if (resuming) {
                            Serial.println("BLE-YC01: cancel shutoff requested by server — reconnecting");
                            g_shutoff_skip_remaining = 0;
                        }
                        String new_addr  = rdoc["ble_yc01"]["address"].as<String>();
                        String new_label = rdoc["ble_yc01"]["label"].as<String>();
                        if (rdoc["ble_yc01"]["poll_skip_cycles"].is<int>()) {
                            int new_skip = rdoc["ble_yc01"]["poll_skip_cycles"].as<int>();
                            if (new_skip != g_poll_skip_cycles) {
                                g_poll_skip_cycles = new_skip;
                                savePollSkipCycles(new_skip);
                                Serial.printf("BLE-YC01: poll rate updated — skip %d cycle(s) (%ds interval)\n",
                                              new_skip, (new_skip + 1) * 30);
                            }
                        }
                        if (new_addr != g_pool_addr) {
                            Serial.printf("BLE-YC01 assigned: %s (%s)\n",
                                          new_label.c_str(), new_addr.c_str());
                            savePoolMonitor(new_addr, new_label);
                            g_pool_addr  = new_addr;
                            g_pool_label = new_label;
                            poolDisconnect();
                        } else if (new_label != g_pool_label) {
                            Serial.printf("BLE-YC01 label updated: %s\n", new_label.c_str());
                            g_pool_label = new_label;
                            savePoolMonitor(g_pool_addr, new_label);
                        }
                    }
                } else if (g_pool_addr.length() > 0) {
                    // Legacy null fallback — kept for compatibility with older server versions
                    Serial.println("BLE-YC01 cleared by server");
                    savePoolMonitor("", "");
                    g_pool_addr  = "";
                    g_pool_label = "";
                    poolDisconnect();
                }
                if (rdoc["relay_offset"].is<int>()) {
                    int new_offset = rdoc["relay_offset"].as<int>();
                    if (new_offset >= 0 && new_offset < 30 && new_offset != g_relay_offset) {
                        g_relay_offset = new_offset;
                        Preferences p;
                        p.begin("relay", false);
                        p.putInt("relay_offset", new_offset);
                        p.end();
                        Serial.printf("Relay offset updated to %ds\n", new_offset);
                    }
                }
                Serial.printf("POST 200 (%d inserted)\n", rdoc["inserted"].as<int>());
            }
        }
        http.end();
        return true;
    }

    const char* reason = (code == -1) ? "connection refused/no route" :
                         (code == -4) ? "not connected" :
                         (code == -11) ? "read timeout" : "error";
    Serial.printf("POST failed: %d (%s) url=%s\n", code, reason, g_url);
    http.end();
    return false;
}

// ── Batch payload builder ─────────────────────────────────────────────────────

static String buildPayload(bool include_presence, bool pool_offline = false,
                            const String& pool_hex = "", int8_t pool_rssi = 0,
                            bool pool_seen = false, bool pool_skip = false,
                            bool buffered = false) {
    JsonDocument doc;
    doc["relay_id"] = g_id;
    doc["rev"] = FIRMWARE_REV;
    if (g_scan_ts.length()) doc["batch_ts"] = g_scan_ts;
    if (buffered) doc["buffered"] = true;
    if (!buffered) doc["buffer_size"] = (int)g_buf_ts.size();

    JsonArray arr = doc["advertisements"].to<JsonArray>();
    for (auto& kv : g_seen) {
        if (!isTracked(kv.first, kv.second.name)) continue;
        JsonObject obj = arr.add<JsonObject>();
        obj["address"] = kv.first.c_str();
        if (kv.second.name.length()) obj["name"] = kv.second.name;
        obj["rssi"] = kv.second.rssi;
        if (kv.second.has_mfr) {
            JsonObject mfr = obj["manufacturer_data"].to<JsonObject>();
            mfr[String(kv.second.mfr_company)] = kv.second.mfr_hex;
        }
        if (kv.second.has_svc) {
            JsonObject svc = obj["service_data"].to<JsonObject>();
            svc[kv.second.svc_uuid] = kv.second.svc_hex;
        }
    }

    if (include_presence && !g_presence_last_seen.empty()) {
        JsonObject pls = doc["presence_last_seen"].to<JsonObject>();
        for (auto& kv : g_presence_last_seen) {
            if (!g_tracked_names.empty()) {
                bool found = false;
                for (const auto& n : g_tracked_names)
                    if (kv.first == n) { found = true; break; }
                if (!found) continue;
            }
            pls[kv.first.c_str()] = kv.second;
        }
    }

    // Memory headroom, used to decide how large MAX_BUFFER can safely be.
    // Left out of buffered entries: they'd be stale, and they cost buffer space.
    if (!buffered) {
        uint32_t buf_bytes = 0;
        for (const auto& s : g_segs) buf_bytes += s.bytes;
        JsonObject mem = doc["mem"].to<JsonObject>();
        mem["free"]        = ESP.getFreeHeap();      // free heap now
        mem["min_free"]    = ESP.getMinFreeHeap();   // lowest free heap since boot
        mem["max_alloc"]   = ESP.getMaxAllocHeap();  // largest single block we could allocate
        mem["buf_bytes"]   = buf_bytes;              // JSON stored in the flash buffer
        mem["max_payload"] = (uint32_t)g_max_payload_len;
        if (g_fs_ok) {
            mem["fs_free"] = (uint32_t)fsFree();
        }
        if (g_buf_error.length()) doc["buf_error"] = g_buf_error;
    }

    if (pool_skip) doc["ble_yc01_skip"] = true;
    if (pool_offline && !pool_skip) doc["ble_yc01_offline"] = true;
    if (pool_offline && pool_seen && !pool_skip) doc["ble_yc01_seen"] = true;
    if (g_pool_status.length() > 0) doc["ble_yc01_status"] = g_pool_status;
    if (pool_hex.length() > 0) {
        JsonObject pr = doc["ble_yc01_reading"].to<JsonObject>();
        pr["address"]    = g_pool_addr;
        pr["label"]      = g_pool_label;
        pr["result_hex"] = pool_hex;
        pr["rssi"]       = pool_rssi;
    }

    String payload;
    serializeJson(doc, payload);
    if (payload.length() > g_max_payload_len) g_max_payload_len = payload.length();
    return payload;
}

// ── Offline buffer (flash) ────────────────────────────────────────────────────

// Parse "YYYY-MM-DD HH:MM:SS" to epoch seconds via mktime (UTC, since the
// relay runs with configTime(0,0,...) so local time == UTC).
static long tsToSecs(const String& ts) {
    if (ts.length() < 19) return 0;
    const char* s = ts.c_str();
    struct tm t = {};
    t.tm_year  = (s[0]-'0')*1000+(s[1]-'0')*100+(s[2]-'0')*10+(s[3]-'0') - 1900;
    t.tm_mon   = (s[5]-'0')*10+(s[6]-'0') - 1;
    t.tm_mday  = (s[8]-'0')*10+(s[9]-'0');
    t.tm_hour  = (s[11]-'0')*10+(s[12]-'0');
    t.tm_min   = (s[14]-'0')*10+(s[15]-'0');
    t.tm_sec   = (s[17]-'0')*10+(s[18]-'0');
    t.tm_isdst = 0;
    return (long)mktime(&t);
}

static String segPath(uint16_t id) {
    return String(BUF_DIR) + "/" + String(id);
}

static void setBufError(const String& msg) {
    g_buf_error = msg;
    Serial.println("Buffer error: " + msg);
}

// LittleFS.usedBytes() walks the whole filesystem, which got slow enough with
// ~100 segments to make each store take most of a second. So usage is cached:
// measured at boot, after a rescan, after each drain cycle and every 16 stores,
// and adjusted by one block whenever a segment file is created or removed.
#define FS_BLOCK 4096
static size_t g_fs_used = 0;

static void fsMeasure() {
    g_fs_used = LittleFS.usedBytes();
}

static size_t fsFree() {
    size_t total = LittleFS.totalBytes();
    return g_fs_used < total ? total - g_fs_used : 0;
}

// Epoch seconds of a stored batch, from its "batch_ts" field; 0 if missing.
static uint32_t lineTs(const String& line) {
    int idx = line.indexOf("\"batch_ts\":\"");
    if (idx < 0 || idx + 12 + 19 > (int)line.length()) return 0;
    return (uint32_t)tsToSecs(line.substring(idx + 12, idx + 12 + 19));
}

// A line is kept if it's a complete batch, newer than after_ts and than the
// line kept before it, and isn't skip_ts (the batch being evicted).
static bool keepLine(const String& line, uint32_t after_ts, uint32_t skip_ts,
                     uint32_t& last, uint32_t& ts) {
    ts = lineTs(line);
    if (!line.startsWith("{") || !line.endsWith("}")) return false;
    if (ts == 0 || ts <= after_ts || ts <= last || ts == skip_ts) return false;
    last = ts;
    return true;
}

// Read segment `id`, keeping the lines keepLine() accepts (a torn last line
// from a power cut fails it). The file is rewritten only when something was
// dropped. Appends kept timestamps to ts_out if given. Returns false if the
// file can't be read or rewritten.
static bool segFilter(uint16_t id, uint32_t after_ts, uint32_t skip_ts,
                      SegInfo& out, std::vector<uint32_t>* ts_out) {
    out = {0, 0, 0};
    File f = LittleFS.open(segPath(id), "r");
    if (!f) return false;
    String data = f.readString();
    f.close();

    // Pass 1: count what survives.
    bool changed = false;
    uint32_t last = 0, ts;
    int pos = 0;
    while (pos < (int)data.length()) {
        int nl = data.indexOf('\n', pos);
        if (nl < 0) { changed = true; break; }           // torn tail
        if (keepLine(data.substring(pos, nl), after_ts, skip_ts, last, ts)) {
            out.count++;
            out.bytes += nl - pos + 1;
            out.last_ts = ts;
            if (ts_out) ts_out->push_back(ts);
        } else {
            changed = true;
        }
        pos = nl + 1;
    }
    if (!changed) return true;

    // Pass 2: write the survivors to a temp file and swap it in.
    if (out.count == 0) { LittleFS.remove(segPath(id)); return true; }
    String tmp = segPath(id) + ".tmp";
    File w = LittleFS.open(tmp, "w");
    if (!w) return false;
    size_t written = 0;
    last = 0;
    pos = 0;
    while (pos < (int)data.length()) {
        int nl = data.indexOf('\n', pos);
        if (nl < 0) break;
        String line = data.substring(pos, nl);
        if (keepLine(line, after_ts, skip_ts, last, ts)) {
            written += w.print(line);
            written += w.print('\n');
        }
        pos = nl + 1;
    }
    w.close();
    if (written != out.bytes) { LittleFS.remove(tmp); return false; }
    LittleFS.remove(segPath(id));
    return LittleFS.rename(tmp, segPath(id));
}

// Rebuild the RAM index from the segment files, repairing torn or out-of-order
// lines. Used at boot, and to recover if the index and flash ever disagree.
static void bufferRescan() {
    g_buf_ts.clear();
    g_segs.clear();
    std::vector<uint16_t> ids;
    File dir = LittleFS.open(BUF_DIR);
    for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
        String name = f.name();
        int slash = name.lastIndexOf('/');
        if (slash >= 0) name = name.substring(slash + 1);
        f.close();
        unsigned long id = strtoul(name.c_str(), nullptr, 10);
        if (name.endsWith(".tmp") || id == 0 || id > 65535)
            LittleFS.remove(String(BUF_DIR) + "/" + name);   // interrupted rewrite or stray file
        else
            ids.push_back((uint16_t)id);
    }
    dir.close();
    std::sort(ids.begin(), ids.end());

    uint32_t last = 0;
    for (uint16_t id : ids) {
        SegInfo s;
        if (!segFilter(id, last, 0, s, &g_buf_ts)) {
            setBufError(String("can't read buffer segment ") + id + " - discarded");
            LittleFS.remove(segPath(id));
            continue;
        }
        if (s.count == 0) continue;
        g_segs.push_back({id, s.count, s.bytes});
        last = s.last_ts;
    }
    fsMeasure();
}

// Mount LittleFS (formatting it on first use) and load what's already stored,
// so batches buffered before a reboot are still sent.
static void bufferInit() {
    if (!LittleFS.begin(true)) {
        setBufError("LittleFS mount failed - offline readings can't be buffered");
        return;
    }
    g_fs_ok = true;

    // rev77's one-file-per-batch layout: drop it (a relay is normally on the
    // bench with an empty buffer when it's reflashed).
    if (LittleFS.exists(LEGACY_BUF_DIR)) {
        int dropped = 0;
        File dir = LittleFS.open(LEGACY_BUF_DIR);
        std::vector<String> names;
        for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
            String name = f.name();
            int slash = name.lastIndexOf('/');
            names.push_back(slash >= 0 ? name.substring(slash + 1) : name);
            f.close();
        }
        dir.close();
        for (const auto& n : names) {
            LittleFS.remove(String(LEGACY_BUF_DIR) + "/" + n);
            dropped++;
        }
        LittleFS.rmdir(LEGACY_BUF_DIR);
        if (dropped) setBufError(String("discarded ") + dropped + " batches stored by older firmware");
    }

    if (!LittleFS.exists(BUF_DIR) && !LittleFS.mkdir(BUF_DIR)) {
        setBufError("can't create " BUF_DIR);
        g_fs_ok = false;
        return;
    }
    g_buf_ts.reserve(MAX_BUFFER);   // one allocation up front, no growth spikes later
    bufferRescan();
    Serial.printf("Buffer: %u batches in %u segments, %u KB of flash free\n",
                  (unsigned)g_buf_ts.size(), (unsigned)g_segs.size(),
                  (unsigned)(fsFree() / 1024));
}

// Drop one batch to make room. Removes the interior batch whose removal leaves
// the smallest gap between its neighbours, so the stored batches stay as evenly
// spread over the outage as possible. The oldest and newest are kept, so the
// buffer always spans the whole outage.
static void bufferEvictOne() {
    size_t n = g_buf_ts.size();
    if (n == 0) return;
    size_t victim = 0;
    uint32_t min_merged = 0;
    if (n >= 3) {
        victim = 1;
        min_merged = UINT32_MAX;
        for (size_t i = 1; i + 1 < n; i++) {
            uint32_t merged = g_buf_ts[i + 1] - g_buf_ts[i - 1];
            if (merged < min_merged) { min_merged = merged; victim = i; }
        }
    }

    size_t base = 0, si = 0;
    while (si < g_segs.size() && base + g_segs[si].count <= victim) base += g_segs[si++].count;
    if (si == g_segs.size()) { bufferRescan(); return; }

    SegInfo s;
    uint32_t after = base > 0 ? g_buf_ts[base - 1] : 0;
    bool ok = segFilter(g_segs[si].id, after, g_buf_ts[victim], s, nullptr);
    if (!ok || s.count != g_segs[si].count - 1) {
        setBufError(String("buffer index out of step with segment ") + g_segs[si].id + " - rescanned");
        bufferRescan();
        return;
    }
    Serial.printf("Buffer full: evicted batch %u of %u (merged gap %us)\n",
                  (unsigned)victim + 1, (unsigned)n, (unsigned)min_merged);
    g_buf_ts.erase(g_buf_ts.begin() + victim);
    if (s.count == 0) {
        g_segs.erase(g_segs.begin() + si);
        g_fs_used = g_fs_used > FS_BLOCK ? g_fs_used - FS_BLOCK : 0;
    } else {
        g_segs[si].count = s.count;
        g_segs[si].bytes = s.bytes;
    }
}

// Index of the first batch in segment si.
static size_t segBase(size_t si) {
    size_t base = 0;
    for (size_t i = 0; i < si; i++) base += g_segs[i].count;
    return base;
}

// Free a flash block without losing data: append a segment to its older
// neighbour when both fit in one block. Order is kept because neighbours are
// consecutive in time. Returns false if no neighbouring pair fits.
static bool bufferCompactOne() {
    for (size_t i = 0; i + 1 < g_segs.size(); i++) {
        if (g_segs[i].bytes + g_segs[i + 1].bytes > SEG_BYTES) continue;
        File src = LittleFS.open(segPath(g_segs[i + 1].id), "r");
        String data = src ? src.readString() : String();
        if (src) src.close();
        if (data.length() != g_segs[i + 1].bytes) {
            setBufError(String("buffer segment ") + g_segs[i + 1].id + " changed size - rescanned");
            bufferRescan();
            return true;                           // state changed; let the caller re-check
        }
        File dst = LittleFS.open(segPath(g_segs[i].id), "a");
        size_t written = dst ? dst.print(data) : 0;
        if (dst) dst.close();
        if (written != data.length()) {
            setBufError(String("flash write failed while compacting segment ") + g_segs[i].id);
            bufferRescan();                        // drops the torn tail and the duplicates it would leave
            return false;
        }
        LittleFS.remove(segPath(g_segs[i + 1].id));
        g_segs[i].count += g_segs[i + 1].count;
        g_segs[i].bytes += g_segs[i + 1].bytes;
        g_segs.erase(g_segs.begin() + i + 1);
        g_fs_used = g_fs_used > FS_BLOCK ? g_fs_used - FS_BLOCK : 0;
        return true;
    }
    return false;
}

// Free a flash block by deleting a whole segment: the interior one whose
// removal leaves the smallest gap in time (the oldest if there are fewer than
// three). Used when flash, not the batch count, is the limit and nothing can
// be compacted; costs a file removal rather than a rewrite.
static void bufferDropSegment() {
    size_t n = g_segs.size();
    if (n == 0) return;
    size_t victim = 0;
    if (n >= 3) {
        uint32_t best = UINT32_MAX;
        size_t base = g_segs[0].count;             // first batch of segment 1
        for (size_t i = 1; i + 1 < n; i++) {
            uint32_t before = g_buf_ts[base - 1];
            uint32_t after  = g_buf_ts[base + g_segs[i].count];
            if (after - before < best) { best = after - before; victim = i; }
            base += g_segs[i].count;
        }
    }
    size_t base = segBase(victim);
    Serial.printf("Flash full: dropped segment %u (%u batches)\n",
                  (unsigned)g_segs[victim].id, (unsigned)g_segs[victim].count);
    LittleFS.remove(segPath(g_segs[victim].id));
    g_buf_ts.erase(g_buf_ts.begin() + base, g_buf_ts.begin() + base + g_segs[victim].count);
    g_segs.erase(g_segs.begin() + victim);
    g_fs_used = g_fs_used > FS_BLOCK ? g_fs_used - FS_BLOCK : 0;
}

static void bufferPush(const String& payload) {
    if (!g_fs_ok) return;                          // g_buf_error already says why
    uint32_t ts = (uint32_t)tsToSecs(g_scan_ts);
    if (ts < 1600000000UL) {                       // clock never synced: the server can't place it
        Serial.println("Buffer: no NTP time yet - batch dropped");
        return;
    }
    if (!g_buf_ts.empty() && ts <= g_buf_ts.back()) {
        Serial.println("Buffer: batch isn't newer than the last stored one - dropped");
        return;
    }

    if (g_buf_ts.size() % 16 == 0) fsMeasure();
    size_t need = payload.length() + 1;            // + newline
    auto newSeg = [&]() { return g_segs.empty() || g_segs.back().bytes + need > SEG_BYTES; };
    // Make room. Over the batch cap: thin evenly, one batch at a time. Short of
    // flash: merge segments if possible, else drop a whole segment, either of
    // which frees a block at once (evicting single batches might free none).
    for (int guard = 0; guard < 16 && !g_buf_ts.empty(); guard++) {
        if (g_buf_ts.size() >= MAX_BUFFER) { bufferEvictOne(); continue; }
        if (fsFree() >= BUF_MIN_FREE_BYTES + need + (newSeg() ? FS_BLOCK : 0)) break;
        if (!bufferCompactOne()) bufferDropSegment();
    }
    if (fsFree() < need + FS_BLOCK) {
        setBufError(String("flash full (") + fsFree() + " bytes free) - batch dropped");
        return;
    }

    bool fresh = newSeg();
    uint16_t id = g_segs.empty() ? 1 : g_segs.back().id + (fresh ? 1 : 0);
    if (id == 0) {                                 // ids exhausted: only after ~65k segments without a drain
        setBufError("buffer segment ids exhausted - batch dropped");
        return;
    }
    File f = LittleFS.open(segPath(id), fresh ? "w" : "a");
    size_t written = 0;
    if (f) {
        written += f.print(payload);
        written += f.print('\n');
        f.close();
    }
    if (written != need) {
        setBufError(String("flash write failed (") + written + "/" + need +
                    " bytes, " + fsFree() + " free)");
        bufferRescan();                            // drops the torn line, keeps the rest
        return;
    }
    if (g_buf_error.startsWith("flash")) g_buf_error = "";

    g_buf_ts.push_back(ts);
    if (fresh) {
        g_segs.push_back({id, 1, (uint16_t)need});
        g_fs_used += FS_BLOCK;
    }
    else { g_segs.back().count++; g_segs.back().bytes += need; }
    Serial.printf("Buffer: %u batches in %u segments\n",
                  (unsigned)g_buf_ts.size(), (unsigned)g_segs.size());
}

// POST the oldest segment to /api/ble-relay/buffered. The file is streamed
// as-is (NDJSON: one batch per line), so the body is never held in RAM; only
// HTTPClient's small send buffer is. The segment is deleted only after a 200.
// Returns false to stop draining this cycle.
static bool drainSegment() {
    BufSeg seg = g_segs.front();
    File f = LittleFS.open(segPath(seg.id), "r");
    if (!f) {
        setBufError(String("buffer segment ") + seg.id + " missing - rescanned");
        bufferRescan();
        return false;
    }
    size_t size = f.size();

    HTTPClient http;
    http.begin(String(g_url) + "/api/ble-relay/buffered");
    http.addHeader("Content-Type", "application/x-ndjson");
    http.addHeader("Authorization", String("Bearer ") + g_token);
    http.setTimeout(HTTP_TIMEOUT_MS * 2);
    int code = http.sendRequest("POST", &f, size);
    f.close();
    if (code != 200) {
        Serial.printf("Drain POST failed: %d (%s)\n", code,
                      code > 0 ? http.getString().c_str() : "no response");
        if (code > 0) setBufError(String("server rejected buffered batches: HTTP ") + code);
        http.end();
        return false;
    }
    http.end();
    if (g_buf_error.startsWith("server rejected")) g_buf_error = "";

    LittleFS.remove(segPath(seg.id));
    g_buf_ts.erase(g_buf_ts.begin(), g_buf_ts.begin() + seg.count);
    g_segs.erase(g_segs.begin());
    g_fs_used = g_fs_used > FS_BLOCK ? g_fs_used - FS_BLOCK : 0;
    return true;
}

// Called after a successful live POST: send a few segments, within a time
// budget so the next scan slot isn't delayed.
static void drainBuffer() {
    if (g_segs.empty()) return;
    unsigned long t0 = millis();
    size_t before = g_buf_ts.size();
    for (int i = 0; i < DRAIN_MAX_SEGMENTS && !g_segs.empty() && millis() - t0 < DRAIN_MAX_MS; i++)
        if (!drainSegment()) break;
    fsMeasure();
    Serial.printf("Drained %u buffered batches in %lums, %u left\n",
                  (unsigned)(before - g_buf_ts.size()), millis() - t0,
                  (unsigned)g_buf_ts.size());
}

// ── Bench-test commands (USB serial, 115200) ────────────────────────────────
//   OFFLINE <seconds>  behave as if WiFi were down: batches go to the flash buffer
//   BUFTEST <count> [pad]  store <count> test batches padded with [pad] bytes
//                      (default 900, ~1 KB batches; 450 is ~600 bytes, like
//                      real ones) and no advertisements
//                      (the server inserts nothing for them) to exercise
//                      packing, eviction and draining without waiting hours

static unsigned long g_sim_offline_until = 0;

static bool simulatedOffline() {
    return g_sim_offline_until != 0 && (long)(g_sim_offline_until - millis()) > 0;
}

static void pollSerialCommands() {
    while (Serial.available()) {
        String cmd = Serial.readStringUntil('\n');
        cmd.trim();
        if (cmd.startsWith("OFFLINE ")) {
            long secs = cmd.substring(8).toInt();
            g_sim_offline_until = secs > 0 ? millis() + secs * 1000UL : 0;
            Serial.printf("OFFLINE: simulating no WiFi for %lds\n", secs);
        } else if (cmd.startsWith("BUFTEST ")) {
            String args = cmd.substring(8);
            args.trim();
            int n = args.toInt();
            int sp = args.indexOf(' ');
            int pad_len = sp > 0 ? args.substring(sp + 1).toInt() : 900;
            if (pad_len < 0 || pad_len > 3800) { Serial.println("BUFTEST: pad must be 0-3800"); continue; }
            time_t now = time(nullptr);
            if (n <= 0 || n > 1000) { Serial.println("BUFTEST: count must be 1-1000"); continue; }
            if (now < 1600000000) { Serial.println("BUFTEST: no NTP time yet"); continue; }
            uint32_t base = (uint32_t)now - (uint32_t)(n + 1) * 30;
            if (!g_buf_ts.empty() && g_buf_ts.back() >= base) {
                Serial.println("BUFTEST: buffer holds newer batches - let it drain first");
                continue;
            }
            String saved_ts = g_scan_ts;
            String pad;
            pad.reserve(pad_len);
            for (int i = 0; i < pad_len; i++) pad += 'x';
            unsigned long t0 = millis();
            for (int i = 0; i < n; i++) {
                time_t ts = base + (time_t)i * 30;
                struct tm tmv;
                gmtime_r(&ts, &tmv);
                char buf[20];
                strftime(buf, sizeof(buf), "%Y-%m-%d %H:%M:%S", &tmv);
                g_scan_ts = buf;
                bufferPush(String("{\"relay_id\":\"") + g_id + "\",\"rev\":" + FIRMWARE_REV +
                           ",\"batch_ts\":\"" + g_scan_ts + "\",\"buffered\":true," +
                           "\"advertisements\":[],\"test_padding\":\"" + pad + "\"}");
                delay(1);   // let other tasks run
            }
            g_scan_ts = saved_ts;
            g_last_cycle_start_ms = millis();   // a deliberate bulk load, not a hung cycle
            Serial.printf("BUFTEST: pushed %d test batches in %lums - %u stored in %u segments, "
                          "%u KB flash free, heap %u (min %u)\n",
                          n, millis() - t0, (unsigned)g_buf_ts.size(), (unsigned)g_segs.size(),
                          (unsigned)(fsFree() / 1024), ESP.getFreeHeap(), ESP.getMinFreeHeap());
        }
    }
}

static void postBatch(bool pool_offline = false, const String& pool_hex = "", int8_t pool_rssi = 0, bool pool_seen = false, bool pool_skip = false) {
    Serial.printf("Scan: %u devices  buffer: %u  fw=%s  rev=%d\n",
                  (unsigned)g_seen.size(), (unsigned)g_buf_ts.size(),
                  FIRMWARE_VERSION, FIRMWARE_REV);

    if (g_seen.empty() && !pool_offline && pool_hex.length() == 0 && !pool_skip) return;

    if (WiFi.status() != WL_CONNECTED || simulatedOffline()) {
        bufferPush(buildPayload(false, pool_offline, pool_hex, pool_rssi, pool_seen, pool_skip, true));
        return;
    }
    if (!httpPost(buildPayload(true, pool_offline, pool_hex, pool_rssi, pool_seen, pool_skip), true)) {
        bufferPush(buildPayload(false, pool_offline, pool_hex, pool_rssi, pool_seen, pool_skip, true));
    } else {
        drainBuffer();
    }
}

// ── Persistent pool monitor ───────────────────────────────────────────────────

static void poolDisconnect() {
    if (!g_pool_client) return;
    if (g_pool_client->isConnected()) {
        g_pool_client->disconnect();
        delay(300);
    }
    // Delete the client so the next connect always gets a fresh BLEClient with no
    // stale m_haveServices/m_servicesMap state. After a disconnect, m_haveServices
    // stays true, causing the next getServices() call to return cached characteristic
    // objects whose semaphores are in an undefined state — making readValue() hang.
    delete g_pool_client;
    g_pool_client = nullptr;
}

static void resetBLEStack() {
    // After a connect timeout the BLE controller stays in connection-initiation
    // mode and can no longer scan. Deinit + reinit restores a clean state.
    // We abandon g_pool_client without deleting: after deinit the GATT resources
    // are released by the stack, and calling the destructor on a dead interface
    // could crash.
    Serial.println("BLE-YC01:resetting BLE stack after connect timeout");
    g_pool_client = nullptr;
    String ble_name = String("SmHome-") + g_id;
    BLEDevice::deinit();
    delay(500);
    BLEDevice::init(ble_name.c_str());
    Serial.println("BLE-YC01:BLE stack reset complete");
}

// Sleep until the next 30-second clock boundary for this relay's assigned offset.
// Returns true when the fire time falls in the [30–59] range of the minute —
// that is the GATT cycle where we attempt the pool monitor connection.
// Falls back to a 3-second delay if NTP hasn't synced yet.
static bool sleepUntilNextSlot() {
    time_t now;
    time(&now);
    if (now < 1000000000L) {
        // NTP not ready — short fixed delay, no GATT
        delay(3000);
        return false;
    }
    int pos        = (int)(now % 30);
    int sleep_secs = ((g_relay_offset - pos) + 30) % 30;
    time_t fire_at = now + (time_t)sleep_secs;
    bool is_gatt   = (fire_at % 60) >= 30;
    Serial.printf("Slot: +%ds  offset=%d  gatt=%s  fire@%lld\n",
                  sleep_secs, g_relay_offset, is_gatt ? "yes" : "no", (long long)fire_at);
    if (sleep_secs > 0) delay((uint32_t)sleep_secs * 1000);
    return is_gatt;
}

static void doPoolMonitorCycle() {
    // Sleep at the START of each cycle so the POST lands on a clock boundary.
    sleepUntilNextSlot();

    // do_gatt is determined after the scan based on whether the device was seen.
    // s_pool_last_read_ok drives pool_skip: suppresses offline events when the pool
    // was recently readable but just isn't visible in the current scan.
    // s_pool_skip_counter counts down g_poll_skip_cycles skips between GATT reads.
    static bool s_pool_last_read_ok  = false;
    static int  s_pool_skip_counter  = 0;

    pollSerialCommands();
    checkAppWatchdog();
    g_last_cycle_start_ms = millis();  // watchdog measures from here to next cycle start
    g_pool_status = "";  // clear each cycle so stale statuses don't persist
    // -1 is a one-cycle sentinel meaning "just finished shutoff skip" — prevents the same-cycle
    // httpPost response from immediately restarting the countdown.
    if (g_shutoff_skip_remaining < 0) g_shutoff_skip_remaining = 0;

    static int s_pool_wifi_fails = 0;
    if (WiFi.status() != WL_CONNECTED) {
        s_pool_wifi_fails++;
        if (s_pool_wifi_fails % 4 == 0) {
            Serial.printf("BLE-YC01:WiFi lost (%d failures) — full reconnect\n", s_pool_wifi_fails);
            WiFi.disconnect();
            delay(1000);
            WiFi.begin(g_ssid, g_pass);
        } else {
            Serial.println("BLE-YC01:WiFi lost — reconnecting...");
            WiFi.reconnect();
        }
        // Keep scanning: this cycle's batch goes to the flash buffer.
    } else {
        s_pool_wifi_fails = 0;
        ensureTimeSync();
    }

    // ── Step 1: BLE scan ──────────────────────────────────────────────────────
    // Scan first so we know the YC01's current address/type before connecting.
    // The v3.3.x library auto-stops the scanner before any connect attempt, so
    // there is no SCAN_REQ interference when we connect right after the scan.
    g_seen.clear();
    BLEScan* scan = BLEDevice::getScan();
    scan->setAdvertisedDeviceCallbacks(&g_cb, false);
    scan->setActiveScan(true);
    scan->setInterval(160);
    scan->setWindow(80);
    g_current_op = "ble-scan";

    // Always run the full scan so iPhones get the complete active-scan window to
    // respond with their name in a scan response. The YC01 continuously advertises
    // so it will still be present after the scan; no need to cut short for it.
    g_pool_seen_in_scan = false;
    scan->start(SCAN_SECONDS, nullptr, false);
    unsigned long scan_deadline = millis() + (uint32_t)SCAN_SECONDS * 1000UL;
    while (millis() < scan_deadline) {
        if (!scan->isScanning()) break;
        delay(20);
    }
    if (scan->isScanning()) scan->stop();
    scan->clearResults();
    g_scan_ts = getTimestamp();  // stamp after scan so batch_ts reflects POST time

    // ── Step 2: Pool monitor connect + read ───────────────────────────────────
    // Mirror the Python _yc01_persistent_loop approach: find the device by name
    // in the scan just completed, then connect immediately while it is still
    // actively advertising. Handles RPA rotation (address changes, name doesn't).
    String pool_hex;
    int8_t pool_rssi = 0;
    bool pool_offline = true;
    bool pool_seen_now = false;
    bool do_gatt = false;  // set inside pool block; used by pool_skip below
    bool is_shutoff_skip = false;
    // Capture skip state before the read so pool_skip reflects this cycle,
    // not the counter value written for the NEXT cycle after a successful read.
    bool was_skip_cycle = (s_pool_skip_counter > 0) && (g_pool_addr.length() > 0);

    if (g_pool_addr.length() > 0) {
        // Find YC01 by name first; fall back to configured address.
        // Always do this — even on skipped cycles — so pool_seen_now is accurate.
        String cur_addr;
        uint8_t cur_type = BLE_ADDR_TYPE_PUBLIC;
        for (auto& kv : g_seen) {
            const DevInfo& di = kv.second;
            if (di.name.startsWith("BLE_YC01") || di.name.startsWith("BLE-YC01")) {
                cur_addr = String(kv.first.c_str());
                cur_type = (uint8_t)di.addr_type;
                Serial.printf("BLE-YC01:found '%s' at %s type=%d\n",
                              di.name.c_str(), cur_addr.c_str(), cur_type);
                break;
            }
        }
        if (cur_addr.length() == 0) {
            String addr_lc = g_pool_addr;
            addr_lc.toLowerCase();
            auto it = g_seen.find(addr_lc.c_str());
            if (it != g_seen.end()) {
                cur_addr = String(it->first.c_str());
                cur_type = (uint8_t)it->second.addr_type;
                Serial.printf("BLE-YC01:found by addr %s type=%d\n",
                              cur_addr.c_str(), cur_type);
            }
        }
        pool_seen_now = (cur_addr.length() > 0);

        // After a successful read, count down g_poll_skip_cycles cycles before
        // attempting another GATT read. Counter is cleared on any failure so we
        // retry immediately rather than waiting out the configured interval.
        do_gatt = pool_seen_now && (s_pool_skip_counter == 0);
        if (s_pool_skip_counter > 0) {
            Serial.printf("BLE-YC01:skip cycle (%d remaining)\n", s_pool_skip_counter);
            s_pool_skip_counter--;
        }
        // Shutoff skip: suppress GATT for SHUTOFF_SKIP_TOTAL cycles after stop command.
        if (g_shutoff_skip_remaining > 0) {
            int current = SHUTOFF_SKIP_TOTAL - g_shutoff_skip_remaining + 1;
            char sbuf[40];
            snprintf(sbuf, sizeof(sbuf), "shutoff-skip-%d-of-%d", current, SHUTOFF_SKIP_TOTAL);
            g_pool_status = sbuf;
            Serial.printf("BLE-YC01: %s\n", sbuf);
            g_shutoff_skip_remaining--;
            // Use -1 sentinel after last skip so the same-cycle httpPost response
            // (which may still say "stop") cannot immediately restart the countdown.
            if (g_shutoff_skip_remaining == 0) {
                g_shutoff_skip_remaining = -1;
                g_pool_addr = "";   // clear address so the relay stops reporting offline
                                    // and the server's repeated stop commands are ignored
            }
            do_gatt = false;
            is_shutoff_skip = true;
        }
        if (do_gatt) {
            if (!g_pool_client) {
                g_pool_client = BLEDevice::createClient();
                g_pool_client->setMTU(23);
            }

            // Connect if not already connected, device seen, and cooldown expired.
            if (!g_pool_client->isConnected() && pool_seen_now &&
                millis() >= g_pool_retry_after_ms) {
                g_current_op = "pool-connect";
                unsigned long connect_start = millis();
                Serial.printf("BLE-YC01:connecting to %s (%s) type=%d...\n",
                              g_pool_label.c_str(), cur_addr.c_str(), cur_type);
                bool ok = g_pool_client->connect(
                    BLEAddress(cur_addr.c_str(), cur_type),
                    cur_type,
                    8000  // 8 s — fits within the 30 s cycle slot
                );
                unsigned long connect_ms = millis() - connect_start;
                if (!ok) {
                    g_pool_fails++;
                    g_pool_retry_after_ms = millis() + POOL_RETRY_INTERVAL_MS;
                    g_pool_status = connect_ms < 2000 ? "connect_fail_fast" : "connect_timeout";
                    s_pool_last_read_ok = false;
                    s_pool_skip_counter = 0;
                    Serial.printf("BLE-YC01:connect failed in %lums (fail #%d) [%s], retry in %lus\n",
                                  connect_ms, g_pool_fails, g_pool_status.c_str(),
                                  POOL_RETRY_INTERVAL_MS / 1000UL);
                    if (connect_ms >= 2000) {
                        // Any real timeout leaves the BLE controller stuck in connection-initiation
                        // mode and unable to scan. Reset the stack to recover.
                        // BLEDevice::deinit() can briefly disrupt WiFi coexistence; reconnect if needed.
                        resetBLEStack();
                        if (WiFi.status() != WL_CONNECTED) {
                            Serial.println("BLE-YC01:WiFi dropped after BLE reset — reconnecting");
                            WiFi.reconnect();
                            delay(3000);
                        }
                    } else {
                        poolDisconnect();
                    }
                } else {
                    g_pool_fails = 0;
                    g_pool_retry_after_ms = 0;
                    g_pool_status = "";
                    Serial.printf("BLE-YC01:connected to %s in %lums\n",
                                  g_pool_label.c_str(), connect_ms);
                }
            }

            // Read GATT if connected.
            if (g_pool_client && g_pool_client->isConnected()) {
                // getServices() triggers GATT service discovery and returns the populated map.
                // We iterate all services manually because Bluedroid's UUID comparator fails to
                // match both 16-bit and 128-bit forms reliably — mirrors Python's read_gatt_char
                // which finds the characteristic regardless of service UUID.
                BLERemoteCharacteristic* chr = nullptr;
                String svc_uuids;
                std::map<std::string, BLERemoteService*>* pSvcs = g_pool_client->getServices();
                if (pSvcs) {
                    for (auto& kv : *pSvcs) {
                        svc_uuids += String(kv.first.c_str()) + " ";
                        // Try 128-bit form first, then 16-bit — Bluedroid may store either.
                        BLERemoteCharacteristic* c = kv.second->getCharacteristic(BLEUUID(YC01_CHAR_UUID));
                        if (c && c->canRead()) { chr = c; break; }
                        c = kv.second->getCharacteristic(BLEUUID((uint16_t)0xFF02));
                        if (c && c->canRead()) { chr = c; break; }
                    }
                }
                Serial.printf("BLE-YC01:services found: [%s]\n", svc_uuids.c_str());

                if (chr) {
                    g_current_op = "pool-read";
                    String val = chr->readValue();
                    if (val.length() > 0) {
                        pool_hex  = hexEncode((const uint8_t*)val.c_str(), val.length());
                        pool_rssi = g_pool_client->getRssi();
                        pool_offline = false;
                        g_pool_fails = 0;
                        g_pool_status = "";
                        s_pool_last_read_ok = true;
                        s_pool_skip_counter = g_poll_skip_cycles;
                        Serial.printf("BLE-YC01:read %u bytes\n", (unsigned)val.length());
                        // Disconnect immediately after reading — mirrors Python's connect-read-disconnect
                        // pattern. Keeping the connection open risks hanging on the next readValue()
                        // or getServices() call if the YC01 goes out of range before we reconnect.
                        poolDisconnect();
                    } else {
                        g_pool_status = "empty_read";
                        s_pool_last_read_ok = false;
                        s_pool_skip_counter = 0;
                        Serial.println("BLE-YC01:empty GATT read");
                        poolDisconnect();
                        g_pool_fails++;
                        // Connection was healthy — no cooldown needed, retry next cycle.
                        g_pool_retry_after_ms = 0;
                    }
                } else {
                    g_pool_status = String("no_char svcs:") + (pSvcs ? String(pSvcs->size()) : "null");
                    s_pool_last_read_ok = false;
                    s_pool_skip_counter = 0;
                    Serial.printf("BLE-YC01:characteristic not found across %s\n", svc_uuids.c_str());
                    poolDisconnect();
                    g_pool_fails++;
                    // Connection was healthy — no cooldown needed, retry next cycle.
                    g_pool_retry_after_ms = 0;
                }
            }
        }
    }

    // If the cycle was a do_gatt attempt but pool is still offline with no status,
    // we were in the retry cooldown and skipped the connect entirely.
    if (do_gatt && pool_offline && pool_seen_now && g_pool_status.length() == 0) {
        unsigned long remaining_s = g_pool_retry_after_ms > millis()
            ? (g_pool_retry_after_ms - millis()) / 1000 : 0;
        g_pool_status = remaining_s > 0
            ? String("cooldown ") + remaining_s + "s" : "cooldown";
    }

    // ── Step 3: Single POST with pool + sensor data ────────────────────────────
    g_current_op = "http-post";
    // pool_skip: this cycle was an intentional wait between reads.
    // was_skip_cycle was captured before any read so a successful read this
    // cycle doesn't cause its own POST to be tagged as a skip.
    // Shutoff skips are tagged as pool_skip (not offline) so the server's
    // online/offline event logic is not triggered — only real absence does that.
    bool pool_skip = was_skip_cycle || is_shutoff_skip;
    bool pool_seen = !is_shutoff_skip && pool_offline && pool_seen_now;
    bool report_offline = pool_offline && !is_shutoff_skip;
    postBatch(report_offline, pool_hex, pool_rssi, pool_seen, pool_skip);
    g_current_op = "";
    maybeSendPendingCrash();
}

// ── Arduino entry points ──────────────────────────────────────────────────────

void setup() {
    Serial.begin(BAUD_RATE);
    delay(500);

    unsigned long probe_end = millis() + BOOT_PROBE_MS;
    while (millis() < probe_end) {
        if (Serial.available()) {
            String cmd = Serial.readStringUntil('\n');
            cmd.trim();
            if (cmd == "RESET_CONFIG") {
                clearConfig();
                Serial.println("CONFIG_CLEARED");
                Serial.flush();
                break;
            }
        }
        delay(50);
    }

    loadConfig();
    if (strlen(g_ssid) == 0) {
        provisionMode();
        while (true) delay(1000);
    }

    bufferInit();

    loadPoolMonitor();
    if (g_pool_addr.length() > 0) {
        Serial.printf("BLE-YC01 mode active: %s (%s)\n",
                      g_pool_label.c_str(), g_pool_addr.c_str());
    }

    connectWiFi();
    fetchTrackedDevices();
    g_startup_ms = millis();
    {
        // Check NVS for crash reason saved by app watchdog on previous boot
        Preferences p;
        p.begin("relay", true);
        String saved = p.getString("crash_reason", "");
        p.end();
        if (saved.length() > 0) {
            g_pending_crash_reason = saved;
            Preferences p2;
            p2.begin("relay", false);
            p2.remove("crash_reason");
            p2.end();
            Serial.println("Pending crash report (from NVS): " + saved);
        }

        // Check hardware reset reason (only set if no NVS reason already loaded)
        if (g_pending_crash_reason.length() == 0) {
            esp_reset_reason_t rst = esp_reset_reason();
            const char* rst_str = nullptr;
            if      (rst == ESP_RST_PANIC)    rst_str = "panic/exception";
            else if (rst == ESP_RST_INT_WDT)  rst_str = "interrupt watchdog";
            else if (rst == ESP_RST_TASK_WDT) rst_str = "task watchdog";
            else if (rst == ESP_RST_WDT)      rst_str = "other watchdog";
            else if (rst == ESP_RST_BROWNOUT) rst_str = "brownout";
            if (rst_str) {
                g_pending_crash_reason = String("hard reset: ") + rst_str;
                Serial.println("Crash detected: " + g_pending_crash_reason);
            }
        }
    }
    String ble_name = String("SmHome-") + g_id;
    BLEDevice::init(ble_name.c_str());
    Serial.printf("BLE relay ready  id=%s  ble=%s  fw=%s  rev=%d\n",
                  g_id, ble_name.c_str(), FIRMWARE_VERSION, FIRMWARE_REV);
}

void loop() {
    // If assigned as a pool monitor node, run the persistent GATT loop exclusively.
    if (g_pool_addr.length() > 0) {
        doPoolMonitorCycle();
        return;
    }

    // Sleep until this relay's assigned clock-aligned slot (offset within 30 s).
    // The return value indicates the GATT cycle (fire_at % 60 >= 30) — unused
    // in the non-pool-monitor path since there is no GATT work here.
    sleepUntilNextSlot();

    pollSerialCommands();
    checkAppWatchdog();
    g_last_cycle_start_ms = millis();

    static int s_wifi_fail_count = 0;
    if (WiFi.status() != WL_CONNECTED) {
        s_wifi_fail_count++;
        if (s_wifi_fail_count % 4 == 0) {
            Serial.printf("WiFi lost (%d failures) — full reconnect\n", s_wifi_fail_count);
            WiFi.disconnect();
            delay(1000);
            WiFi.begin(g_ssid, g_pass);
        } else {
            Serial.println("WiFi lost — reconnecting...");
            WiFi.reconnect();
        }
        // Keep scanning: this cycle's batch goes to the flash buffer.
    } else {
        s_wifi_fail_count = 0;
        ensureTimeSync();
    }

    g_current_op = "ble-scan";
    g_seen.clear();

    BLEScan* scan = BLEDevice::getScan();
    scan->setAdvertisedDeviceCallbacks(&g_cb, false);
    scan->setActiveScan(true);   // needed to receive scan responses where iPhone advertises its name
    scan->setInterval(160);  // 100 ms — gives WiFi regular radio gaps
    scan->setWindow(80);     // 50 ms active per interval (50% duty cycle)
    scan->start(SCAN_SECONDS, false);
    scan->clearResults();
    g_scan_ts = getTimestamp();  // stamp after scan so batch_ts reflects POST time

    g_current_op = "http-post";
    postBatch();
    g_current_op = "";
    maybeSendPendingCrash();

    if (g_pair_mode)
        pairModeStart(g_pair_label);
}

