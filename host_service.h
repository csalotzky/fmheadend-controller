#pragma once
#include "host_protocol.h"
#include "audio_engine.h"
#include "spi_audio.h"

/* Foreground only. Include the same audio diagnostics on both links. */
static inline void host_service_run(host_protocol_t *host, host_work_t *work, uint32_t now_ms)
{
    host_protocol_run_work(host,work,now_ms);
    qn_control_audio_fault(&host->qn,audio_engine_state()!=AUDIO_RUNNING);
    if (work->event.command==4 && work->event.status==HOST_OK) {
        work->result[0]=qn_control_fault(&host->qn);
        work->result[9]=host->qn.last_error;
        uint32_t errors=spi_audio_error_count();
        for (unsigned b=0;b<4;++b) work->result[5+b]=errors>>(8*b);
    }
    if (work->event.command==0x0c && work->event.status==HOST_OK) {
        uint32_t counts[8];
        spi_audio_diagnostics(counts);
        for (unsigned i=0;i<8;++i)
            for (unsigned b=0;b<4;++b) work->result[4*i+b]=counts[i]>>(8*b);
    }
}
