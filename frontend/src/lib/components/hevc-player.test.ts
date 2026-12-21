// @vitest-environment happy-dom
import { flushSync, mount, unmount } from 'svelte';
import { expect, it, vi } from 'vitest';
import type { HevcClip } from '$lib/media/hevc';
import HevcPlayer from './HevcPlayer.svelte';

it.each([false, true])(
  'holds the audio clock during starvation and presents the last frame (viewer=%s)',
  async (viewer) => {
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
    const late = [frame(0.91), frame(0.94), frame(0.97)];
    let release!: () => void;
    const stalled = new Promise<void>((resolve) => {
      release = resolve;
    });
    let drained = false;
    let opened = 0;
    const getSample = vi.fn(async () => frame(0));
    const clip = {
      duration: 1,
      firstFrame: 0,
      offset: 0,
      video: {
        getSample,
        async *samples() {
          opened++;
          yield frame(0);
          yield frame(0.31);
          await stalled;
          yield* late;
          drained = true;
        }
      }
    } as unknown as HevcClip;
    const ready = vi.fn();
    const failed = vi.fn();
    const player = mount(HevcPlayer, {
      target: document.body,
      props: { clip, viewer, label: 'Video', onready: ready, onfailure: failed }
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
      const heldAt = now;
      now = 2;
      next(0);
      expect(close).not.toHaveBeenCalled();
      now = heldAt;
      release();
      await vi.waitFor(() => expect(drained).toBe(true));
      next(0);
      expect(resume).toHaveBeenCalledTimes(2);
      now = 2;
      next(0);
      expect(suspend).toHaveBeenCalledTimes(2);
      // All remaining frames are overdue. Give each its own refresh and
      // keep scheduled audio suspended until the backlog has drained.
      expect(late[0].draw).toHaveBeenCalledOnce();
      expect(late[1].draw).not.toHaveBeenCalled();
      expect(close).not.toHaveBeenCalled();
      next(0);
      expect(late[1].draw).toHaveBeenCalledOnce();
      expect(late[2].draw).not.toHaveBeenCalled();
      next(0);
      expect(late[2].draw).toHaveBeenCalledOnce();
      for (const sample of late) expect(sample.close).toHaveBeenCalledOnce();
      expect(close).toHaveBeenCalledOnce();
      expect(getSample).toHaveBeenCalledTimes(viewer ? 0 : 1);
      expect(opened).toBe(1);
      expect(failed).not.toHaveBeenCalled();
    } finally {
      await unmount(player);
      vi.unstubAllGlobals();
    }
  }
);

it('releases an unused viewer decoder and preview frame after the warm interval', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  const close = vi.fn();
  const release = vi.fn();
  const ready = vi.fn();
  const clip = {
    duration: 1,
    firstFrame: 0,
    offset: 0,
    video: {
      async *samples() {
        try {
          for (const timestamp of [0, 0.2, 0.4, 0.6])
            yield {
              timestamp,
              codedWidth: 16,
              codedHeight: 16,
              displayWidth: 16,
              displayHeight: 16,
              draw: vi.fn(),
              close
            };
        } finally {
          release();
        }
      }
    }
  } as unknown as HevcClip;
  const player = mount(HevcPlayer, {
    target: document.body,
    props: { clip, viewer: true, label: 'Video', onready: ready, onfailure: vi.fn() }
  });
  try {
    flushSync();
    await vi.advanceTimersByTimeAsync(0);
    expect(ready).toHaveBeenCalledOnce();
    expect(close).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(10000);
    expect(close).toHaveBeenCalledTimes(3);
    expect(release).toHaveBeenCalledOnce();
  } finally {
    await unmount(player);
    vi.useRealTimers();
  }
});
