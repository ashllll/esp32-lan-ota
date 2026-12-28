/**
 * Minimal Arduino-ESP32 example for esp32-lan-ota:
 *   1. Push structured/text debug logs to POST /api/log/<device>
 *   2. Check GET /ota/<project>/latest.json and flash over plain HTTP OTA
 *
 * Replace YOUR_WIFI_SSID, YOUR_WIFI_PASSWORD, and YOUR_OTA_HOST before flashing.
 */

#include <WiFi.h>
#include <HTTPClient.h>
#include <HTTPUpdate.h>

static const char* WIFI_SSID     = "YOUR_WIFI_SSID";
static const char* WIFI_PASSWORD = "YOUR_WIFI_PASSWORD";

static const char* OTA_BASE_URL  = "http://YOUR_OTA_HOST:8090";
static const char* OTA_PROJECT   = "my-esp32";
static const char* DEVICE_ID     = "esp32-01";
static const char* FW_VERSION    = "1.0.0";

String jsonEscape(const char* src) {
  String out;
  if (!src) return out;
  for (size_t i = 0; src[i] != '\0'; ++i) {
    char c = src[i];
    if (c == '"' || c == '\\') { out += '\\'; out += c; }
    else if (c == '\n') { out += "\\n"; }
    else if (c == '\r') { out += "\\r"; }
    else if (c == '\t') { out += "\\t"; }
    else if ((unsigned char)c >= 0x20) { out += c; }
  }
  return out;
}

void pushRemoteLog(const char* level, const char* tag, const char* msg) {
  if (WiFi.status() != WL_CONNECTED) return;

  WiFiClient client;
  HTTPClient http;
  String url = String(OTA_BASE_URL) + "/api/log/" + DEVICE_ID;

  if (http.begin(client, url)) {
    http.addHeader("Content-Type", "application/json");
    String body = String("{\"level\":\"") + jsonEscape(level) +
                  "\",\"tag\":\"" + jsonEscape(tag) +
                  "\",\"msg\":\"" + jsonEscape(msg) +
                  "\",\"ver\":\"" + jsonEscape(FW_VERSION) + "\"}";
    http.POST(body);
    http.end();
  }
}

// Extract a top-level string value from latest.json without requiring ArduinoJson
String extractJsonString(const String& json, const char* key) {
  String needle = String("\"") + key + "\"";
  int keyPos = json.indexOf(needle);
  if (keyPos < 0) return "";
  int colon = json.indexOf(':', keyPos + needle.length());
  if (colon < 0) return "";
  int firstQuote = json.indexOf('"', colon + 1);
  if (firstQuote < 0) return "";
  int secondQuote = json.indexOf('"', firstQuote + 1);
  while (secondQuote > 0 && json.charAt(secondQuote - 1) == '\\') {
    secondQuote = json.indexOf('"', secondQuote + 1);
  }
  if (secondQuote < 0) return "";
  return json.substring(firstQuote + 1, secondQuote);
}

void checkAndApplyOta() {
  if (WiFi.status() != WL_CONNECTED) return;

  WiFiClient client;
  HTTPClient http;
  String metaUrl = String(OTA_BASE_URL) + "/ota/" + OTA_PROJECT + "/latest.json";

  if (!http.begin(client, metaUrl)) return;
  int code = http.GET();
  if (code != HTTP_CODE_OK) {
    http.end();
    return;
  }

  String payload = http.getString();
  http.end();

  String remoteVer = extractJsonString(payload, "version");
  String fwUrl     = extractJsonString(payload, "url");
  if (remoteVer.isEmpty() || remoteVer == FW_VERSION) {
    return;
  }

  pushRemoteLog("INFO", "OTA", ("Updating to " + remoteVer).c_str());

  // Fallback to /ota/<project>/latest.bin if url is omitted
  if (fwUrl.isEmpty()) {
    fwUrl = String(OTA_BASE_URL) + "/ota/" + OTA_PROJECT + "/latest.bin";
  }

  WiFiClient otaClient;
  t_httpUpdate_return ret = httpUpdate.update(otaClient, fwUrl);
  if (ret == HTTP_UPDATE_FAILED) {
    String err = "OTA failed: " + httpUpdate.getLastErrorString();
    pushRemoteLog("ERROR", "OTA", err.c_str());
  }
}

void setup() {
  Serial.begin(115200);
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  while (WiFi.status() != WL_CONNECTED) {
    delay(250);
  }

  pushRemoteLog("INFO", "BOOT", "Wi-Fi connected, checking OTA");
  checkAndApplyOta();
}

void loop() {
  delay(60000);
  checkAndApplyOta();
}
