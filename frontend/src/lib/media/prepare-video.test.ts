// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { prepareVideo, queueVideoPreparation } from './prepare-video';

const state = vi.hoisted(() => ({
  reset: () => {},
  mode: 'auto',
  onCall: false,
  original: vi.fn(),
  save: vi.fn(),
  download: vi.fn()
}));
vi.mock('$lib/api/client', () => ({ api: vi.fn() }));
vi.mock('$lib/voice/active.svelte', () => ({
  activeVoice: {
    session: {
      get connected() {
        return state.onCall;
      }
    }
  }
}));
vi.mock('./authenticated', () => ({ authenticatedMediaBlob: state.download }));
vi.mock('$lib/chat/media-budget', () => ({
  MiB: 1024 ** 2,
  currentBudget: () => ({ speculate: true, bytes: 1024 ** 3 }),
  refreshSpace: () => Promise.resolve(),
  mediaPreferences: () => ({ limit: -1, mode: state.mode, calls: true })
}));
vi.mock('$lib/chat/device-cache', () => ({
  mediaCache: () => ({
    read: async () => undefined,
    readCompleteVideo: state.original,
    save: state.save,
    valid: () => true
  }),
  onCacheReset: (callback: () => void) => {
    state.reset = callback;
    return () => {};
  }
}));

const path = '/media/chat.example/1/original';
let action: ReturnType<typeof prepareVideo>;

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  state.mode = 'auto';
  state.onCall = false;
  state.original.mockResolvedValue(undefined);
  vi.stubGlobal('requestIdleCallback', undefined);
  vi.stubGlobal('navigator', {
    hardwareConcurrency: 2,
    locks: {
      request: (_name: string, _options: unknown, callback: (lock: object) => Promise<void>) =>
        callback({})
    }
  });
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      constructor(private callback: (entries: object[]) => void) {}
      observe() {
        this.callback([{ isIntersecting: true }]);
      }
      disconnect() {}
    }
  );
  vi.stubGlobal(
    'Worker',
    class {
      onmessage?: (event: { data: ArrayBuffer }) => void;
      postMessage() {
        this.onmessage?.({ data: new ArrayBuffer(128) });
      }
      terminate() {}
    }
  );
  action = prepareVideo(document.createElement('div'), { path, size: 512 });
  queueVideoPreparation(path);
});
afterEach(() => {
  action?.destroy();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it('retries a visible video when the original finishes caching after the first idle check', async () => {
  await vi.advanceTimersByTimeAsync(5000);
  expect(state.original).toHaveBeenCalledOnce();
  expect(state.save).not.toHaveBeenCalled();
  state.original.mockResolvedValue(new ArrayBuffer(512));
  await vi.advanceTimersByTimeAsync(10000);
  expect(state.save).toHaveBeenCalledOnce();
  expect(state.download).not.toHaveBeenCalled();
});

it('retains an eligible visible video after another message is edited', async () => {
  state.reset();
  state.original.mockResolvedValue(new ArrayBuffer(512));
  await vi.advanceTimersByTimeAsync(5000);
  expect(state.save).toHaveBeenCalledOnce();
});

it('does not keep downloading a failed source each time the app is idle', async () => {
  state.mode = 'ahead';
  state.download.mockRejectedValueOnce(new Error('Unavailable'));
  await vi.advanceTimersByTimeAsync(30000);
  expect(state.download).toHaveBeenCalledOnce();
});

it('interrupts a background download when a call starts and resumes when idle', async () => {
  state.mode = 'ahead';
  let signal: AbortSignal | undefined;
  state.download
    .mockImplementationOnce(
      (_source, _size, abort: AbortSignal) =>
        new Promise((_resolve, reject) => {
          signal = abort;
          abort.addEventListener('abort', () => reject(abort.reason));
        })
    )
    .mockResolvedValueOnce(new Blob(['video']));
  await vi.advanceTimersByTimeAsync(5000);
  expect(signal?.aborted).toBe(false);
  state.onCall = true;
  await vi.advanceTimersByTimeAsync(5000);
  expect(signal?.aborted).toBe(true);
  expect(state.save).not.toHaveBeenCalled();
  state.onCall = false;
  await vi.advanceTimersByTimeAsync(5000);
  expect(state.save).toHaveBeenCalledOnce();
});
