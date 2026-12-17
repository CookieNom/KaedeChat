// One decoder per process or dedicated WASM worker. No filenames or protocols.
// Little-endian packets and replies, each with a u32 length prefix. A zero
// packet drains reordered frames. Length one polls for another frame. A zero reply asks for more input.
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <libavcodec/avcodec.h>
#include <libavutil/imgutils.h>
#include <libswresample/swresample.h>
#include <libswscale/swscale.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

#define MAX_PACKET (16u << 20)
#define MAX_PIXELS (4096 * 2304)
#define MAX_EDGE 1280

#include "codecs.h"

static AVCodecContext *ctx;
static AVFrame *frame, *scaled;
static AVPacket *packet;
static SwsContext *scale;
static SwrContext *resample;
static int draining, audio_channels, audio_rate, audio_format;
static int64_t next_audio_pts = AV_NOPTS_VALUE;
static uint8_t *input, *reply;
static unsigned input_capacity, reply_capacity;

static uint32_t read32(const uint8_t *p) {
    uint32_t n;
    memcpy(&n, p, 4);
    return n;
}

// Replies contain width/height or sample rate/channel count and microsecond PTS.
static uint8_t *output(uint32_t bytes, uint32_t a, uint32_t b) {
    av_fast_malloc(&reply, &reply_capacity, 20 + bytes);
    if (!reply) return NULL;
    uint32_t size = 16 + bytes;
    memcpy(reply, &size, 4);
    memcpy(reply + 4, &a, 4);
    memcpy(reply + 8, &b, 4);
    memcpy(reply + 12, &frame->pts, 8);
    return reply + 20;
}

static int video_frame(void) {
    int longest = FFMAX(frame->width, frame->height);
    if (longest < 1 || longest > 8192 || (int64_t)frame->width * frame->height > MAX_PIXELS)
        return 0;
    int limit = FFMIN(longest, MAX_EDGE);
    av_frame_unref(scaled);
    scaled->width = FFMAX(2, (frame->width * limit / longest) & ~1);
    scaled->height = FFMAX(2, (frame->height * limit / longest) & ~1);
    // The frame API applies libswscale's perceptual tone and gamut mapping
    // from HLG/PQ and BT.2020 before delivery to an SDR canvas. Preserve
    // bitstream color information, using container hints for missing fields.
    if (frame->color_trc == AVCOL_TRC_UNSPECIFIED) frame->color_trc = ctx->color_trc;
    if (frame->color_primaries == AVCOL_PRI_UNSPECIFIED) frame->color_primaries = ctx->color_primaries;
    if (frame->colorspace == AVCOL_SPC_UNSPECIFIED) frame->colorspace = ctx->colorspace;
    scaled->format = AV_PIX_FMT_YUV420P;
    scaled->color_range = AVCOL_RANGE_MPEG;
    scaled->colorspace = AVCOL_SPC_BT709;
    scaled->color_primaries = AVCOL_PRI_BT709;
    scaled->color_trc = AVCOL_TRC_BT709;
    if (sws_scale_frame(scale, scaled, frame) < 0) return 0;
    int size = scaled->width * scaled->height * 3 / 2;
    uint8_t *pixels = output(size, scaled->width, scaled->height);
    return pixels && av_image_copy_to_buffer(pixels, size, (const uint8_t *const *)scaled->data,
        scaled->linesize, scaled->format, scaled->width, scaled->height, 1) == size;
}

static int audio_frame(void) {
    int channels = FFMIN(2, frame->ch_layout.nb_channels);
    if (channels < 1 || frame->nb_samples < 1 || frame->nb_samples > 65536 ||
        frame->sample_rate < 8000 || frame->sample_rate > 192000) return 0;
    if (resample && (frame->sample_rate != audio_rate || frame->format != audio_format ||
        frame->ch_layout.nb_channels != audio_channels)) return 0;
    if (!resample) {
        audio_channels = frame->ch_layout.nb_channels;
        audio_rate = frame->sample_rate;
        audio_format = frame->format;
        AVChannelLayout layout;
        av_channel_layout_default(&layout, channels);
        int result = swr_alloc_set_opts2(&resample, &layout, AV_SAMPLE_FMT_FLT, frame->sample_rate,
            &frame->ch_layout, frame->format, frame->sample_rate, 0, NULL);
        av_channel_layout_uninit(&layout);
        if (result < 0 || swr_init(resample) < 0) return 0;
    }
    if (frame->pts == AV_NOPTS_VALUE && next_audio_pts != AV_NOPTS_VALUE)
        frame->pts = next_audio_pts;
    int64_t duration = av_rescale(frame->nb_samples, 1000000, frame->sample_rate);
    if (frame->pts != AV_NOPTS_VALUE && frame->pts <= INT64_MAX - duration)
        next_audio_pts = frame->pts + duration;
    uint8_t *samples = output(frame->nb_samples * channels * sizeof(float), frame->sample_rate, channels);
    return samples && swr_convert(resample, &samples, frame->nb_samples,
        (const uint8_t *const *)frame->extended_data, frame->nb_samples) == frame->nb_samples;
}

