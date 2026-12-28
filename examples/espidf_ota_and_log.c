/**
 * Minimal ESP-IDF (5.x) snippet for esp32-lan-ota:
 *   1. Push remote debug logs to POST /api/log/<device>
 *   2. Pull plain-HTTP LAN firmware from GET /ota/<project>/latest.bin
 *
 * Enable plain HTTP OTA in menuconfig (sdkconfig):
 *   CONFIG_ESP_HTTPS_OTA_ALLOW_HTTP=y
 *
 * Replace YOUR_OTA_HOST with your LAN server IP or hostname.
 */

#include <stdio.h>
#include <string.h>
#include "esp_err.h"
#include "esp_http_client.h"
#include "esp_https_ota.h"
#include "esp_log.h"
#include "esp_system.h"

#define OTA_BASE_URL "http://YOUR_OTA_HOST:8090"
#define OTA_PROJECT  "my-esp32"
#define DEVICE_ID    "esp32-01"

static const char *TAG = "lan_ota";

static void json_escape_copy(char *dst, size_t dst_size, const char *src)
{
    if (!dst || dst_size == 0) {
        return;
    }
    size_t j = 0;
    if (src) {
        for (size_t i = 0; src[i] != '\0' && j + 2 < dst_size; ++i) {
            unsigned char c = (unsigned char)src[i];
            if (c == '"' || c == '\\') {
                dst[j++] = '\\';
                dst[j++] = (char)c;
            } else if (c == '\n') {
                dst[j++] = '\\';
                dst[j++] = 'n';
            } else if (c == '\r') {
                dst[j++] = '\\';
                dst[j++] = 'r';
            } else if (c == '\t') {
                dst[j++] = '\\';
                dst[j++] = 't';
            } else if (c >= 0x20) {
                dst[j++] = (char)c;
            }
        }
    }
    dst[j] = '\0';
}

esp_err_t remote_log_post(const char *level, const char *tag, const char *msg)
{
    char url[160];
    char safe_level[24];
    char safe_tag[48];
    char safe_msg[240];
    char body[384];
    json_escape_copy(safe_level, sizeof(safe_level), level ? level : "INFO");
    json_escape_copy(safe_tag, sizeof(safe_tag), tag ? tag : "");
    json_escape_copy(safe_msg, sizeof(safe_msg), msg ? msg : "");
    snprintf(url, sizeof(url), "%s/api/log/%s", OTA_BASE_URL, DEVICE_ID);
    snprintf(body, sizeof(body),
             "{\"level\":\"%s\",\"tag\":\"%s\",\"msg\":\"%s\"}",
             safe_level, safe_tag, safe_msg);

    esp_http_client_config_t cfg = {
        .url = url,
        .method = HTTP_METHOD_POST,
        .timeout_ms = 3000,
    };
    esp_http_client_handle_t client = esp_http_client_init(&cfg);
    if (!client) {
        return ESP_FAIL;
    }

    esp_http_client_set_header(client, "Content-Type", "application/json");
    esp_http_client_set_post_field(client, body, (int)strlen(body));
    esp_err_t err = esp_http_client_perform(client);
    esp_http_client_cleanup(client);
    return err;
}

esp_err_t perform_lan_ota(void)
{
    char fw_url[192];
    snprintf(fw_url, sizeof(fw_url), "%s/ota/%s/latest.bin", OTA_BASE_URL, OTA_PROJECT);

    remote_log_post("INFO", TAG, "Starting LAN HTTP OTA");

    esp_http_client_config_t http_cfg = {
        .url = fw_url,
        .timeout_ms = 10000,
        .keep_alive_enable = true,
    };
    esp_https_ota_config_t ota_cfg = {
        .http_config = &http_cfg,
    };

    esp_err_t ret = esp_https_ota(&ota_cfg);
    if (ret == ESP_OK) {
        ESP_LOGI(TAG, "OTA succeeded, rebooting...");
        remote_log_post("INFO", TAG, "OTA succeeded, rebooting");
        esp_restart();
    } else {
        ESP_LOGE(TAG, "OTA failed: %s", esp_err_to_name(ret));
        remote_log_post("ERROR", TAG, "OTA failed");
    }
    return ret;
}
