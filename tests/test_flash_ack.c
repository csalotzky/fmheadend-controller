/* The I2C adapter publishes each reply without triggering reboot.
 * Explicit ACK validation and the reboot clock are tested in test_flash_update. */
#define main original_adapter_tests
#include "test_host_i2c.c"
#undef main
static uint8_t command;
static unsigned calls;
bool flash_update_maintenance(void) { return false; }
void flash_update_poll(uint32_t now) { (void)now; foreground_only(); }
uint8_t flash_update_execute(const uint8_t *p,size_t n,uint8_t *r) {
    foreground_only();
    assert(p[0]==command && n==(command==FU_ACK ? 18u : 1u));
    ++calls;
    memset(r,0,FU_REPLY_SIZE);
    return HOST_OK;
}
int main(void) {
    fake_qn_reset(); host_i2c_init(255);
    for(command=FU_ACTIVATE;command<=FU_ACK;++command) {
        uint8_t request[21]={FU_COMMAND,255,1,command};
        if(command==FU_ACK) request[2]=18;
        write_request(request,3+request[2]); host_i2c_poll();
        assert(read_byte()==HOST_OK && read_byte()==FU_REPLY_SIZE);
        finish_read();
        for(unsigned i=0;i<FU_REPLY_SIZE+2;++i) read_byte();
        finish_read(); host_i2c_poll();
        assert(calls==command-FU_ACTIVATE+1u);
    }
}
