import { api } from '$lib/api/client';
import { mediaCache, mightHavePreparedMedia, onCacheReset } from '$lib/chat/device-cache';
import { mediaPreferences, currentBudget, refreshSpace, MiB } from '$lib/chat/media-budget';
import { activeVoice } from '$lib/voice/active.svelte';
import { authenticatedMediaBlob } from './authenticated';
import { trackMediaBlob } from './content-revocation';

type Candidate = { path: string; size?: number };
type Battery = { charging: boolean; level: number };
type Device = Navigator & {
  deviceMemory?: number;
  connection?: { saveData?: boolean; type?: string; effectiveType?: string };
  getBattery?: () => Promise<Battery>;
};
const variant = 'prepared-avc-aac-sdr-720-v1';
const candidates = new Map<Element, Candidate>();
// A message edit or preference change fences ongoing work. Keep the codec
// decision for mounted players, then recheck authorization before retrying.
const pending = new Map<string, { misses: number; next: number }>();
const retryDelays = [5000, 20000, 60000];
let running: AbortController | undefined;
let timer: ReturnType<typeof setTimeout> | undefined;
let lastInteraction = 0;
let battery: Battery | undefined;
let observing = false;

function interrupt() {
  lastInteraction = Date.now();
  running?.abort();
}
function reset() {
  interrupt();
  for (const job of pending.values()) {
    job.misses = 0;
    job.next = 0;
  }
}
function allowed() {
  const prefs = mediaPreferences();
  const device = navigator as Device;
  const network = device.connection;
  const call = activeVoice.session;
  return (
    prefs.limit &&
    prefs.mode !== 'demand' &&
    !document.hidden &&
    Date.now() - lastInteraction > 3500 &&
    !(
      call?.screen ||
      call?.screenPending ||
      (prefs.calls && (call?.connected || call?.connecting))
    ) &&
    !(prefs.battery && battery && (!battery.charging || battery.level < 0.2)) &&
    !(
      network?.saveData ||
      (!prefs.metered && (network?.type === 'cellular' || network?.effectiveType?.includes('2g')))
    ) &&
    !document.querySelector('[data-software-playing="true"]') &&
    ![...document.querySelectorAll('video,audio')].some(
      (media) => !(media as HTMLMediaElement).paused
    ) &&
    currentBudget(0).speculate
  );
}
function convert(blob: Blob, signal: AbortSignal) {
  return new Promise<ArrayBuffer | null>((resolve, reject) => {
    signal.throwIfAborted();
    const worker = new Worker(new URL('./prepare-video.worker.ts', import.meta.url), {
      type: 'module'
    });
    const stop = () => {
      clearTimeout(timeout);
      signal.removeEventListener('abort', stop);
      worker.terminate();
      resolve(null);
    };
    const timeout = setTimeout(stop, 120000);
    signal.addEventListener('abort', stop, { once: true });
    worker.onerror = () => {
      reject(new Error('Video preparation failed'));
      stop();
    };
    worker.onmessage = ({ data }) => {
      resolve(data);
      stop();
    };
    worker.postMessage(blob);
  });
}
async function run(signal: AbortSignal) {
  await refreshSpace();
  if (!allowed() || signal.aborted) return;
  const prefs = mediaPreferences();
  const device = navigator as Device;
  if (prefs.mode === 'auto' && device.hardwareConcurrency > 4 && (device.deviceMemory ?? 8) > 4)
    return;
  for (const { path, size } of [...candidates.values()]) {
    const job = pending.get(path);
    if (
      !job ||
      job.next > Date.now() ||
      !size ||
      size > Math.min(currentBudget(0).bytes / 4, 32 * MiB)
    )
      continue;
    const cache = mediaCache(path, api);
    if (!cache) continue;
    if (await cache.read(variant)) {
      pending.delete(path);
      continue;
    }
    if (signal.aborted || !allowed() || !cache.valid()) return;
    const original = await cache.readCompleteVideo();
    if (signal.aborted || !allowed() || !cache.valid()) return;
    if (!original && prefs.mode === 'auto') {
      // Range writes may still be in flight while the preview is visible.
      const delay = retryDelays[job.misses++];
      if (delay) job.next = Date.now() + delay;
      else pending.delete(path);
      continue;
    }
    let bytes: ArrayBuffer | null;
    try {
      const blob = original
        ? new Blob([original])
        : await authenticatedMediaBlob({ path, contentType: 'video/*' }, size, signal);
      if (signal.aborted || !allowed() || !cache.valid()) return;
      bytes = await convert(blob, signal);
    } catch {
      // A broken source or unavailable worker must not trigger repeated downloads.
      if (!signal.aborted) pending.delete(path);
      return;
    }
    if (signal.aborted || !allowed() || !cache.valid()) return;
    pending.delete(path);
    if (bytes && bytes.byteLength <= 32 * MiB) await cache.save(bytes, variant, true);
    return;
  }
}
async function schedule() {
  if (running || !candidates.size || !pending.size || !navigator.locks) return;
  running = new AbortController();
  const signal = running.signal;
  try {
    await navigator.locks.request(
      'kaede-video-preparation',
      { ifAvailable: true },
      async (lock) => {
        if (!lock) return;
        // A call can start or the network can change while the source is
        // downloading. Apply the same guards throughout the whole job.
        const guard = setInterval(() => {
          if (!allowed()) running?.abort();
        }, 500);
        try {
          await run(signal);
        } finally {
          clearInterval(guard);
        }
      }
    );
  } catch {
    /* Always retain the foreground playback path. */
  } finally {
    running = undefined;
  }
}
const events = ['keydown', 'pointerdown', 'wheel', 'play', 'seeking', 'visibilitychange'];
let unsubscribe: (() => void) | undefined;
function sync() {
  if (observing === !!candidates.size) return;
  observing = !!candidates.size;
  if (observing) {
    unsubscribe = onCacheReset(reset);
    void (navigator as Device)
      .getBattery?.()
      .then((value) => (battery = value))
      .catch(() => undefined);
    for (const event of events)
      document.addEventListener(event, interrupt, { capture: true, passive: true });
    lastInteraction = Date.now();
    timer = setInterval(() => {
      if (typeof requestIdleCallback === 'function') requestIdleCallback(() => void schedule());
      else void schedule();
    }, 5000);
  } else {
    interrupt();
    unsubscribe?.();
    for (const event of events) document.removeEventListener(event, interrupt, true);
    clearInterval(timer);
  }
}
export function prepareVideo(node: HTMLElement, source: Candidate | null | undefined) {
  if (typeof IntersectionObserver === 'undefined' || typeof Worker === 'undefined') return;
  let visible = false;
  function update(next: Candidate | null | undefined) {
    source = next;
    const previous = candidates.get(node);
    if (visible && source) candidates.set(node, source);
    else candidates.delete(node);
    if (previous && previous.path !== candidates.get(node)?.path) {
      if (
        previous.path !== source?.path &&
        ![...candidates.values()].some((item) => item.path === previous.path)
      )
        pending.delete(previous.path);
      interrupt();
    }
    sync();
  }
  const observer = new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    update(source);
  });
  observer.observe(node);
  return {
    update,
    destroy() {
      observer.disconnect();
      update(null);
    }
  };
}
export function queueVideoPreparation(path: string) {
  if (!mediaCache(path, api)) return;
  if (pending.size >= 256) pending.delete(pending.keys().next().value!);
  pending.set(path, { misses: 0, next: 0 });
}

export function preparedPlayback(path: string): Promise<Blob | null> | null {
  if (!mightHavePreparedMedia()) return null;
  const cache = mediaCache(path, api);
  if (!cache) return null;
  return cache
    .read(variant)
    .then((bytes) =>
      bytes ? trackMediaBlob(new Blob([bytes], { type: 'video/mp4' }), path) : null
    );
}
