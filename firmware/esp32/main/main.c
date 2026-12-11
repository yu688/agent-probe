#include "esp_err.h"
#include "usb_uart_bridge.h"

/** @brief Start the ESP32-C3 native USB to UART bridge. */
void app_main(void)
{
    ESP_ERROR_CHECK(usb_uart_bridge_start());
}
