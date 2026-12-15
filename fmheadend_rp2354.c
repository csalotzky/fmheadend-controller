#include <stdarg.h>
#include <stdio.h>

#include "pico/stdlib.h"
#include "hardware/uart.h"
#include "board.h"
#include "qn_boot.h"
#if HOST_USE_UART
#include "host_uart.h"
#define host_link_init host_uart_init
#define host_link_poll host_uart_poll
#define host_link_led host_uart_led
#else
#include "host_i2c.h"
#define host_link_init host_i2c_init
#define host_link_poll host_i2c_poll
#define host_link_led host_i2c_led
#endif
#include "audio_engine.h"
#include "spi_audio.h"
#include "flash_update.h"

/* Inspectable via SWD; Boot observations remain available independently of runtime control. */
qn_boot_result_t qn_boot_results[QN_COUNT];
bool boot_hardware_fault;

#if DEBUG_UART_ENABLED
static void uart_printf(const char *format, ...)
{
    char buffer[192];
    va_list args;
    va_start(args, format);
    vsnprintf(buffer, sizeof(buffer), format, args);
    va_end(args);
    uart_puts(DEBUG_UART, buffer);
}
#else
#define uart_printf(...) ((void)0)
#endif

int main(void)
{
    qn_boot_hold_all_reset();
    gpio_init(DIAGNOSTIC_LED_PIN);
    gpio_put(DIAGNOSTIC_LED_PIN, 0);
    gpio_set_dir(DIAGNOSTIC_LED_PIN, GPIO_OUT);

#if DEBUG_UART_ENABLED
    uart_init(DEBUG_UART, DEBUG_UART_BAUD);
    uart_set_hw_flow(DEBUG_UART, false, false);
    uart_set_format(DEBUG_UART, 8, 1, UART_PARITY_NONE);
    gpio_set_function(DEBUG_UART_TX_PIN, GPIO_FUNC_UART);
    gpio_set_function(DEBUG_UART_RX_PIN, GPIO_FUNC_UART);
    uart_puts(DEBUG_UART, "\r\nfmheadend RP2354 " FMHEADEND_FIRMWARE_VERSION "; safe boot; RF OFF\r\n");
#else
    gpio_init(DEBUG_UART_TX_PIN);
    gpio_set_dir(DEBUG_UART_TX_PIN, GPIO_IN);
    gpio_disable_pulls(DEBUG_UART_TX_PIN);
#endif

    qn_bus_init();
    sleep_ms(100); /* Once per boot, with every QN held in reset. */
    /* Power-on CEN reset pulse; keep the QN bus idle throughout. */
    for (unsigned index = 0; index < QN_COUNT; ++index)
        gpio_put(QN_CEN_FIRST_PIN + index, 1);
    sleep_ms(100);
    for (unsigned index = 0; index < QN_COUNT; ++index)
        gpio_put(QN_CEN_FIRST_PIN + index, 0);
    sleep_ms(100);
#if DEBUG_UART_ENABLED
    unsigned ready_count = 0;
#endif
    uint8_t ready_mask = 0;
    for (unsigned index = 0; index < QN_COUNT; ++index) {
        for (unsigned attempt = 1; attempt <= QN_BOOT_MAX_ATTEMPTS; ++attempt) {
            qn_boot_results[index] = qn_boot_device(index);
            qn_boot_results[index].attempts = attempt;
            const qn_boot_result_t *result = &qn_boot_results[index];
            if (result->ready) break;

            /* qn_boot_device has already isolated this QN, even if DEV_ADD
             * changed despite a bus error. Never retry at an uncertain address.
             */
            uart_printf("QN%u target 0x%02X: FAIL attempt %u/%u %s (%s, bus=%u); ",
                        index, result->address, attempt, QN_BOOT_MAX_ATTEMPTS,
                        result->stage, result->bus_status == QN_BUS_OK ? "mismatch" :
                        qn_bus_status_name(result->bus_status), (unsigned)result->bus_status);
#if DEBUG_UART_ENABLED
            if (result->cid2_read) uart_printf("CID2=0x%02X; ", result->cid2);
            else uart_puts(DEBUG_UART, "CID2=unavailable; ");
            uart_printf("CEN LOW, RF OFF; %s\r\n",
                        attempt < QN_BOOT_MAX_ATTEMPTS ? "retry after 250 ms" : "exhausted");
#endif
            if (attempt < QN_BOOT_MAX_ATTEMPTS) sleep_ms(250);
        }
        const qn_boot_result_t *result = &qn_boot_results[index];
        if (result->ready) {
#if DEBUG_UART_ENABLED
            ++ready_count;
#endif
            ready_mask |= 1u << index;
            uart_printf("QN%u @ 0x%02X: CID2=0x%02X OK, RF OFF; attempts=%u\r\n",
                        index, result->address, result->cid2, result->attempts);
        } else {
            boot_hardware_fault = true;
        }
    }
    uart_printf("BOOT: %u/%u ready; RF OFF; %s\r\n", ready_count, QN_COUNT,
                boot_hardware_fault ? "HARDWARE FAULT" : "IDLE");
    spi_audio_init(); /* Resource failure leaves DIGITAL silent; QN/RF control remains usable. */
    audio_engine_init();
    audio_state_t audio_state=audio_engine_state();
    uart_printf("AUDIO: %s; 48000 Hz stereo S16; BCLK=1536000 Hz; DATA=GPIO4..11\r\n",
                audio_engine_state_name(audio_state));
    flash_update_platform_init(audio_engine_state()==AUDIO_RUNNING);
    host_link_init(ready_mask);

    /* Runtime LED includes active RF and current hardware faults. */
    bool led_on = false;
    uint64_t next_led_us = time_us_64() + 250000;
    while (true) {
        host_link_poll();
        if (audio_engine_state()!=audio_state) {
            audio_state=audio_engine_state();
            uart_printf("AUDIO: %s; reset required\r\n",audio_engine_state_name(audio_state));
            audio_engine_log_fault();
        }
        const uint64_t now = time_us_64();
        if (now >= next_led_us) {
            led_on = host_link_led(now);
            gpio_put(DIAGNOSTIC_LED_PIN, led_on);
            next_led_us = now + 250000;
        }
        sleep_ms(1);
    }
}
