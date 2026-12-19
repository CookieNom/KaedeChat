import { AudioSample, type VideoSample } from 'mediabunny';
import { mediaPreferences } from '$lib/chat/media-budget';
import { authenticatedMediaBlob } from './authenticated';
import { assertMediaAvailable } from './content-revocation';
import { playbackWithFallback } from './video-playback';
import { hasNativeDecoder, registerVideoDecoders, Session, softwareFrame } from './video-decoders';
import type { LegacyFile, LegacyTrack } from './video-demux.worker';

// Wire ID from desktop/tool/hevc/codecs.h. Only the FFmpeg demuxer emits VVC.
const vvcId = 25;
function playbackAllowed(track: LegacyTrack) {
  return track.config[0] !== vvcId || mediaPreferences().vvc;
}

function demux(bytes: ArrayBuffer, signal: AbortSignal) {
  return new Promise<LegacyFile | null>((resolve) => {
    signal.throwIfAborted();
    const worker = new Worker(new URL('./video-demux.worker.ts', import.meta.url), {
      type: 'module'
    });
    const stop = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', stop);
      worker.terminate();
      resolve(null);
    };
    const timer = setTimeout(stop, 20000);
    signal.addEventListener('abort', stop, { once: true });
    worker.onerror = stop;
    worker.onmessage = ({ data }: MessageEvent<LegacyFile | null>) => {
      resolve(data);
      stop();
    };
    worker.postMessage(bytes, [bytes]);
  });
}

async function* samples(track: LegacyTrack, at: number, signal: AbortSignal, software = false) {
  const frames: { data: Uint8Array; a: number; b: number; timestamp: number }[] = [];
  const session = new Session((data, a, b, pts) =>
    frames.push({ data, a, b, timestamp: pts / 1e6 })
  );
  try {
    signal.throwIfAborted();
    if (!playbackAllowed(track)) throw new Error('H.266 playback disabled');
    await session.start(track.config.slice(), software);
    let first = 0;
    for (let i = 0; i < track.packets.length; i++) {
      const packet = track.packets[i];
      if (packet.key && packet.timestamp <= at) first = i;
    }
    for (let i = first; i < track.packets.length; i++) {
      signal.throwIfAborted();
      await session.decode(track.packets[i]);
      while (frames.length) yield frames.shift()!;
    }
    await session.flush();
    yield* frames;
  } finally {
    await session.close();
  }
}

// Only use this bounded, in-memory fallback after native playback and the
// range-based demuxer have failed. Never download a large legacy movie here.
export async function openLegacy(path: string, size: number | undefined, signal: AbortSignal) {
  const limit = 32 << 20;
  if (size && size > limit) return null;
  signal.throwIfAborted();
  assertMediaAvailable(path);
  const blob = path.startsWith('blob:')
    ? await (await fetch(path, { signal })).blob()
    : size
      ? await authenticatedMediaBlob({ path, contentType: 'video/*' }, size, signal)
      : null;
  if (!blob || blob.size > limit) return null;
  const file = await demux(await blob.arrayBuffer(), signal);
  if (!file) return null;
  if (!playbackAllowed(file.video)) return 'vvc-disabled' as const;
  await registerVideoDecoders();
  signal.throwIfAborted();
  const { video, audio, duration } = file;
  function backend(software: boolean) {
    return {
      async *samples(at: number) {
        for await (const { data, a, b, timestamp } of samples(video, at, signal, software)) {
          if (timestamp + 0.04 < at) continue;
          yield softwareFrame(data, a, b, timestamp);
        }
      },
      async getSample(at: number) {
        let previous: VideoSample | null = null;
        for await (const { data, a, b, timestamp } of samples(video, at, signal, software)) {
          if (timestamp > at && previous) return previous;
          previous?.close();
          previous = softwareFrame(data, a, b, timestamp);
          if (timestamp >= at) return previous;
        }
        return previous;
      }
    };
  }
  return {
    duration,
    offset: 0,
    firstFrame: video.packets[0].timestamp,
    dispose: () => {
      video.packets.length = 0;
      if (audio) audio.packets.length = 0;
    },
    video: playbackWithFallback(
      hasNativeDecoder() ? [backend(false), backend(true)] : [backend(false)],
      signal
    ),
    audio: audio
      ? {
          async *buffers(at: number) {
            for await (const { data, a, b, timestamp } of samples(audio, at, signal)) {
              const sample = new AudioSample({
                data,
                format: 'f32',
                sampleRate: a,
                numberOfChannels: b,
                timestamp
              });
              try {
                yield { buffer: sample.toAudioBuffer(), timestamp };
              } finally {
                sample.close();
              }
            }
          }
        }
      : null
  };
}
