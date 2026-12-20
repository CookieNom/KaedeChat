import { api, ApiError } from '$lib/api/client';
import { onCacheReset } from './device-cache';

export interface LinkPreview {
  url: string;
  title: string | null;
  description: string | null;
  site_name: string | null;
  media_url: string | null;
  media_type: 'image' | 'video' | null;
}

export type LinkPreviewOutcome = { kind: 'ok'; preview: LinkPreview } | { kind: 'unavailable' };

const MAX_CACHE_ENTRIES = 250;
const POSITIVE_TTL_MS = 30 * 60_000;
const NEGATIVE_TTL_MS = 5 * 60_000;

interface CacheEntry {
  outcome: LinkPreviewOutcome;
  expiresAt: number;
}

interface InflightRequest {
  controller: AbortController;
  users: number;
  promise: Promise<LinkPreviewOutcome>;
}

const previewCache = new Map<string, CacheEntry>();
const inflightRequests = new Map<string, InflightRequest>();

export function isUnavailablePreviewError(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  return (
    error.code === 'LINK_PREVIEW_UNAVAILABLE' ||
    error.code === 'LINK_PREVIEW_URL_INVALID' ||
    error.status === 400 ||
    error.status === 404 ||
    error.status === 415 ||
    error.status === 422
  );
}

function hasDisplayablePreview(preview: LinkPreview): boolean {
  const hasMedia =
    Boolean(preview.media_url) &&
    (preview.media_type === 'image' || preview.media_type === 'video');
  return Boolean(preview.title || preview.description || hasMedia);
}

function writeCache(url: string, outcome: LinkPreviewOutcome, now = Date.now()): void {
  const ttl = outcome.kind === 'ok' ? POSITIVE_TTL_MS : NEGATIVE_TTL_MS;
  previewCache.delete(url);
  previewCache.set(url, { outcome, expiresAt: now + ttl });
  while (previewCache.size > MAX_CACHE_ENTRIES) {
    const oldest = previewCache.keys().next().value;
    if (oldest === undefined) break;
    previewCache.delete(oldest);
  }
}

export function peekCachedLinkPreview(url: string, now = Date.now()): LinkPreviewOutcome | null {
  const entry = previewCache.get(url);
  if (!entry) return null;
  if (entry.expiresAt <= now) {
    previewCache.delete(url);
    return null;
  }
  previewCache.delete(url);
  previewCache.set(url, entry);
  return entry.outcome;
}

export function clearLinkPreviewCache(): void {
  previewCache.clear();
  for (const task of inflightRequests.values()) {
    task.controller.abort();
  }
  inflightRequests.clear();
}

onCacheReset(clearLinkPreviewCache);

export async function loadLinkPreview(
  url: string,
  signal: AbortSignal,
  options: { force?: boolean } = {}
): Promise<LinkPreviewOutcome> {
  signal.throwIfAborted();
  if (!options.force) {
    const cached = peekCachedLinkPreview(url);
    if (cached) return cached;
  } else {
    previewCache.delete(url);
  }

  let task = inflightRequests.get(url);
  if (!task) {
    const controller = new AbortController();
    const promise = api<LinkPreview>('/link-previews', {
      method: 'POST',
      body: JSON.stringify({ url }),
      signal: controller.signal
    })
      .then((result): LinkPreviewOutcome => {
        const outcome: LinkPreviewOutcome = hasDisplayablePreview(result)
          ? { kind: 'ok', preview: result }
          : { kind: 'unavailable' };
        writeCache(url, outcome);
        return outcome;
      })
      .catch((caught): LinkPreviewOutcome => {
        if (isUnavailablePreviewError(caught)) {
          const outcome: LinkPreviewOutcome = { kind: 'unavailable' };
          writeCache(url, outcome);
          return outcome;
        }
        throw caught;
      });
    task = { controller, users: 0, promise };
    inflightRequests.set(url, task);
  }

  const activeTask = task;
  activeTask.users += 1;
  let released = false;
  const release = () => {
    if (released) return;
    released = true;
    activeTask.users -= 1;
    if (activeTask.users <= 0) {
      if (inflightRequests.get(url) === activeTask) {
        inflightRequests.delete(url);
      }
    }
  };
  const onAbort = () => {
    release();
    if (activeTask.users <= 0) {
      activeTask.controller.abort();
    }
  };

  signal.addEventListener('abort', onAbort, { once: true });
  try {
    const outcome = await activeTask.promise;
    signal.throwIfAborted();
    return outcome;
  } finally {
    signal.removeEventListener('abort', onAbort);
    release();
  }
}
