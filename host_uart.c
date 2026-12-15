#include "host_uart.h"
#include "host_service.h"
#include "board.h"
#ifdef FMHEADEND_FLASH_UPDATE
#include "flash_update.h"
#endif
#include "pico/stdlib.h"
#include "hardware/irq.h"
#include "hardware/uart.h"
#include <stdatomic.h>

#if DEBUG_UART_ENABLED
#error UART0 cannot carry both protocol and text
#endif

static host_protocol_t host;
static uint8_t frame[HOST_REQUEST_MAX];
static size_t received, sent;
static uint64_t last_byte;
static bool discard, replying;
static atomic_bool ready;

/* IRQ owns the partial frame. Foreground owns a published frame until the
 * last reply byte enters the FIFO. V1 allows only one outstanding request. */
static void receive_byte(uint32_t dr, uint64_t now)
{
    if (now - last_byte >= 20000) {
        received = 0;
        discard = false;
    }
    last_byte = now;
    if ((dr & 0xf00u) || atomic_load(&ready)) { // OE, BE, PE, FE or overlap
        discard = true;
        received = 0;
    }
    if (discard) return;
    frame[received++] = (uint8_t)dr;
    if (received >= 5 && received == 5u + frame[2]) {
        received = 0;
        atomic_store(&ready, true);
    }
}

static void uart_rx_irq(void)
{
    while (uart_is_readable(DEBUG_UART)) {
        uint32_t dr = uart_get_hw(DEBUG_UART)->dr;
        receive_byte(dr, time_us_64());
    }
}

void host_uart_init(uint8_t ready_mask)
{
    host_protocol_init(&host, ready_mask);
    qn_control_set_audio_sink(&host.qn, audio_engine_set_sources);
    uart_init(DEBUG_UART, DEBUG_UART_BAUD);
    uart_set_hw_flow(DEBUG_UART, false, false);
    uart_set_format(DEBUG_UART, 8, 1, UART_PARITY_NONE);
    gpio_set_function(DEBUG_UART_TX_PIN, GPIO_FUNC_UART);
    gpio_set_function(DEBUG_UART_RX_PIN, GPIO_FUNC_UART);
    irq_set_exclusive_handler(UART0_IRQ, uart_rx_irq);
    irq_set_enabled(UART0_IRQ, true);
    uart_set_irqs_enabled(DEBUG_UART, true, false);
}

bool host_uart_led(uint64_t now_us) { return qn_control_led(&host.qn, now_us); }

void host_uart_poll(void)
{
    qn_control_audio_fault(&host.qn, audio_engine_state()!=AUDIO_RUNNING);
    if (atomic_load(&ready)) {
        if (!replying) {
            for (size_t i=0; i<5u+frame[2]; ++i)
                host_protocol_receive(&host, frame[i], i==0);
            uint32_t now_ms = (uint32_t)(time_us_64()/1000);
            host_protocol_stop(&host, now_ms);
            host_work_t work;
            if (host_protocol_take_work(&host, &work)) {
                host_service_run(&host, &work, now_ms);
                host_protocol_complete_work(&host, &work);
            }
            host_log_event_t event;
            while (host_protocol_pop_log(&host, &event)) {}
            replying = true; // reply prepared, even if FIFO is full
        }
        while (sent < host.response_size && uart_is_writable(DEBUG_UART))
            uart_putc_raw(DEBUG_UART, host.response[sent++]);
        if (sent == host.response_size) {
            sent = 0;
            replying = false;
            atomic_store(&ready, false);
        }
    }
#ifdef FMHEADEND_FLASH_UPDATE
    flash_update_poll((uint32_t)(time_us_64()/1000));
    if(!flash_update_maintenance())
#endif
    rds_tx_service(&host.rds_tx, &host.qn, host.rds);
}
