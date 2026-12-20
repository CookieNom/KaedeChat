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

// Compare only active decoder + transport time with presentation time. The
// consumer deliberately stops asking for packets while its buffer is full.
export class VideoPacing {
  tier = 0;
  private start?: number;
  private busy = 0;
  private headroom = 0;
  private samples = 0;
  observe(ptsUs: number, elapsedMs: number) {
    if (this.start === undefined || ptsUs < this.start) {
      this.start = ptsUs;
      this.busy = 0;
      return;
    }
    this.samples++;
    this.busy += elapsedMs;
    const span = (ptsUs - this.start) / 1000;
    if (span < 300) return;
    const load = this.busy / span;
    this.headroom = load < 0.38 ? this.headroom + span : 0;
    const previous = this.tier;
    // Tier one keeps full resolution and limits output to about 30 fps.
    // Lower-rate sources need the spatial reduction of tier two instead.
    if (load > 0.95) {
      const skipFirst = !this.tier && (load > 1.6 || (this.samples * 1000) / span < 40);
      this.tier = Math.min(3, this.tier + (skipFirst ? 2 : 1));
    } else if (this.headroom >= 2500) {
      this.tier = Math.max(0, this.tier - 1);
      this.headroom = 0;
    }
    // A resize can rebuild FFmpeg's HDR lookup table. Exclude that one-time
    // setup from the next window or every switch can trigger another.
    this.samples = 0;
    this.start = previous === this.tier ? ptsUs : undefined;
    this.busy = 0;
  }
}
