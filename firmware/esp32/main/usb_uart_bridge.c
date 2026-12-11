#include "usb_uart_bridge.h"

#include <stddef.h>
#include <stdint.h>
#include "sdkconfig.h"
#include "driver/gpio.h"
#include "driver/uart.h"
#include "driver/usb_serial_jtag.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#if !CONFIG_IDF_TARGET_ESP32C3
#error "This bridge requires ESP32-C3"
#endif
#if !CONFIG_ESP_CONSOLE_NONE || !CONFIG_ESP_CONSOLE_SECONDARY_NONE
#error "Disable primary and secondary consoles to protect the bridge byte stream"
#endif

#define BRIDGE_UART UART_NUM_1
#define DRIVER_BUFFER_SIZE 8192
#define TRANSFER_SIZE 512
#define TASK_STACK_SIZE 3072
#define IO_WAIT pdMS_TO_TICKS(20)

static bool started;

static void usb_to_uart_task(void *arg)
{
    (void)arg;
    uint8_t data[TRANSFER_SIZE];
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    for(;;)
    {
        int count = usb_serial_jtag_read_bytes(data, sizeof(data), IO_WAIT);
        int offset = 0;
        while(offset < count)
        {
            int written = uart_write_bytes(BRIDGE_UART, data + offset, count - offset);
            if(written > 0)
            {
                offset += written;
            }
            else
            {
                vTaskDelay(1);
            }
        }
    }
}

static void uart_to_usb_task(void *arg)
{
    (void)arg;
    uint8_t data[TRANSFER_SIZE];
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    for(;;)
    {
        int count = uart_read_bytes(BRIDGE_UART, data, sizeof(data), IO_WAIT);
        int offset = 0;
        while(offset < count)
        {
            int written = usb_serial_jtag_write_bytes(data + offset, count - offset, IO_WAIT);
            if(written > 0)
            {
                offset += written;
            }
            else
            {
                // Keep this chunk while the host is stalled; never silently
                // discard a short write or spin at full CPU on disconnect.
                vTaskDelay(1);
            }
        }
    }
}

static bool bridge_gpio_valid(int gpio)
{
    return GPIO_IS_VALID_OUTPUT_GPIO(gpio) &&
           !(gpio >= 12 && gpio <= 19);
}

esp_err_t usb_uart_bridge_start(void)
{
    if(started)
    {
        return ESP_ERR_INVALID_STATE;
    }
    if(!bridge_gpio_valid(CONFIG_BRIDGE_UART_TX_GPIO) ||
       !bridge_gpio_valid(CONFIG_BRIDGE_UART_RX_GPIO) ||
       CONFIG_BRIDGE_UART_TX_GPIO == CONFIG_BRIDGE_UART_RX_GPIO)
    {
        return ESP_ERR_INVALID_ARG;
    }

    const uart_config_t uart_config = {
        .baud_rate = CONFIG_BRIDGE_UART_BAUD_RATE,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    esp_err_t err = uart_param_config(BRIDGE_UART, &uart_config);
    if(err != ESP_OK)
    {
        return err;
    }
    err = uart_set_pin(BRIDGE_UART, CONFIG_BRIDGE_UART_TX_GPIO,
                       CONFIG_BRIDGE_UART_RX_GPIO, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
    if(err != ESP_OK)
    {
        return err;
    }
    err = uart_driver_install(BRIDGE_UART, DRIVER_BUFFER_SIZE, DRIVER_BUFFER_SIZE,
                              0, NULL, 0);
    if(err != ESP_OK)
    {
        return err;
    }

    usb_serial_jtag_driver_config_t usb_config = {
        .rx_buffer_size = DRIVER_BUFFER_SIZE,
        .tx_buffer_size = DRIVER_BUFFER_SIZE,
    };
    err = usb_serial_jtag_driver_install(&usb_config);
    if(err != ESP_OK)
    {
        uart_driver_delete(BRIDGE_UART);
        return err;
    }

    // Neither task may access the drivers until both tasks exist.
    TaskHandle_t usb_to_uart = NULL;
    TaskHandle_t uart_to_usb = NULL;
    if(xTaskCreate(usb_to_uart_task, "usb_to_uart", TASK_STACK_SIZE, NULL, 5,
                   &usb_to_uart) != pdPASS ||
       xTaskCreate(uart_to_usb_task, "uart_to_usb", TASK_STACK_SIZE, NULL, 5,
                   &uart_to_usb) != pdPASS)
    {
        if(usb_to_uart != NULL)
        {
            vTaskDelete(usb_to_uart);
        }
        if(uart_to_usb != NULL)
        {
            vTaskDelete(uart_to_usb);
        }
        usb_serial_jtag_driver_uninstall();
        uart_driver_delete(BRIDGE_UART);
        return ESP_ERR_NO_MEM;
    }
    started = true;
    xTaskNotifyGive(usb_to_uart);
    xTaskNotifyGive(uart_to_usb);
    return ESP_OK;
}
