#include "logic_capture.h"
#include "agent_config.h"
#include "hardware/pio.h"
#include "hardware/dma.h"
#include "hardware/clocks.h"
#include "hardware/irq.h"
#include "hardware/regs/pio.h"
#include "pico/stdlib.h"
#include "logic_capture.pio.h"

// 定长即时采集与连续流式采集互斥，但使用各自的PIO状态机和DMA通道。
static PIO capture_pio = pio0;
static uint capture_sm;
static uint program_offset;
static int dma_channel;
static uint32_t samples_buffer[AGENT_LOGIC_MAX_SAMPLES / 4u];
static logic_capture_info_t info;
static uint64_t deadline_us;

static uint stream_sm;
static uint stream_program_offset;
static int stream_dma[2];
static uint8_t stream_buffers[2][AGENT_LOGIC_STREAM_BLOCK_SAMPLES];
static dma_channel_config stream_dma_config;
static logic_stream_info_t stream_info;
static bool stream_running;
static int stream_ready;
static int stream_active;
static size_t stream_consumed;
static uint64_t stream_ready_end_us;
static uint32_t stream_block_flags;
static bool stream_pending_gap;
// DMA完成中断记录块末时间，避免主机背压时把时间戳记晚。
static volatile bool stream_done[2];
static volatile uint64_t stream_end_us[2];

static uint32_t stream_stall_mask(void)
{
    return 1u << (PIO_FDEBUG_RXSTALL_LSB + stream_sm);
}

static void stream_dma_irq(void)
{
    uint32_t pending = dma_hw->ints0;
    for(unsigned index = 0; index < 2; ++index)
    {
        uint32_t mask = 1u << stream_dma[index];
        if(pending & mask)
        {
            dma_hw->ints0 = mask;
            stream_end_us[index] = time_us_64();
            stream_done[index] = true;
        }
    }
}

// 向上取整的8位小数分频，实际采样率不会超过请求值。
static bool divider_for(uint32_t rate, uint32_t *divider256, uint32_t *actual_rate)
{
    uint32_t sys_hz = clock_get_hz(clk_sys);
    uint32_t divider = (uint32_t)(((uint64_t)sys_hz * 128u + rate - 1u) / rate);
    if(divider < 256u || divider > 0xFFFFFFu)
    {
        return false;
    }
    *divider256 = divider;
    *actual_rate = (uint32_t)(((uint64_t)sys_hz * 128u) / divider);
    return true;
}

void logic_capture_init(void)
{
    capture_sm = pio_claim_unused_sm(capture_pio, true);
    program_offset = pio_add_program(capture_pio, &logic_capture_program);
    dma_channel = dma_claim_unused_channel(true);
    stream_sm = pio_claim_unused_sm(capture_pio, true);
    stream_program_offset = pio_add_program(capture_pio, &logic_stream_program);
    stream_dma[0] = dma_claim_unused_channel(true);
    stream_dma[1] = dma_claim_unused_channel(true);
    dma_channel_set_irq0_enabled(stream_dma[0], true);
    dma_channel_set_irq0_enabled(stream_dma[1], true);
    irq_set_exclusive_handler(DMA_IRQ_0, stream_dma_irq);
    irq_set_enabled(DMA_IRQ_0, true);
    for(uint pin = AGENT_LOGIC_BASE_PIN; pin < AGENT_LOGIC_BASE_PIN + AGENT_LOGIC_CHANNELS; ++pin)
    {
        pio_gpio_init(capture_pio, pin);
        gpio_disable_pulls(pin);
    }
    pio_sm_set_consecutive_pindirs(capture_pio, capture_sm, AGENT_LOGIC_BASE_PIN, AGENT_LOGIC_CHANNELS, false);
}

