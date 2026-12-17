import {
  AudioBufferSink,
  CustomSource,
  Input,
  UnsupportedInputFormatError,
  UrlSource,
  VideoSampleSink
} from 'mediabunny';
import { enableHevcFallback, registerVideoDecoders, supportedVideoFormats } from './video-decoders';
import { fetchVideoRange } from './authenticated';
import { assertMediaAvailable } from './content-revocation';
export { registerVideoDecoders, supportedVideoFormats } from './video-decoders';
function sourceFor(path: string, size: number | undefined, signal: AbortSignal) {
  if (!size || path.startsWith('blob:')) {
    return new UrlSource(path, { getRetryDelay: () => null, maxCacheSize: 8 << 20 });
  }
  let full: Uint8Array | undefined;
  return new CustomSource({
    getSize: () => size,
    prefetchProfile: 'network',
    async read(start, end) {
      assertMediaAvailable(path);
      signal.throwIfAborted();
      if (full) return full.subarray(start, end);
      const response = await fetchVideoRange(path, start, end, size, signal);
      if (response.length === size) {
        full = response;
        return full.subarray(start, end);
      }
      return response;
    }
  });
}

export async function openHevc(
  path: string,
  size: number | undefined,
  signal: AbortSignal,
  hevcOnly = false
) {
  signal.throwIfAborted();
  assertMediaAvailable(path);
  const legacy = async () => {
    if (hevcOnly || signal.aborted) return null;
    const { openLegacy } = await import('./video-legacy');
    return openLegacy(path, size, signal);
  };
  const input = new Input({
    source: sourceFor(path, size, signal),
    formats: supportedVideoFormats
  });
  signal.addEventListener('abort', () => input.dispose(), { once: true });
  try {
    const track = await input.getPrimaryVideoTrack();
    if (!track || (hevcOnly && (await track.getCodec()) !== 'hevc')) {
      input.dispose();
      return legacy();
    }
    await registerVideoDecoders();
    if (!(await track.canDecode())) {
      if ((await track.getCodec()) === 'hevc') enableHevcFallback();
      if (!(await track.canDecode())) {
        input.dispose();
        return legacy();
      }
    }
    const end = (await input.getDurationFromMetadata()) ?? (await input.computeDuration());
    const firstFrame = await track.getFirstTimestamp();
    const audio = await input.getPrimaryAudioTrack().catch(() => null);
    // Broadcast streams often start at a large nonzero timestamp.
    const offset = Math.max(
      0,
      Math.min(
        firstFrame,
        audio ? await audio.getFirstTimestamp().catch(() => firstFrame) : firstFrame
      )
    );
    const duration = end - offset;
    if (!Number.isFinite(duration) || duration <= 0) {
      input.dispose();
      return legacy();
    }
    signal.throwIfAborted();
    return {
      dispose: () => input.dispose(),
      video: new VideoSampleSink(track),
      audio:
        audio && (await audio.canDecode().catch(() => false)) ? new AudioBufferSink(audio) : null,
      firstFrame,
      offset,
      duration
    };
  } catch (error) {
    input.dispose();
    if (error instanceof UnsupportedInputFormatError) return legacy();
    throw error;
  }
}
export type HevcClip = Exclude<Awaited<ReturnType<typeof openHevc>>, null | 'vvc-disabled'>;
