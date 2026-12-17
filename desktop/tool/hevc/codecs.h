// Wire order is shared with video-decoders.ts. Both FFmpeg modules use the
// same allow-list. Do not allow arbitrary decoder lookup from a packet.
static const struct {
    enum AVCodecID id;
    const char *name;
} codecs[] = {
    {AV_CODEC_ID_HEVC, "hevc"}, {AV_CODEC_ID_H264, "h264"},
    {AV_CODEC_ID_AV1, "libdav1d"}, {AV_CODEC_ID_VP8, "vp8"},
    {AV_CODEC_ID_VP9, "vp9"}, {AV_CODEC_ID_PRORES, "prores"},
    {AV_CODEC_ID_MPEG4, "mpeg4"}, {AV_CODEC_ID_MPEG2VIDEO, "mpeg2video"},
    {AV_CODEC_ID_WMV1, "wmv1"}, {AV_CODEC_ID_WMV2, "wmv2"},
    {AV_CODEC_ID_WMV3, "wmv3"}, {AV_CODEC_ID_VC1, "vc1"},
    {AV_CODEC_ID_H263, "h263"}, {AV_CODEC_ID_AAC, "aac"},
    {AV_CODEC_ID_OPUS, "opus"}, {AV_CODEC_ID_VORBIS, "vorbis"},
    {AV_CODEC_ID_AC3, "ac3"}, {AV_CODEC_ID_EAC3, "eac3"},
    {AV_CODEC_ID_MP3, "mp3float"}, {AV_CODEC_ID_FLAC, "flac"},
    {AV_CODEC_ID_FLV1, "flv"}, {AV_CODEC_ID_MP2, "mp2float"},
    {AV_CODEC_ID_WMAV1, "wmav1"}, {AV_CODEC_ID_WMAV2, "wmav2"},
    {AV_CODEC_ID_PCM_S16LE, "pcm_s16le"}, {AV_CODEC_ID_VVC, "vvc"}
};