bool logic_capture_start(uint32_t rate, uint32_t samples)
{
    if(info.state == CAPTURE_RUNNING || stream_running || rate < AGENT_LOGIC_MIN_RATE ||
       rate > AGENT_LOGIC_MAX_RATE || samples == 0 ||
       samples > AGENT_LOGIC_MAX_SAMPLES || (samples % 8u) != 0)
    {
        return false;
    }
    uint32_t divider256;
    uint32_t actual_rate;
    if(!divider_for(rate, &divider256, &actual_rate))
    {
        return false;
    }
    pio_sm_set_enabled(capture_pio, capture_sm, false);
    dma_channel_abort(dma_channel);
    pio_interrupt_clear(capture_pio, 0);
    capture_pio->fdebug = 1u << (PIO_FDEBUG_RXSTALL_LSB + capture_sm);

    // 保留输入同步器；向上取整分频，实际采样率不超过请求值。
    pio_sm_config config = logic_capture_program_get_default_config(program_offset);
    sm_config_set_in_pins(&config, AGENT_LOGIC_BASE_PIN);
    sm_config_set_in_shift(&config, true, true, 32);
    sm_config_set_out_shift(&config, true, false, 32);
    // 本程序需要一次 TX pull，因此不使用会关闭 TX FIFO 的 RX 合并。
    sm_config_set_fifo_join(&config, PIO_FIFO_JOIN_NONE);
    sm_config_set_clkdiv_int_frac8(&config, divider256 >> 8, divider256 & 0xFFu);
    pio_sm_init(capture_pio, capture_sm, program_offset, &config);
    pio_sm_put(capture_pio, capture_sm, samples - 1u);

    dma_channel_config dma_config = dma_channel_get_default_config(dma_channel);
    channel_config_set_transfer_data_size(&dma_config, DMA_SIZE_32);
    channel_config_set_read_increment(&dma_config, false);
    channel_config_set_write_increment(&dma_config, true);
    channel_config_set_dreq(&dma_config, pio_get_dreq(capture_pio, capture_sm, false));
    dma_channel_configure(dma_channel, &dma_config, samples_buffer,
                          &capture_pio->rxf[capture_sm], samples / 4u, false);
    ++info.id;
    if(info.id == 0)
    {
        ++info.id;
    }
    info.state = CAPTURE_RUNNING;
    info.requested_rate = rate;
    info.actual_rate = actual_rate;
    info.samples = samples;
    info.bytes = samples;
    info.flags = 0;
    info.end_us = 0;
    // 这是 CPU 启动标记，不宣称是首个采样沿的精确时间。
    info.start_us = time_us_64();
    deadline_us = info.start_us + ((uint64_t)samples * 1000000u / info.actual_rate) + 1000000u;
    dma_start_channel_mask(1u << dma_channel);
    pio_sm_set_enabled(capture_pio, capture_sm, true);
    return true;
}

void logic_capture_poll(void)
{
    if(info.state != CAPTURE_RUNNING)
    {
        return;
    }
    if(!dma_channel_is_busy(dma_channel) && pio_interrupt_get(capture_pio, 0))
    {
        pio_sm_set_enabled(capture_pio, capture_sm, false);
        info.end_us = time_us_64();
        info.flags = (capture_pio->fdebug >> (PIO_FDEBUG_RXSTALL_LSB + capture_sm)) & 1u;
        info.state = info.flags ? CAPTURE_ERROR : CAPTURE_DONE;
    }
    else if(time_us_64() > deadline_us)
    {
        logic_capture_cancel();
        info.flags |= 2u;
        info.state = CAPTURE_ERROR;
    }
}

void logic_capture_cancel(void)
{
    if(info.state == CAPTURE_RUNNING)
    {
        pio_sm_set_enabled(capture_pio, capture_sm, false);
        dma_channel_abort(dma_channel);
        info.end_us = time_us_64();
        info.state = CAPTURE_CANCELLED;
    }
}

const logic_capture_info_t *logic_capture_info(void)
{
    return &info;
}

const uint8_t *logic_capture_data(void)
{
    return (const uint8_t *)samples_buffer;
}

