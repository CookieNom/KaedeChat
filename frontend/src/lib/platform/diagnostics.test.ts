import { afterEach, expect, it, vi } from 'vitest';
import { desktopDiagnostics } from './diagnostics.svelte';

afterEach(() => {
  desktopDiagnostics.dispose();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('reports visible frame stalls and excludes time spent with the window hidden', async () => {
  const requestFrame = vi.fn<(callback: FrameRequestCallback) => number>().mockReturnValue(1);
  const page = Object.assign(new EventTarget(), { visibilityState: 'visible' });
  vi.stubGlobal('document', page);
  vi.stubGlobal(
    'window',
    Object.assign(new EventTarget(), {
      __TAURI__: { core: { invoke: vi.fn().mockResolvedValue({ enabled: true }) } },
      location: { pathname: '/home' },
      requestAnimationFrame: requestFrame
    })
  );
  const record = vi.spyOn(desktopDiagnostics, 'record');
  await desktopDiagnostics.initialize();
  const frame = (time: number) => requestFrame.mock.lastCall![0](time);
  frame(0);
  frame(16);
  page.visibilityState = 'hidden';
  page.dispatchEvent(new Event('visibilitychange'));
  page.visibilityState = 'visible';
  page.dispatchEvent(new Event('visibilitychange'));
  frame(60_000);
  for (let now = 60_016; now <= 75_008; now += 16) frame(now);
  expect(record).not.toHaveBeenCalled();

  frame(75_408);
  for (let now = 75_424; now <= 90_016; now += 16) frame(now);
  expect(record).toHaveBeenCalledExactlyOnceWith(
    'render',
    'frame.freeze',
    expect.objectContaining({
      freeze_frames: 1,
      max_frame_ms: 400
    }),
    'warn'
  );
});
