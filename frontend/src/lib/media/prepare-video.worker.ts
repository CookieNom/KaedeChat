import { BufferSource, BufferTarget, Input, Output, Mp4OutputFormat, Conversion } from 'mediabunny';
import { enableHevcFallback, registerVideoDecoders, supportedVideoFormats } from './video-decoders';
import { supportsHardware } from './video-playback';

async function prepare(blob: Blob) {
  const input = new Input({
    source: new BufferSource(await blob.arrayBuffer()),
    formats: supportedVideoFormats
  });
  try {
    const video = await input.getPrimaryVideoTrack();
    if (!video || (await video.hasHighDynamicRange())) return;
    const duration = (await input.getDurationFromMetadata()) ?? (await input.computeDuration());
    const width = await video.getDisplayWidth(),
      height = await video.getDisplayHeight();
    if (!(duration > 0 && duration <= 90 && width * height <= 4096 * 2304)) return;
    const scale = Math.min(1, 1280 / Math.max(width, height), 720 / Math.min(width, height));
    const convert = async () => {
      const target = new BufferTarget();
      const conversion = await Conversion.init({
        input,
        output: new Output({ format: new Mp4OutputFormat(), target }),
        video: {
          codec: 'avc',
          width: 2 * Math.floor((width * scale) / 2),
          height: 2 * Math.floor((height * scale) / 2),
          fit: 'contain',
          bitrate: 1800000,
          forceTranscode: true
        },
        audio: { codec: 'aac' },
        showWarnings: false
      });
      if (!conversion.isValid || conversion.discardedTracks.length) return;
      await conversion.execute();
      return target.buffer;
    };
    // Each job owns a fresh worker. Give WebCodecs the first attempt before
    // registering custom decoders, without changing the encoder preference.
    if (await supportsHardware(await video.getDecoderConfig().catch(() => null))) {
      const result = await convert().catch(() => null);
      if (result) return result;
    }
    await registerVideoDecoders();
    if ((await video.getCodec()) === 'hevc' && !(await video.canDecode())) enableHevcFallback();
    return await convert();
  } finally {
    input.dispose();
  }
}

self.onmessage = async ({ data }: MessageEvent<Blob>) => {
  const result = await prepare(data).catch(() => null);
  self.postMessage(result, { transfer: result ? [result] : [] });
};
