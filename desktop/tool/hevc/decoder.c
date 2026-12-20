// One decoder per process or dedicated WASM worker. No filenames or protocols.
// Little-endian packets and replies, each with a u32 length prefix. A zero
// packet drains reordered frames. Length one polls for another frame. A zero reply asks for more input.
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <libavcodec/avcodec.h>
#include <libavutil/imgutils.h>
#include <libavutil/cpu.h>
#include <libavutil/hwcontext.h>
#include <libavutil/pixdesc.h>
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
// Native protocol bit 6 enables a one-byte processing tier after each PTS
// and a no-more-output flag on replies. Older clients and WASM keep v1.
static int fast, tier, prefetched;
static AVFrame *tail;
static int64_t last_pts = AV_NOPTS_VALUE;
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

#ifndef __EMSCRIPTEN__
static AVFrame *reduced;
static SwsContext *resize;
static enum AVPixelFormat device_format;
static enum AVPixelFormat choose_format(AVCodecContext *decoder, const enum AVPixelFormat *formats) {
    enum AVPixelFormat software = AV_PIX_FMT_NONE;
    for (; *formats != AV_PIX_FMT_NONE; formats++) {
        if (*formats == device_format) return *formats;
        const AVPixFmtDescriptor *desc = av_pix_fmt_desc_get(*formats);
        if (software == AV_PIX_FMT_NONE && desc && !(desc->flags & AV_PIX_FMT_FLAG_HWACCEL))
            software = *formats;
    }
    // FFmpeg calls again without the failed format on unsupported profiles.
    return software;
}

static AVBufferRef *open_device(const AVCodec *codec) {
    static const enum AVHWDeviceType order[] = {
        AV_HWDEVICE_TYPE_CUDA, AV_HWDEVICE_TYPE_D3D11VA,
        AV_HWDEVICE_TYPE_VAAPI, AV_HWDEVICE_TYPE_VIDEOTOOLBOX
    };
    for (unsigned i = 0; i < sizeof(order) / sizeof(*order); i++) {
        const AVCodecHWConfig *config;
        for (int j = 0; (config = avcodec_get_hw_config(codec, j)); j++) {
            if (config->device_type != order[i] ||
                !(config->methods & AV_CODEC_HW_CONFIG_METHOD_HW_DEVICE_CTX)) continue;
            AVBufferRef *device = NULL;
            if (av_hwdevice_ctx_create(&device, order[i], NULL, NULL, 0) < 0) break;
            device_format = config->pix_fmt;
            return device;
        }
    }
    return NULL;
}
#endif

