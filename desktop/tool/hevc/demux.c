// Single-use WASM worker for small legacy clips. It accepts only an in-memory
// file. No protocols or external streams are available in the FFmpeg build.
#include <stdint.h>
#include <string.h>
#include <libavformat/avformat.h>
#include "codecs.h"

#define MAX_FILE (32 << 20)
#define MAX_PACKET (16 << 20)

static AVFormatContext *format;
static AVPacket *packet;
static uint8_t *file;
static int length, position;
static int streams[] = {-1, -1};
static int64_t next_pts[2];

uint8_t *reserve_file(int size) {
    if (size <= 0 || size > MAX_FILE || file) return NULL;
    length = size;
    return file = av_malloc(size);
}

static int read_file(void *opaque, uint8_t *dst, int count) {
    if (position >= length) return AVERROR_EOF;
    count = FFMIN(count, length - position);
    memcpy(dst, file + position, count);
    position += count;
    return count;
}

static int64_t seek_file(void *opaque, int64_t offset, int whence) {
    if (whence == AVSEEK_SIZE) return length;
    if (offset < -length || offset > length) return AVERROR(EINVAL);
    if (whence == SEEK_CUR) offset += position;
    else if (whence == SEEK_END) offset += length;
    else if (whence != SEEK_SET) return AVERROR(EINVAL);
    if (offset < 0 || offset > length) return AVERROR(EINVAL);
    return position = offset;
}

int open_file(void) {
    if (!file || format) return 0;
    format = avformat_alloc_context();
    packet = av_packet_alloc();
    uint8_t *buffer = av_malloc(32768);
    if (!format || !packet || !buffer) return 0;
    format->pb = avio_alloc_context(buffer, 32768, 0, NULL, read_file, NULL, seek_file);
    if (!format->pb) return 0;
    format->flags |= AVFMT_FLAG_CUSTOM_IO | AVFMT_FLAG_GENPTS;
    format->max_streams = 32;
    format->probesize = 2 << 20;
    format->max_analyze_duration = 3 * AV_TIME_BASE;
    if (avformat_open_input(&format, NULL, NULL, NULL) < 0) return 0;
    // Parser-only builds may report incomplete codec parameters, e.g. a
    // missing pixel format. Decoders fill those from the bitstream.
    avformat_find_stream_info(format, NULL);
    return 1;
}

// Return a codec initialization packet, prefixed with its byte length.
uint8_t *stream_config(int audio) {
    if (!format || (audio != 0 && audio != 1)) return NULL;
    for (unsigned i = 0; i < format->nb_streams; i++) {
        AVStream *stream = format->streams[i];
        const AVCodecParameters *p = stream->codecpar;
        if (p->codec_type != (audio ? AVMEDIA_TYPE_AUDIO : AVMEDIA_TYPE_VIDEO) ||
            (stream->disposition & AV_DISPOSITION_ATTACHED_PIC)) continue;
        unsigned id = 0;
        while (id < FF_ARRAY_ELEMS(codecs) && codecs[id].id != p->codec_id) id++;
        if (id == FF_ARRAY_ELEMS(codecs) || p->extradata_size < 0 ||
            p->extradata_size > MAX_PACKET - 20) continue;
        int wma = p->codec_id == AV_CODEC_ID_WMAV1 || p->codec_id == AV_CODEC_ID_WMAV2;
        int len = 12 + wma * 8 + p->extradata_size;
        uint32_t *config = av_mallocz(4 + len);
        if (!config) return NULL;
        config[0] = len;
        uint32_t trc = (uint32_t)p->color_trc, pri = (uint32_t)p->color_primaries;
        uint32_t matrix = (uint32_t)p->color_space;
        if (trc >= AVCOL_TRC_NB) trc = AVCOL_TRC_UNSPECIFIED;
        if (pri >= AVCOL_PRI_NB) pri = AVCOL_PRI_UNSPECIFIED;
        if (matrix >= AVCOL_SPC_NB) matrix = AVCOL_SPC_UNSPECIFIED;
        config[1] = (id & 255u) | ((trc & 255u) << 8) |
                    ((pri & 255u) << 16) | ((matrix & 255u) << 24);
        config[2] = audio ? p->sample_rate : p->width;
        config[3] = audio ? p->ch_layout.nb_channels : p->height;
        if (wma) {
            config[4] = p->block_align;
            config[5] = p->bit_rate;
        }
        if (p->extradata_size)
            memcpy(config + 4 + wma * 2, p->extradata, p->extradata_size);
        streams[audio] = i;
        return (uint8_t *)config;
    }
    return NULL;
}

// WASM32 layout consumed by video-demux.worker.ts. Copy packet data before
// next_packet is called again. Times are signed microseconds.
struct Sample {
    int audio, key;
    int64_t pts, duration;
    const uint8_t *data;
    int size;
};
const struct Sample *next_packet(void) {
    static struct Sample sample;
    for (;;) {
        av_packet_unref(packet);
        int result = av_read_frame(format, packet);
        if (result == AVERROR_EOF) return NULL;
        if (result < 0 || packet->size > MAX_PACKET - 8) return (void *)1;
        int audio = packet->stream_index == streams[1];
        if (!packet->size || packet->stream_index != streams[audio]) continue;
        AVStream *stream = format->streams[packet->stream_index];
        int64_t pts = packet->pts == AV_NOPTS_VALUE ? packet->dts : packet->pts;
        sample.pts = pts == AV_NOPTS_VALUE ? next_pts[audio] :
                     av_rescale_q(pts, stream->time_base, AV_TIME_BASE_Q);
        sample.duration = av_rescale_q(packet->duration, stream->time_base, AV_TIME_BASE_Q);
        if (sample.duration <= 0 && !audio && stream->avg_frame_rate.num > 0)
            sample.duration = av_rescale_q(1, av_inv_q(stream->avg_frame_rate), AV_TIME_BASE_Q);
        if (sample.duration <= 0) sample.duration = audio ? 20000 : 40000;
        if (sample.duration > 60 * AV_TIME_BASE || sample.pts > INT64_MAX - sample.duration)
            return (void *)1;
        next_pts[audio] = sample.pts + sample.duration;
        sample.audio = audio;
        sample.key = packet->flags & AV_PKT_FLAG_KEY;
        sample.data = packet->data;
        sample.size = packet->size;
        return &sample;
    }
}
