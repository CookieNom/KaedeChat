import { isNativeDesktop, nativeInvoke } from '$lib/platform/native';

export const MiB = 1024 ** 2;
export const maximumMediaMB = isNativeDesktop() ? 8192 : 1024;
export const mediaLimits = [-1, 0, 64, 128, 256, 512, 1024, 2048, 4096, 8192].filter(
  (n) => n <= maximumMediaMB
);
export const mediaAges = [7, 30, 90, 0];
export const preferenceKey = 'kaede.device-media.v1';
export const defaultPreferences = {
  limit: -1,
  days: 30,
  mode: 'auto',
  vvc: false,
  battery: true,
  calls: true,
  metered: false
};
export type Preferences = typeof defaultPreferences;

export function validPreferences(value: Preferences) {
  return (
    Number.isInteger(value.limit) &&
    value.limit >= -1 &&
    value.limit <= maximumMediaMB &&
    mediaAges.includes(value.days) &&
    ['auto', 'demand', 'ahead'].includes(value.mode) &&
    [value.vvc, value.battery, value.calls, value.metered].every((v) => typeof v === 'boolean')
  );
}

export function mediaPreferences(): Preferences {
  try {
    const value = {
      ...defaultPreferences,
      ...JSON.parse(localStorage.getItem(preferenceKey) ?? '{}')
    };
    if (validPreferences(value)) return value;
  } catch {
    /* Private browsing may disable storage. */
  }
  return { ...defaultPreferences };
}

export function mediaBudget(
  desktop: boolean,
  free: number | undefined,
  used: number,
  limit: number,
  paused = false
) {
  const cap = (desktop ? 8192 : 1024) * MiB;
  const automatic =
    free === undefined ? 128 * MiB : Math.floor((free + used) * (desktop ? 0.02 : 0.05));
  const emergency = (desktop ? 2048 : 64) * MiB;
  const stop = (desktop ? 5120 : 128) * MiB;
  const reduce = (desktop ? 10240 : 512) * MiB;
  const space = free ?? Infinity;
  const budget = Math.min(cap, limit < 0 ? automatic : limit * MiB);
  return {
    bytes: space < emergency ? 0 : Math.max(0, Math.min(budget, used + space - emergency)),
    paused: space < stop + (paused ? stop / 5 : 0),
    speculate: free !== undefined && space >= reduce && budget > 0
  };
}

let free: number | undefined;
let checked = 0;
let pending: Promise<void> | undefined;
let paused = false;
export function currentBudget(used: number) {
  const budget = mediaBudget(isNativeDesktop(), free, used, mediaPreferences().limit, paused);
  paused = budget.paused;
  return budget;
}

export async function refreshSpace(force = false) {
  if (!force && Date.now() - checked < 60000) return;
  return (pending ??= (async () => {
    try {
      if (isNativeDesktop())
        free = (await nativeInvoke<number | null>('native_cache_free_bytes')) ?? undefined;
      else {
        const { quota, usage } = await navigator.storage.estimate();
        free = quota === undefined || usage === undefined ? undefined : Math.max(0, quota - usage);
      }
      if (!Number.isFinite(free)) free = undefined;
    } catch {
      free = undefined;
    } finally {
      checked = Date.now();
    }
  })().finally(() => (pending = undefined)));
}