bool logic_stream_start(uint32_t rate)
{
    if(stream_running || info.state == CAPTURE_RUNNING || rate < AGENT_LOGIC_MIN_RATE ||
       rate > AGENT_LOGIC_STREAM_MAX_RATE)
    {
        return false;
    }
    uint32_t divider256;
    uint32_t actual_rate;
    if(!divider_for(rate, &divider256, &actual_rate))
    {
        return false;
    }
    pio_sm_set_enabled(capture_pio, stream_sm, false);
    dma_channel_abort(stream_dma[0]);
    dma_channel_abort(stream_dma[1]);
    stream_done[0] = false;
    stream_done[1] = false;
    capture_pio->fdebug = stream_stall_mask();

    // 流式程序只做 in pins,8，不需要TX，因此把FIFO合并成8级RX以吸收短抖动。
    pio_sm_config config = logic_stream_program_get_default_config(stream_program_offset);
    sm_config_set_in_pins(&config, AGENT_LOGIC_BASE_PIN);
    sm_config_set_in_shift(&config, true, true, 32);
    sm_config_set_fifo_join(&config, PIO_FIFO_JOIN_RX);
    sm_config_set_clkdiv_int_frac8(&config, divider256 >> 8, divider256 & 0xFFu);
    pio_sm_init(capture_pio, stream_sm, stream_program_offset, &config);

    stream_dma_config = dma_channel_get_default_config(stream_dma[0]);
    channel_config_set_transfer_data_size(&stream_dma_config, DMA_SIZE_32);
    channel_config_set_read_increment(&stream_dma_config, false);
    channel_config_set_write_increment(&stream_dma_config, true);
    channel_config_set_dreq(&stream_dma_config, pio_get_dreq(capture_pio, stream_sm, false));

    ++stream_info.stream_id;
    if(stream_info.stream_id == 0)
    {
        ++stream_info.stream_id;
    }
    stream_info.state = STREAM_RUNNING;
    stream_info.actual_rate = actual_rate;
    stream_info.gaps = 0;
    stream_info.flags = 0;
    stream_info.produced = 0;
    stream_info.delivered = 0;
    stream_ready = -1;
    stream_active = 0;
    stream_consumed = 0;
    stream_block_flags = 0;
    stream_pending_gap = false;
    stream_running = true;
    // 先启动DMA，再放行状态机，避免首个样本落在没有接收者的FIFO里。
    dma_channel_configure(stream_dma[0], &stream_dma_config, stream_buffers[0],
                          &capture_pio->rxf[stream_sm],
                          AGENT_LOGIC_STREAM_BLOCK_SAMPLES / 4u, true);
    pio_sm_set_enabled(capture_pio, stream_sm, true);
    return true;
}

void logic_stream_stop(void)
{
    if(!stream_running)
    {
        return;
    }
    pio_sm_set_enabled(capture_pio, stream_sm, false);
    dma_channel_abort(stream_dma[0]);
    dma_channel_abort(stream_dma[1]);
    stream_done[0] = false;
    stream_done[1] = false;
    stream_running = false;
    stream_info.state = STREAM_IDLE;
    stream_ready = -1;
    stream_active = 0;
    stream_consumed = 0;
    stream_block_flags = 0;
}

void logic_stream_poll(void)
{
    if(!stream_running || stream_ready >= 0)
    {
        // 上一块尚未被USB发送队列取走时不再启动DMA，PIO FIFO随之停顿并计入gap。
        return;
    }
    if(!stream_done[stream_active])
    {
        return;
    }
    // 当前块已完成，交给主循环编码；空出的缓冲立即重新装填。
    stream_done[stream_active] = false;
    stream_ready = stream_active;
    stream_ready_end_us = stream_end_us[stream_active];
    stream_consumed = 0;
    uint32_t stall = stream_stall_mask();
    if(capture_pio->fdebug & stall)
    {
        capture_pio->fdebug = stall;
        ++stream_info.gaps;
        stream_info.flags |= 1u;
        stream_pending_gap = true;
    }
    stream_block_flags = stream_pending_gap ? 1u : 0u;
    stream_pending_gap = false;
    stream_info.produced += AGENT_LOGIC_STREAM_BLOCK_SAMPLES;

    int next = stream_active ^ 1;
    stream_active = next;
    dma_channel_configure(stream_dma[next], &stream_dma_config, stream_buffers[next],
                          &capture_pio->rxf[stream_sm],
                          AGENT_LOGIC_STREAM_BLOCK_SAMPLES / 4u, true);
}

bool logic_stream_active(void)
{
    return stream_running;
}

const logic_stream_info_t *logic_stream_info(void)
{
    return &stream_info;
}

bool logic_stream_block(logic_stream_block_t *block)
{
    if(stream_ready < 0)
    {
        return false;
    }
    block->data = stream_buffers[stream_ready] + stream_consumed;
    block->count = AGENT_LOGIC_STREAM_BLOCK_SAMPLES - stream_consumed;
    block->first_index = stream_info.delivered;
    block->end_us = stream_ready_end_us;
    // 只有整块的第一帧携带gap标志，避免重复报告同一次停顿。
    block->flags = (stream_consumed == 0) ? stream_block_flags : 0;
    return true;
}

void logic_stream_advance(size_t count)
{
    if(stream_ready < 0 || count == 0)
    {
        return;
    }
    size_t remaining = AGENT_LOGIC_STREAM_BLOCK_SAMPLES - stream_consumed;
    if(count > remaining)
    {
        count = remaining;
    }
    stream_consumed += count;
    stream_info.delivered += count;
    if(stream_consumed == AGENT_LOGIC_STREAM_BLOCK_SAMPLES)
    {
        stream_consumed = 0;
        stream_ready = -1;
        stream_block_flags = 0;
    }
}
