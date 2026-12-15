#include <assert.h>
#include <string.h>
#include <stdint.h>
#include <stdbool.h>
#define UART0_IRQ 20
static struct { uint32_t dr; } hw;
#define uart_get_hw(port) (&hw)
#define uart_is_readable(port) false
#define uart_set_irqs_enabled(port, rx, tx) ((void)0)
#include "../host_uart.c"
#include "flash_update.h"
#include "fake_qn.h"
#include "host_test_frame.h"

uint32_t save_and_disable_interrupts(void) { return 0; }
void restore_interrupts(uint32_t s) { (void)s; }
static size_t room, size;
static uint8_t out[HOST_RESPONSE_MAX];
static unsigned updates;
void flash_update_poll(uint32_t now) { (void)now; }
bool flash_update_maintenance(void) { return false; }
uint8_t flash_update_execute(const uint8_t *p,size_t n,uint8_t *r) {
    assert(n==1);
    if(p[0]!=FU_STATUS) return HOST_INVALID_COMMAND;
    memset(r,0,FU_REPLY_SIZE);
    ++updates;
    return HOST_OK;
}
void uart_init(unsigned u,unsigned b) { assert(u==0 && b==115200); }
void uart_set_hw_flow(unsigned u,bool c,bool r) { assert(!u && !c && !r); }
void uart_set_format(unsigned u,unsigned b,unsigned s,unsigned p) { assert(!u && b==8 && s==1 && !p); }
void gpio_set_function(unsigned pin,unsigned fn) { assert((pin==28 || pin==29) && fn==GPIO_FUNC_UART); }
void irq_set_exclusive_handler(unsigned irq,void (*fn)(void)) { assert(irq==20 && fn==uart_rx_irq); }
void irq_set_enabled(unsigned irq,bool enabled) { assert(irq==20 && enabled); }
bool uart_is_writable(unsigned u) { assert(!u); return room>0; }
void uart_putc_raw(unsigned u,char c) { assert(!u && room && size<sizeof(out)); --room; out[size++]=c; }
audio_state_t audio_engine_state(void) { return AUDIO_RUNNING; }
void audio_engine_set_sources(uint8_t a,uint8_t b) { (void)a; (void)b; }
uint32_t spi_audio_error_count(void) { return 123; }
void spi_audio_diagnostics(uint32_t counts[8]) { memset(counts,0,32); }

static void feed(unsigned byte) { fake_now+=87; receive_byte(byte,fake_now); }
static void check(const uint8_t *body,size_t n,bool corrupt,unsigned status) {
    size=room=0;
    for(size_t i=0;i<n;++i) feed(body[i]);
    uint16_t crc=host_crc16(body,n);
    feed((uint8_t)crc);
    host_uart_poll();
    assert(!ready);
    feed((crc>>8)^corrupt);
    host_uart_poll();
    host_uart_poll();
    assert(ready && !size);
    for(unsigned i=0;i<HOST_RESPONSE_MAX && ready;++i) {
        room=1; host_uart_poll();
    }
    assert(!ready && size==host.response_size && !memcmp(out,host.response,size));
    assert(out[0]==status);
    test_response_crc(&host);
}
int main(void) {
    fake_qn_reset();
    host_uart_init(255);
    uint8_t info[]={1,255,0}, status[]={4,255,0}, update[]={FU_COMMAND,255,1,0};
    feed(1); feed(255); fake_now+=21000;
    check(info,sizeof(info),false,HOST_OK);
    assert(size==51);
    feed(0x800); feed(1); feed(255); feed(0);
    assert(!ready && !received);
    fake_now+=21000;
    for(unsigned i=0;i<40;++i) check(status,sizeof(status),false,HOST_OK);
    assert(size==134 && host_get_u32(out+7)==123);
    uint8_t max[258]={1,255,255};
    check(max,sizeof(max),false,HOST_INVALID_ARGUMENT);
    update[3]=FU_STATUS;
    check(update,sizeof(update),true,HOST_INVALID_ARGUMENT);
    assert(!updates);
    for(unsigned i=FU_BEGIN;i<=FU_CONFIRM;++i) {
        update[3]=i;
        check(update,sizeof(update),false,i==FU_STATUS ? HOST_OK : HOST_INVALID_COMMAND);
    }
    assert(updates==1);
}
