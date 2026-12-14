#include <inttypes.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

#include "esp_event.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

#define UDP_PORT 5000
#define PROTOCOL_VERSION 1
#define CSI_BYTES 128
#define LINK_READY BIT0
#define LEGACY_WIFI (WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G)

_Static_assert(sizeof(CONFIG_WISPY_SSID) > 1 && sizeof(CONFIG_WISPY_SSID) <= 33,
               "WiSpy SSID must contain 1 to 32 bytes");
_Static_assert(sizeof(CONFIG_WISPY_PASSWORD) >= 9 && sizeof(CONFIG_WISPY_PASSWORD) <= 64,
               "WiSpy link password must contain 8 to 63 bytes");

static uint8_t own_mac[6];

static void hello(const char *role, bool ready)
{
    printf("WISPY {\"type\":\"hello\",\"version\":%d,\"role\":\"%s\","
           "\"mac\":\"" MACSTR "\",\"linked\":%s,\"channel\":%d}\n",
           PROTOCOL_VERSION, role, MAC2STR(own_mac), ready ? "true" : "false", CONFIG_WISPY_CHANNEL);
}

#ifdef WISPY_RECEIVER

typedef struct {
    uint64_t device_us;
    uint32_t timestamp;
    uint32_t sequence;
    int8_t rssi;
    uint8_t channel;
    bool first_word_invalid;
    uint8_t peer[6];
    int8_t iq[CSI_BYTES];
} csi_packet_t;

static QueueHandle_t packets;
static portMUX_TYPE peer_lock = portMUX_INITIALIZER_UNLOCKED;
static uint8_t peer_mac[6];
static bool peer_connected;
static uint32_t sequence;

static void ap_event(void *arg, esp_event_base_t base, int32_t event, void *data)
{
    portENTER_CRITICAL(&peer_lock);
    if (event == WIFI_EVENT_AP_STACONNECTED) {
        const wifi_event_ap_staconnected_t *station = data;
        memcpy(peer_mac, station->mac, sizeof(peer_mac));
        peer_connected = true;
    } else {
        const wifi_event_ap_stadisconnected_t *station = data;
        if (memcmp(peer_mac, station->mac, sizeof(peer_mac)) == 0) {
            peer_connected = false;
        }
    }
    portEXIT_CRITICAL(&peer_lock);
}

static void receive_csi(void *arg, wifi_csi_info_t *info)
{
    if (info == NULL || info->buf == NULL || info->len != CSI_BYTES) {
        return;
    }
    portENTER_CRITICAL(&peer_lock);
    bool from_peer = peer_connected && memcmp(peer_mac, info->mac, sizeof(peer_mac)) == 0;
    portEXIT_CRITICAL(&peer_lock);
    if (!from_peer) {
        return;
    }

    csi_packet_t packet = {
        .device_us = esp_timer_get_time(),
        .timestamp = info->rx_ctrl.timestamp,
        .sequence = ++sequence,
        .rssi = info->rx_ctrl.rssi,
        .channel = info->rx_ctrl.channel,
        .first_word_invalid = info->first_word_invalid,
    };
    memcpy(packet.peer, info->mac, sizeof(packet.peer));
    memcpy(packet.iq, info->buf, sizeof(packet.iq));
    xQueueSend(packets, &packet, 0);
}

static void udp_sink(void *arg)
{
    int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons(UDP_PORT)};
    if (sock < 0 || bind(sock, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        puts("WiSpy could not bind the receiver UDP socket");
        if (sock >= 0) {
            close(sock);
        }
        vTaskDelete(NULL);
        return;
    }
    uint8_t payload[128];
    while (true) {
        if (recv(sock, payload, sizeof(payload), 0) < 0) {
            vTaskDelay(pdMS_TO_TICKS(50));
        }
    }
}

static void emit_packet(const csi_packet_t *packet)
{
    char line[960];
    size_t used = snprintf(line, sizeof(line),
        "WISPY {\"type\":\"csi\",\"version\":%d,\"receiver\":\"" MACSTR "\","
        "\"peer\":\"" MACSTR "\",\"seq\":%" PRIu32 ",\"device_us\":%" PRIu64 ","
        "\"timestamp\":%" PRIu32 ",\"rssi\":%d,\"channel\":%u,\"first_word_invalid\":%s,\"iq\":[",
        PROTOCOL_VERSION, MAC2STR(own_mac), MAC2STR(packet->peer), packet->sequence,
        packet->device_us, packet->timestamp, packet->rssi, packet->channel,
        packet->first_word_invalid ? "true" : "false");
    for (size_t index = 0; index < sizeof(packet->iq); ++index) {
        used += snprintf(line + used, sizeof(line) - used, "%s%d", index ? "," : "", packet->iq[index]);
    }
    snprintf(line + used, sizeof(line) - used, "]}");
    puts(line);
}