static int video_frame(void) {
    int longest = FFMAX(frame->width, frame->height);
    if (longest < 1 || longest > 8192 || (int64_t)frame->width * frame->height > MAX_PIXELS)
        return 0;
#ifndef __EMSCRIPTEN__
    static int reported;
    if (!reported) {
        fprintf(stderr, "Decoded frame: %s\n", frame->hw_frames_ctx
            ? av_get_pix_fmt_name(frame->format) : "software");
        reported = 1;
    }
    if (frame->hw_frames_ctx) {
        // Download once for the existing SDR tone mapping and I420 transport.
        // Keep the original PTS, color metadata and HDR side data.
        av_frame_unref(scaled);
        if (av_hwframe_transfer_data(scaled, frame, 0) < 0 ||
            av_frame_copy_props(scaled, frame) < 0) return 0;
        av_frame_unref(frame);
        av_frame_move_ref(frame, scaled);
    }
#endif
    static const int edges[] = { MAX_EDGE, MAX_EDGE, 768, 576 };
    int limit = FFMIN(longest, edges[tier]);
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
    AVFrame *source = frame;
#ifndef __EMSCRIPTEN__
    // swscale applies its 3D color LUT at source resolution. For phone HDR,
    // shrink in the original transfer function and bit depth before the LUT.
    if (longest > limit &&
        (frame->color_trc == AVCOL_TRC_ARIB_STD_B67 || frame->color_trc == AVCOL_TRC_SMPTE2084 ||
         frame->color_primaries == AVCOL_PRI_BT2020) &&
        (frame->format == AV_PIX_FMT_YUV420P10 || frame->format == AV_PIX_FMT_P010 ||
         frame->format == AV_PIX_FMT_YUV420P || frame->format == AV_PIX_FMT_NV12)) {
        if (!resize) {
            resize = sws_alloc_context();
            reduced = av_frame_alloc();
            if (!resize || !reduced) return 0;
            resize->flags = scale->flags;
            resize->threads = scale->threads;
        }
        av_frame_unref(reduced);
        reduced->format = frame->format == AV_PIX_FMT_P010 ? AV_PIX_FMT_YUV420P10 :
                          frame->format == AV_PIX_FMT_NV12 ? AV_PIX_FMT_YUV420P : frame->format;
        reduced->width = scaled->width;
        reduced->height = scaled->height;
        if (av_frame_copy_props(reduced, frame) >= 0 &&
            sws_scale_frame(resize, reduced, frame) >= 0) source = reduced;
    }
#endif
    if (sws_scale_frame(scale, scaled, source) < 0) return 0;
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
    if (len < 12) return 0;
#ifndef __EMSCRIPTEN__
    // Native-only bit 7 requests a clean software retry after a driver error.
    int software = input[0] & 0x80;
    fast = input[0] & 0x40;
    input[0] &= 0x3f;
#endif
    if (input[0] >= sizeof(codecs) / sizeof(codecs[0])) return 0;
    const AVCodec *codec = avcodec_find_decoder_by_name(codecs[input[0]].name);
    if (!codec) return 0;
#ifndef __EMSCRIPTEN__
    AVBufferRef *device = NULL;
    if (!software && codec->type == AVMEDIA_TYPE_VIDEO) {
        // FFmpeg's av1 decoder requires hardware. Retain dav1d for CPU playback.
        const AVCodec *candidate = codec->id == AV_CODEC_ID_AV1
            ? avcodec_find_decoder_by_name("av1") : codec;
        if (candidate && (device = open_device(candidate))) codec = candidate;
    }
#endif
    ctx = avcodec_alloc_context3(codec);
#ifndef __EMSCRIPTEN__
    if (ctx && device) {
        ctx->hw_device_ctx = device;
        ctx->get_format = choose_format;
    }
#endif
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
#ifdef __EMSCRIPTEN__
        scale->threads = 1;
#else
        scale->threads = FFMIN(4, av_cpu_count());
        tail = av_frame_alloc();
        if (!tail) return 0;
#endif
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
    ctx->thread_count = device ? 1 : FFMIN(4, av_cpu_count());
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
        unsigned header = fast ? 9 : 8;
        if (draining || prefetched || packet->size || len <= header ||
            (fast && input[8] > 3) || av_new_packet(packet, len - header) < 0) return NULL;
        tier = fast ? input[8] : 0;
        memcpy(&packet->pts, input, 8);
        memcpy(packet->data, input + header, len - header);
    }
receive:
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
    int result = prefetched ? 0 : avcodec_receive_frame(ctx, frame);
    prefetched = 0;
    if (result == AVERROR_EOF && draining) {
        // Even a frame skipped for pacing must be shown if it was the last.
        if (tail && tail->buf[0]) {
            av_frame_move_ref(frame, tail);
            int ok = video_frame();
            av_frame_unref(frame);
            return ok ? reply : NULL;
        }
        last_pts = AV_NOPTS_VALUE;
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
    if (tail) {
        // Decode all reference pictures, but avoid GPU readback, scaling and
        // IPC for intermediate pictures when delivery falls below real time.
        static const int interval_us[] = { 0, 32000, 40000, 64000 };
        av_frame_unref(tail);
        if (tier && last_pts != AV_NOPTS_VALUE && frame->pts > last_pts &&
            (uint64_t)frame->pts - (uint64_t)last_pts < interval_us[tier]) {
            av_frame_move_ref(tail, frame);
            goto receive;
        }
        last_pts = frame->pts;
    }
    int ok = ctx->codec_type == AVMEDIA_TYPE_VIDEO ? video_frame() : audio_frame();
    av_frame_unref(frame);
    if (ok && fast && !draining && !packet->size) {
        // Avoid a WebView round trip to discover an empty decoder. Preserve
        // extra output (e.g. multiple audio frames) for the next poll.
        int next = avcodec_receive_frame(ctx, frame);
        if (next == AVERROR(EAGAIN)) reply[7] |= 0x80;
        else if (next == 0) prefetched = 1;
        else return NULL;
    }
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
    sws_free_context(&resize);
    av_frame_free(&reduced);
    swr_free(&resample);
    av_frame_free(&frame);
    av_frame_free(&scaled);
    av_frame_free(&tail);
    av_packet_free(&packet);
    avcodec_free_context(&ctx);
    av_free(input);
    av_free(reply);
    return 0;
}
#endif
