import type { VideoSample } from 'mediabunny';

interface Playback {
  getSample(at: number): Promise<VideoSample | null>;
  samples(at: number): AsyncIterable<VideoSample>;
}

// A positive WebCodecs probe doesn't guarantee the driver can decode the
// bitstream. Retry from the last presentation timestamp, once per backend,
// and remember the working decoder for subsequent seeks in this clip only.
export function playbackWithFallback(backends: Playback[], signal: AbortSignal): Playback {
  let preferred = 0;
  function retry(index: number, error: unknown) {
    signal.throwIfAborted();
    if (index + 1 >= backends.length) throw error;
    preferred = Math.max(preferred, index + 1);
  }
  return {
    async getSample(at) {
      for (let index = preferred; ; index++) {
        signal.throwIfAborted();
        try {
          const sample = await backends[index].getSample(at);
          if (sample || index === backends.length - 1) return sample;
        } catch (error) {
          retry(index, error);
          continue;
        }
        retry(index, new Error('No video frame'));
      }
    },
    async *samples(at) {
      let last: number | undefined;
      for (let index = preferred; ; index++) {
        signal.throwIfAborted();
        try {
          for await (const sample of backends[index].samples(last ?? at)) {
            if (last !== undefined && sample.timestamp <= last) {
              sample.close();
              continue;
            }
            last = sample.timestamp;
            yield sample;
          }
          if (last !== undefined || index === backends.length - 1) return;
          throw new Error('No video frames');
        } catch (error) {
          retry(index, error);
        }
      }
    }
  };
}

export async function supportsHardware(config: VideoDecoderConfig | null) {
  if (!config || typeof VideoDecoder === 'undefined') return false;
  try {
    const result = await VideoDecoder.isConfigSupported({
      ...config,
      hardwareAcceleration: 'prefer-hardware'
    });
    return result.supported === true;
  } catch {
    return false;
  }
}
