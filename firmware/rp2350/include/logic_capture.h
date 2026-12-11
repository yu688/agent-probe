#ifndef AGENT_LOGIC_CAPTURE_H
#define AGENT_LOGIC_CAPTURE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum
{
    CAPTURE_IDLE = 0,
    CAPTURE_RUNNING = 1,
    CAPTURE_DONE = 2,
    CAPTURE_CANCELLED = 3,
    CAPTURE_ERROR = 4
};

typedef struct
{
    uint32_t id;
    uint32_t state;
    uint32_t requested_rate;
    uint32_t actual_rate;
    uint32_t samples;
    uint32_t bytes;
    uint32_t flags;
    uint64_t start_us;
    uint64_t end_us;
} logic_capture_info_t;

enum
{
    STREAM_IDLE = 0,
    STREAM_RUNNING = 1
};

// 流式采集的累计计数。produced 由DMA产生，delivered 已交给USB发送队列。
typedef struct
{
    uint32_t state;
    uint32_t actual_rate;
    uint32_t stream_id;
    uint32_t gaps;
    uint32_t flags;
    uint64_t produced;
    uint64_t delivered;
} logic_stream_info_t;

// 一次性借出的整块采样，仅在下次logic_stream_poll前有效。
typedef struct
{
    const uint8_t *data;
    size_t count;
    uint64_t first_index;
    uint64_t end_us;
    uint32_t flags;
} logic_stream_block_t;

void logic_capture_init(void);
bool logic_capture_start(uint32_t rate, uint32_t samples);
void logic_capture_poll(void);
void logic_capture_cancel(void);
const logic_capture_info_t *logic_capture_info(void);
const uint8_t *logic_capture_data(void);

bool logic_stream_start(uint32_t rate);
void logic_stream_stop(void);
void logic_stream_poll(void);
bool logic_stream_active(void);
const logic_stream_info_t *logic_stream_info(void);
bool logic_stream_block(logic_stream_block_t *block);
void logic_stream_advance(size_t count);

#endif
