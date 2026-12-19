// @vitest-environment happy-dom
import { flushSync, mount, unmount } from 'svelte';
import { expect, it, vi } from 'vitest';
import type { HevcClip } from '$lib/media/hevc';
import HevcPlayer from './HevcPlayer.svelte';

it('holds the audio clock during decoder starvation and presents the delayed final frame', async () => {
  let now = 0;
  let next!: FrameRequestCallback;
  const suspend = vi.fn(async () => {});
  const resume = vi.fn(async () => {});
  const close = vi.fn(async () => {});
  vi.stubGlobal(
    'AudioContext',
    class {
      get currentTime() {
        return now;
      }
      createGain() {
        return { gain: {}, connect() {} };
      }
      suspend = suspend;
      resume = resume;
      close = close;
    }
  );
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    next = callback;
    return 1;
  });

  const frame = (timestamp: number) => ({
    timestamp,
    duration: 0.03,
    displayWidth: 16,
    displayHeight: 16,
    codedWidth: 16,
    codedHeight: 16,
    draw: vi.fn(),
    close: vi.fn()
  });
  const last = frame(0.97);
  let release!: () => void;
  const stalled = new Promise<void>((resolve) => {
    release = resolve;
  });
  let drained = false;
  const clip = {
    duration: 1,
    firstFrame: 0,
    offset: 0,
    video: {
      getSample: async () => frame(0),
      async *samples() {
        yield frame(0);
        yield frame(0.31);
        await stalled;
        yield last;
        drained = true;
      }
    }
  } as unknown as HevcClip;
  const ready = vi.fn();
  const failed = vi.fn();
  const player = mount(HevcPlayer, {
    target: document.body,
    props: { clip, label: 'Video', onready: ready, onfailure: failed }
  });
  try {
    flushSync();
    await vi.waitFor(() => expect(ready).toHaveBeenCalled());
    document.querySelector<HTMLButtonElement>('.picture')!.click();
    await vi.waitFor(
      () => {
        now += 0.1;
        next(0);
        expect(suspend).toHaveBeenCalledOnce();
      },
      { interval: 5 }
    );
    // Even if the clock reaches the reported duration, decoding is incomplete.
    now = 2;
    next(0);
    expect(close).not.toHaveBeenCalled();
    release();
    await vi.waitFor(() => expect(drained).toBe(true));
    next(0);
    expect(resume).toHaveBeenCalledTimes(2);
    expect(last.draw).toHaveBeenCalledOnce();
    expect(last.close).toHaveBeenCalledOnce();
    expect(close).toHaveBeenCalledOnce();
    expect(failed).not.toHaveBeenCalled();
  } finally {
    await unmount(player);
    vi.unstubAllGlobals();
  }
});
