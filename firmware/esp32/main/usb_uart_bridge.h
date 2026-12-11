#pragma once

#include "esp_err.h"

/**
 * @brief Initialize UART1, native USB Serial/JTAG and two forwarding tasks.
 * @return ESP_OK on success; an ESP-IDF error on invalid configuration or
 *         allocation/driver failure; ESP_ERR_INVALID_STATE if already started.
 * @note Call once from app_main. UART parameters come from menuconfig.
 *       Data is an unframed byte stream; no RP2350 protocol is added.
 * @warning USB must not be used as a console. Buffering is finite and UART
 *          has no hardware flow control; a stalled host can cause RX overflow.
 */
esp_err_t usb_uart_bridge_start(void);
