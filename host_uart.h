#pragma once
#include <stdint.h>
#include <stdbool.h>
void host_uart_init(uint8_t ready_mask);
void host_uart_poll(void);
bool host_uart_led(uint64_t now_us);
