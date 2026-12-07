#include <Arduino.h>
#include <WiFi.h>
#include "esp_wifi.h"
#include <BLEDevice.h>
#include <BLEUtils.h>
#include <BLEScan.h>
#include <BLEAdvertisedDevice.h>
#include <vector>

static BLEUUID ODID_SERVICE_UUID((uint16_t)0xFFFA);
BLEScan* pBLEScan;

const std::vector<uint8_t> wifiChannels = {6, 1, 11, 2, 3, 4, 5, 7, 8, 9, 10, 12, 13};
int currentChannelIdx = 0;
unsigned long lastChannelHop = 0;
unsigned long lastBleScan = 0;

String extractAscii(const uint8_t* start, size_t maxLen);
void decodeODIDMessage(const uint8_t* msg, size_t len, int rssi, String proto, String mac);
void wifiPromiscuousCallback(void* buf, wifi_promiscuous_pkt_type_t type);
void setup();
void loop();
String extractAscii(const uint8_t* start, size_t maxLen) {
  String out = "";
  for (size_t i = 0; i < maxLen; i++) {
    char c = (char)*(start + i);
    if (c == '\0') break;
    if (c < 32 || c > 126 || c == '"' || c == '\\') return "";
    out += c;
  }
  return out;
}

void decodeODIDMessage(const uint8_t* msg, size_t len, int rssi, String proto, String mac) {
  if (!len || (msg[0] & 0x0F) > 2) return;
  const uint8_t msgType = msg[0] >> 4;
  if (msgType == 0xF) {
    if (len < 3 || msg[1] != 25 || msg[2] == 0 || msg[2] > 9 ||
        len != 3u + 25u * msg[2]) return;
    for (size_t offset = 3; offset < len; offset += 25) {
      if ((msg[offset] & 0x0F) > 2 || (msg[offset] >> 4) > 5) return;
    }
    for (size_t offset = 3; offset < len; offset += 25) {
      decodeODIDMessage(msg + offset, 25, rssi, proto, mac);
    }
    return;
  }
  if (len != 25) return;

  switch (msgType) {
    case 0x0: { // Basic ID
      uint8_t idType = (*(msg + 1) >> 4) & 0x0F;
      uint8_t uaType = *(msg + 1) & 0x0F;
      String uasId = extractAscii(msg + 2, 20);
      // Serial and CAA registration IDs are text. Other Basic ID types
      // can contain binary data and require a separate representation.
      if ((idType != 1 && idType != 2) || !uasId.length()) return;
      Serial.printf("{\"type\":\"basic_id\",\"proto\":\"%s\",\"mac\":\"%s\",\"rssi\":%d,\"id_type\":%u,\"ua_type\":%u,\"uas_id\":\"%s\"}\n",
                    proto.c_str(), mac.c_str(), rssi, idType, uaType, uasId.c_str());
      break;
    }
    case 0x1: { // Location / Vector
      uint8_t status = (*(msg + 1) >> 4) & 0x0F;
      uint8_t flags = *(msg + 1) & 0x0F;
      if (status > 4) return;
      uint8_t dirRaw = *(msg + 2);
      uint8_t speedRaw = *(msg + 3);
      int8_t vspeedRaw = (int8_t)*(msg + 4);

      float heading = (flags & 0x02) ? (dirRaw + 180.0f) : (float)dirRaw;
      float speedMs = (flags & 0x01) ? ((speedRaw * 0.75f) + (255 * 0.25f)) : (speedRaw * 0.25f);
      float vspeedMs = vspeedRaw * 0.5f;

      int32_t latRaw = (int32_t)((uint32_t)*(msg + 5) | ((uint32_t)*(msg + 6) << 8) | ((uint32_t)*(msg + 7) << 16) | ((uint32_t)*(msg + 8) << 24));
      int32_t lonRaw = (int32_t)((uint32_t)*(msg + 9) | ((uint32_t)*(msg + 10) << 8) | ((uint32_t)*(msg + 11) << 16) | ((uint32_t)*(msg + 12) << 24));
      uint16_t altGeoRaw = (uint16_t)((uint16_t)*(msg + 15) | ((uint16_t)*(msg + 16) << 8));
      uint16_t heightRaw = (uint16_t)((uint16_t)*(msg + 17) | ((uint16_t)*(msg + 18) << 8));

      double lat = latRaw * 1e-7;
      double lon = lonRaw * 1e-7;
      float altGeo = (altGeoRaw * 0.5f) - 1000.0f;
      float heightAgl = (heightRaw * 0.5f) - 1000.0f;

      const bool position = lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180 &&
                            (latRaw || lonRaw);
      const String latJson = position ? String(lat, 7) : String("null");
      const String lonJson = position ? String(lon, 7) : String("null");
      const String altitude = altGeoRaw ? String(altGeo, 1) : String("null");
      const String height = heightRaw ? String(heightAgl, 1) : String("null");
      const String speed = speedMs <= 254.25f ? String(speedMs, 2) : String("null");
      const String vertical = vspeedMs >= -62 && vspeedMs <= 62 ? String(vspeedMs, 1) : String("null");
      const String direction = dirRaw <= 180 && heading <= 360 ? String(heading, 1) : String("null");
      Serial.printf("{\"type\":\"location\",\"proto\":\"%s\",\"mac\":\"%s\",\"rssi\":%d,\"status\":%u,\"lat\":%s,\"lon\":%s,\"alt_geo\":%s,\"height_agl\":%s,\"height_reference\":\"%s\",\"speed\":%s,\"vspeed\":%s,\"heading\":%s}\n",
                    proto.c_str(), mac.c_str(), rssi, status, latJson.c_str(), lonJson.c_str(),
                    altitude.c_str(), height.c_str(), (flags & 4) ? "ground" : "takeoff",
                    speed.c_str(), vertical.c_str(), direction.c_str());
      break;
    }
    case 0x4: break; // Operator location deliberately ignored.
    case 0x5: { // Operator ID
      String opId = extractAscii(msg + 2, 20);
      if (msg[1] != 0 || !opId.length()) return;
      Serial.printf("{\"type\":\"operator_id\",\"proto\":\"%s\",\"mac\":\"%s\",\"rssi\":%d,\"op_id\":\"%s\"}\n",
                    proto.c_str(), mac.c_str(), rssi, opId.c_str());
      break;
    }
    default:
      break;
  }
}

