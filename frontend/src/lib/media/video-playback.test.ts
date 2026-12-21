import type { VideoSample } from 'mediabunny';
import { afterEach, expect, it, vi } from 'vitest';
import { softwareFrame } from './video-decoders';
import {
  playbackWithFallback,
  supportsHardware,
  PresentationClock,
  VideoPacing
} from './video-playback';

afterEach(() => vi.unstubAllGlobals());

function frame(timestamp: number) {
  return { timestamp, close: vi.fn() } as unknown as VideoSample;
}

it('keeps the I420 planes and timing when a WebView rejects buffer transfer', async () => {
  vi.stubGlobal(
    'VideoFrame',
    class {
      constructor() {
        throw new DOMException('Transfer unsupported', 'DataCloneError');
      }
    }
  );
  const pixels = new Uint8Array(16 + 6).subarray(16);
  pixels.set([16, 80, 128, 235, 105, 220]);
  const sample = softwareFrame(pixels, 2, 2, 1.25, 0.04);
  try {
    const copy = new Uint8Array(6);
    await sample.copyTo(copy);
    expect(copy).toEqual(pixels);
    expect(sample.timestamp).toBe(1.25);
    expect(sample.duration).toBe(0.04);
  } finally {
    sample.close();
  }
});

it('checks the actual stream profile and dimensions and handles unsupported WebCodecs', async () => {
  const config = { codec: 'hvc1.2.4.L153.B0', codedWidth: 1170, codedHeight: 2532 };
  const isConfigSupported = vi
    .fn()
    .mockResolvedValueOnce({ supported: true })
    .mockRejectedValueOnce(new Error('Unsupported'));
  vi.stubGlobal('VideoDecoder', { isConfigSupported });
  expect(await supportsHardware(config)).toBe(true);
  expect(isConfigSupported).toHaveBeenCalledWith({
    ...config,
    hardwareAcceleration: 'prefer-hardware'
  });
  expect(await supportsHardware(config)).toBe(false);
  vi.stubGlobal('VideoDecoder', undefined);
  expect(await supportsHardware(config)).toBe(false);
});

it('resumes a failed decoder at the last timestamp, closes overlapping frames and keeps the working backend for seeks', async () => {
  const overlap = frame(1.25);
  const fallback = {
    getSample: vi.fn(async () => frame(2)),
    samples: vi.fn(async function* (_at: number) {
      yield overlap;
      yield frame(1.5);
    })
  };
  const playback = playbackWithFallback(
    [
      {
        getSample: async () => null,
        async *samples() {
          yield frame(1.25);
          throw new Error('Device lost');
        }
      },
      fallback
    ],
    new AbortController().signal
  );
  const timestamps = [];
  for await (const sample of playback.samples(1)) timestamps.push(sample.timestamp);
  expect(timestamps).toEqual([1.25, 1.5]);
  expect(fallback.samples).toHaveBeenCalledWith(1.25);
  expect(overlap.close).toHaveBeenCalledOnce();
  await playback.getSample(2);
  expect(fallback.getSample).toHaveBeenCalledWith(2);
});

it('does not retry revoked media or swallow the final decoder error', async () => {
  const controller = new AbortController();
  const getSample = vi.fn().mockRejectedValue(new Error('No decoder'));
  const samples = vi.fn();
  const playback = playbackWithFallback(
    [
      { getSample: async () => null, samples },
      { getSample, samples }
    ],
    controller.signal
  );
  await expect(playback.getSample(0)).rejects.toThrow('No decoder');
  controller.abort();
  await expect(playback.getSample(0)).rejects.toMatchObject({ name: 'AbortError' });
  expect(getSample).toHaveBeenCalledOnce();
});

it('responds to sustained transfer pressure and waits for stable headroom before restoring quality', () => {
  const pacing = new VideoPacing();
  let pts = 0;
  pacing.observe(pts, 500);
  const deliver = (count: number, duration: number, cost: number) => {
    for (let i = 0; i < count; i++) pacing.observe((pts += duration), cost);
  };
  deliver(9, 16667, 20);
  expect(pacing.tier).toBe(1);
  // Reconfiguring the scaler is expensive once, not on each picture.
  deliver(1, 16667, 750);
  deliver(24, 16667, 12);
  expect(pacing.tier).toBe(1);
  deliver(24, 16667, 19);
  expect(pacing.tier).toBe(2);
  deliver(16, 33334, 10);
  expect(pacing.tier).toBe(2);
  deliver(72, 33334, 10);
  expect(pacing.tier).toBe(1);
});

it.each([
  [50, 1],
  [80, 2]
])('selects a smaller output for 24 fps frames taking %i ms', (cost, tier) => {
  const pacing = new VideoPacing();
  for (let i = 0; i < 10; i++) pacing.observe(i * 41667, cost);
  expect(pacing.tier).toBe(tier);
});

it.each([30, 60])(
  'presents %i fps evenly despite audio clock jitter and relocks after a stall',
  (fps) => {
    const clock = new PresentationClock();
    const frames = Array.from({ length: 120 }, (_, i) => {
      const audio = i / 60 + (i % 2 ? -0.003 : 0.003);
      return Math.floor(clock.sample((i * 1000) / 60, audio) * fps);
    });
    expect(frames).toEqual(frames.map((_, i) => Math.floor((i * fps) / 60)));
    expect(clock.sample(5000, 2.3)).toBe(2.3);
  }
);