// Codec id, transfer, primaries, matrix, dimensions (or audio rate and channels),
// followed by optional codec private data (hvcC, avcC, AudioSpecificConfig...).
static int init(uint32_t len) {
    if (len < 12 || input[0] >= sizeof(codecs) / sizeof(codecs[0])) return 0;
    const AVCodec *codec = avcodec_find_decoder_by_name(codecs[input[0]].name);
    if (!codec) return 0;
    ctx = avcodec_alloc_context3(codec);
    packet = av_packet_alloc();
    frame = av_frame_alloc();
    scaled = av_frame_alloc();
    if (!ctx || !packet || !frame || !scaled) return 0;
    uint32_t a = read32(input + 4), b = read32(input + 8);
    if (codec->type == AVMEDIA_TYPE_VIDEO) {
        if (a > 8192 || b > 8192 || a*b > MAX_PIXELS) return 0;
        ctx->width = a;
        ctx->height = b;
        ctx->color_trc = input[1] < AVCOL_TRC_NB ? input[1] : AVCOL_TRC_UNSPECIFIED;
        ctx->color_primaries = input[2] < AVCOL_PRI_NB ? input[2] : AVCOL_PRI_UNSPECIFIED;
        ctx->colorspace = input[3] < AVCOL_SPC_NB ? input[3] : AVCOL_SPC_UNSPECIFIED;
        scale = sws_alloc_context();
        if (!scale) return 0;
        scale->flags = SWS_BILINEAR | SWS_BITEXACT;
        scale->intent = SWS_INTENT_PERCEPTUAL;
        scale->threads = 1;
    } else {
        if (a < 8000 || a > 192000 || b < 1 || b > 16) return 0;
        if (codec->id == AV_CODEC_ID_WMAV1 || codec->id == AV_CODEC_ID_WMAV2) {
            if (len < 20) return 0;
            ctx->block_align = read32(input + 12);
            ctx->bit_rate = read32(input + 16);
            if (ctx->block_align <= 0 || ctx->block_align > 65536) return 0;
            memmove(input + 12, input + 20, len - 20);
            len -= 8;
        }
        ctx->sample_rate = a;
        av_channel_layout_default(&ctx->ch_layout, b);
    }
    if (len > 12) {
        ctx->extradata_size = len - 12;
        ctx->extradata = av_mallocz(ctx->extradata_size + AV_INPUT_BUFFER_PADDING_SIZE);
        if (!ctx->extradata) return 0;
        memcpy(ctx->extradata, input + 12, len - 12);
    }
    ctx->max_pixels = MAX_PIXELS;
    ctx->pkt_timebase = (AVRational){1, 1000000};
#ifdef __EMSCRIPTEN__
    ctx->thread_count = 1;
#else
    ctx->thread_count = 2;
#endif
    return avcodec_open2(ctx, codec, NULL) >= 0;
}

uint8_t *reserve_packet(uint32_t len) {
    if (len > MAX_PACKET) return NULL;
    av_fast_malloc(&input, &input_capacity, len + 1);
    return input;
}

uint8_t *decode_packet(uint32_t len) {
    if (!input || len > MAX_PACKET || len > input_capacity) return NULL;
    av_fast_malloc(&reply, &reply_capacity, 4);
    if (!reply) return NULL;
    memset(reply, 0, 4);
    if (!ctx) return init(len) ? reply : NULL;
    if (len > 1) {
        if (draining || packet->size || len <= 8 || av_new_packet(packet, len - 8) < 0)
            return NULL;
        memcpy(&packet->pts, input, 8);
        memcpy(packet->data, input + 8, len - 8);
    }
    // Keep a rejected packet until the next poll. Each reply is bounded to
    // one frame, including for packets containing many compressed frames.
    if (packet->size || (!len && !draining)) {
        int sending = packet->size != 0;
        int status = avcodec_send_packet(ctx, sending ? packet : NULL);
        if (status != AVERROR(EAGAIN)) {
            av_packet_unref(packet);
            if (status < 0) return NULL;
            if (!sending) draining = 1;
        }
    }
    int result = avcodec_receive_frame(ctx, frame);
    if (result == AVERROR_EOF && draining) {
        avcodec_flush_buffers(ctx);
        swr_free(&resample);
        next_audio_pts = AV_NOPTS_VALUE;
        draining = 0;
        return reply;
    }
    if (result == AVERROR(EAGAIN) && !packet->size && !draining) return reply;
    if (result < 0) {
        av_packet_unref(packet);
        return NULL;
    }
    int ok = ctx->codec_type == AVMEDIA_TYPE_VIDEO ? video_frame() : audio_frame();
    av_frame_unref(frame);
    if (!ok) av_packet_unref(packet);
    return ok ? reply : NULL;
}

#ifndef __EMSCRIPTEN__
int main(void) {
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    uint32_t len;
    while (fread(&len, 4, 1, stdin) == 1) {
        if (!reserve_packet(len) || fread(input, 1, len, stdin) != len ||
            !decode_packet(len) || fwrite(reply, 1, 4+read32(reply), stdout) != 4+read32(reply) ||
            fflush(stdout) != 0) return 1;
    }
    sws_free_context(&scale);
    swr_free(&resample);
    av_frame_free(&frame);
    av_frame_free(&scaled);
    av_packet_free(&packet);
    avcodec_free_context(&ctx);
    av_free(input);
    av_free(reply);
    return 0;
}
#endif