void wifiPromiscuousCallback(void* buf, wifi_promiscuous_pkt_type_t type) {
  if (type != WIFI_PKT_MGMT || !buf) return;

  wifi_promiscuous_pkt_t* pkt = (wifi_promiscuous_pkt_t*)buf;
  const uint8_t* payload = pkt->payload;
  if (pkt->rx_ctrl.rx_state || pkt->rx_ctrl.sig_len < 40) return;
  const size_t len = pkt->rx_ctrl.sig_len - 4; // Driver includes the FCS.
  int rssi = pkt->rx_ctrl.rssi;
  if (payload[0] != 0x80 || (payload[1] & 0xC7)) return;

  String macStr = "";
  for (int m = 10; m <= 15; m++) {
    uint8_t b = *(payload + m);
    if (b < 0x10) macStr += "0";
    macStr += String(b, HEX);
    if (m < 15) macStr += ":";
  }
  macStr.toUpperCase();

  // Beacon information elements begin after the 24-byte management header
  // and 12-byte beacon fields. Only inspect the declared vendor element.
  for (size_t offset = 36; offset + 2 <= len;) {
    const uint8_t id = payload[offset++];
    const size_t size = payload[offset++];
    if (size > len - offset) return;
    const uint8_t* body = payload + offset;
    if (id == 221 && size >= 8 && body[0] == 0xFA && body[1] == 0x0B &&
        body[2] == 0xBC && body[3] == 0x0D && (body[5] >> 4) == 0xF) {
      decodeODIDMessage(body + 5, size - 5, rssi, "wifi", macStr);
      return;
    }
    offset += size;
  }
}

class MyAdvertisedDeviceCallbacks : public BLEAdvertisedDeviceCallbacks {
  void onResult(BLEAdvertisedDevice advertisedDevice) {
    if (advertisedDevice.haveServiceData() && advertisedDevice.getServiceDataUUID().equals(ODID_SERVICE_UUID)) {
      String data = advertisedDevice.getServiceData();
      const uint8_t* payload = (const uint8_t*)data.c_str();
      size_t len = data.length();
      // The BLE library has already removed the 16-bit service UUID.
      if (len != 27 || payload[0] != 0x0D) return;
      String mac = advertisedDevice.getAddress().toString().c_str();
      mac.toUpperCase();
      decodeODIDMessage(payload + 2, len - 2, advertisedDevice.getRSSI(), "ble", mac);
    }
  }
};

void setup() {
  Serial.begin(115200);
  delay(1000);
  Serial.println("{\"type\":\"status\",\"msg\":\"RemoteID Dual-Mode JSON Receiver Ready\"}");

  WiFi.mode(WIFI_STA);
  WiFi.disconnect();
  delay(100);
  esp_wifi_set_promiscuous(true);
  esp_wifi_set_promiscuous_rx_cb(&wifiPromiscuousCallback);
  esp_wifi_set_channel(6, WIFI_SECOND_CHAN_NONE);

  BLEDevice::init("");
  pBLEScan = BLEDevice::getScan();
  pBLEScan->setAdvertisedDeviceCallbacks(new MyAdvertisedDeviceCallbacks(), true);
  pBLEScan->setActiveScan(false);
  pBLEScan->setInterval(120);
  pBLEScan->setWindow(40); // Keeps 67% radio duty cycle free for Wi-Fi sniffing
}

void loop() {
  uint8_t ch = wifiChannels.at(currentChannelIdx);
  unsigned long dwellTime = (ch == 6) ? 500 : 150;
  if (millis() - lastChannelHop > dwellTime) {
    lastChannelHop = millis();
    currentChannelIdx = (currentChannelIdx + 1) % wifiChannels.size();
    esp_wifi_set_channel(wifiChannels.at(currentChannelIdx), WIFI_SECOND_CHAN_NONE);
  }

  // Trigger brief 1-second BLE scan every 4 seconds so Wi-Fi gets uninterrupted bursts
  if (millis() - lastBleScan > 4000) {
    lastBleScan = millis();
    pBLEScan->start(1, false);
    pBLEScan->clearResults();
  }
}