static void run_radio(void)
{
    packets = xQueueCreate(48, sizeof(csi_packet_t));
    ESP_ERROR_CHECK(packets ? ESP_OK : ESP_ERR_NO_MEM);
    esp_netif_t *netif = esp_netif_create_default_wifi_ap();
    ESP_ERROR_CHECK(netif ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_AP_STACONNECTED, ap_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_AP_STADISCONNECTED, ap_event, NULL));

    wifi_config_t config = {.ap = {
        .ssid = CONFIG_WISPY_SSID, .ssid_len = sizeof(CONFIG_WISPY_SSID) - 1,
        .password = CONFIG_WISPY_PASSWORD, .channel = CONFIG_WISPY_CHANNEL,
        .authmode = WIFI_AUTH_WPA2_PSK, .max_connection = 1,
    }};
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_AP));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_AP, &config));
    ESP_ERROR_CHECK(esp_wifi_set_protocol(WIFI_IF_AP, LEGACY_WIFI));
    ESP_ERROR_CHECK(esp_wifi_get_mac(WIFI_IF_AP, own_mac));
    ESP_ERROR_CHECK(esp_wifi_start());

    wifi_csi_config_t csi = {.lltf_en = true};
    ESP_ERROR_CHECK(esp_wifi_set_csi_config(&csi));
    ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(receive_csi, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_csi(true));
    BaseType_t created = xTaskCreate(udp_sink, "wispy_udp", 3072, NULL, 4, NULL);
    ESP_ERROR_CHECK(created == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);

    int64_t last_hello = -2000000;
    csi_packet_t packet;
    while (true) {
        int64_t now = esp_timer_get_time();
        if (now - last_hello >= 2000000) {
            portENTER_CRITICAL(&peer_lock);
            bool linked = peer_connected;
            portEXIT_CRITICAL(&peer_lock);
            hello("receiver", linked);
            last_hello = now;
        }
        if (xQueueReceive(packets, &packet, pdMS_TO_TICKS(250)) == pdPASS) {
            emit_packet(&packet);
        }
    }
}

#else

static EventGroupHandle_t link_state;

static void station_event(void *arg, esp_event_base_t base, int32_t event, void *data)
{
    if (base == IP_EVENT && event == IP_EVENT_STA_GOT_IP) {
        xEventGroupSetBits(link_state, LINK_READY);
    } else if (base == WIFI_EVENT && (event == WIFI_EVENT_STA_START || event == WIFI_EVENT_STA_DISCONNECTED)) {
        xEventGroupClearBits(link_state, LINK_READY);
        esp_wifi_connect();
    }
}

static void run_radio(void)
{
    link_state = xEventGroupCreate();
    ESP_ERROR_CHECK(link_state ? ESP_OK : ESP_ERR_NO_MEM);
    esp_netif_t *netif = esp_netif_create_default_wifi_sta();
    ESP_ERROR_CHECK(netif ? ESP_OK : ESP_ERR_NO_MEM);
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, station_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, station_event, NULL));

    wifi_config_t config = {.sta = {
        .ssid = CONFIG_WISPY_SSID, .password = CONFIG_WISPY_PASSWORD,
        .channel = CONFIG_WISPY_CHANNEL, .threshold.authmode = WIFI_AUTH_WPA2_PSK,
    }};
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &config));
    ESP_ERROR_CHECK(esp_wifi_set_protocol(WIFI_IF_STA, LEGACY_WIFI));
    ESP_ERROR_CHECK(esp_wifi_get_mac(WIFI_IF_STA, own_mac));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));

    const struct sockaddr_in receiver = {
        .sin_family = AF_INET, .sin_port = htons(UDP_PORT), .sin_addr.s_addr = htonl(0xc0a80401),
    };
    uint8_t payload[64] = {0};
    int sock = -1;
    int64_t last_hello = -2000000;
    uint32_t counter = 0;
    while (true) {
        bool connected = xEventGroupGetBits(link_state) & LINK_READY;
        int64_t now = esp_timer_get_time();
        if (now - last_hello >= 2000000) {
            hello("transmitter", connected);
            last_hello = now;
        }
        if (!connected && sock >= 0) {
            close(sock);
            sock = -1;
        }
        if (connected && sock < 0) {
            sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        }
        if (sock >= 0) {
            ++counter;
            memcpy(payload, &counter, sizeof(counter));
            if (sendto(sock, payload, sizeof(payload), 0, (const struct sockaddr *)&receiver, sizeof(receiver)) < 0) {
                close(sock);
                sock = -1;
            }
        }
        vTaskDelay(pdMS_TO_TICKS(connected ? CONFIG_WISPY_PERIOD_MS : 250));
    }
}

#endif

void app_main(void)
{
    setvbuf(stdout, NULL, _IOLBF, 0);
    // WiSpy keeps link settings in RAM. Leave existing NVS data in place.
    esp_err_t error = nvs_flash_init();
    if (error != ESP_OK) {
        printf("WiSpy NVS initialization returned %s\n", esp_err_to_name(error));
    }
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    init.nvs_enable = false;
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    run_radio();
}
