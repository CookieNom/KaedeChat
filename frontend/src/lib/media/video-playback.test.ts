import type { VideoSample } from 'mediabunny';
import { afterEach, expect, it, vi } from 'vitest';
import { playbackWithFallback, supportsHardware } from './video-playback';

afterEach(() => vi.unstubAllGlobals());

function frame(timestamp: number) {
  return { timestamp, close: vi.fn() } as unknown as VideoSample;
}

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
