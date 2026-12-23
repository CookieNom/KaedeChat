import { isNativeDesktop, nativeInvoke, nativeInvokeBytes } from '$lib/platform/native';
import { mediaCache, onCacheReset } from '$lib/chat/device-cache';
import { api, refreshSession } from '$lib/api/client';
import { apiErrorMessage } from '$lib/api/errors';
import { parseCanonicalEntityRef } from '$lib/chat/refs';
import {
  assertMediaAvailable,
  assertMediaBlobAvailable,
  createMediaObjectURL,
  mediaReference,
  onMediaRevoked,
  revokeMediaObjectURL,
  trackMediaBlob
} from './content-revocation';

export interface AuthenticatedMediaSource {
  path: string;
  contentType: string;
  size?: number;
  fullPreview?: boolean;
}

type MediaElement = HTMLAudioElement | HTMLImageElement | HTMLVideoElement;
const MAX_THUMBNAIL_BYTES = 16 * 1024 * 1024;
const MAX_ERROR_BYTES = 64 * 1024;
const RETRYABLE_MEDIA_CAPACITY_CODES = new Set(['REMOTE_MEDIA_BUSY', 'REMOTE_MEDIA_CACHE_FULL']);

function retryAfterMilliseconds(value: string | null): number | null {
  if (!value) return null;
  const seconds = Number(value);
  return Number.isFinite(seconds) && seconds >= 0 ? Math.round(seconds * 1000) : null;
}

function stableJitter(value: string): number {
  if (!value) return 0;
  let hash = 2166136261;
  for (const code of value) hash = Math.imul(hash ^ code.charCodeAt(0), 16777619);
  return Math.abs(hash) % 251;
}

export function mediaCapacityRetryDelay(
  status: number,
  code: string,
  retryAfterHeader: string | null,
  attempt: number,
  key = ''
): number | null {
  if (
    attempt >= 2 ||
    !RETRYABLE_MEDIA_CAPACITY_CODES.has(code) ||
    ![429, 503, 507].includes(status)
  )
    return null;
  const requested = retryAfterMilliseconds(retryAfterHeader) ?? 1000 * (attempt + 1);
  return Math.min(5000, Math.max(500, requested)) + stableJitter(key);
}

async function fetchAuthenticatedMedia(
  path: string,
  contentType: string,
  signal: AbortSignal,
  range?: string
) {
  const init: RequestInit = {
    credentials: 'same-origin',
    headers: { Accept: contentType, ...(range ? { Range: range } : {}) },
    cache: 'no-store',
    signal
  };
  const response = await fetch(path, init);
  if (
    response.status === 401 &&
    isSafeSameOriginMediaPath(path) &&
    !signal.aborted &&
    (await refreshSession()) === 'ok'
  ) {
    signal.throwIfAborted();
    return fetch(path, init);
  }
  return response;
}

const requests = new Map<
  string,
  { controller: AbortController; users: number; reply: Promise<Uint8Array> }
>();

const LINK_PREVIEW_MEDIA_RE = /^\/api\/v1\/link-previews\/media\/[a-f0-9]{48}$/;
const MAX_PREVIEW_MEDIA_ITEM_BYTES = 4 * 1024 * 1024;
const MAX_PREVIEW_MEDIA_TOTAL_BYTES = 24 * 1024 * 1024;
const PREVIEW_MEDIA_TTL_MS = 30 * 60_000;
const previewMediaCache = new Map<string, { bytes: ArrayBuffer; expiresAt: number }>();
let previewMediaBytes = 0;

function readPreviewMediaCache(path: string, now = Date.now()): ArrayBuffer | undefined {
  const entry = previewMediaCache.get(path);
  if (!entry) return undefined;
  if (entry.expiresAt <= now) {
    previewMediaCache.delete(path);
    previewMediaBytes = Math.max(0, previewMediaBytes - entry.bytes.byteLength);
    return undefined;
  }
  previewMediaCache.delete(path);
  previewMediaCache.set(path, entry);
  return entry.bytes;
}

function writePreviewMediaCache(path: string, bytes: ArrayBuffer, now = Date.now()): void {
  if (bytes.byteLength === 0 || bytes.byteLength > MAX_PREVIEW_MEDIA_ITEM_BYTES) return;
  const existing = previewMediaCache.get(path);
  if (existing) {
    previewMediaCache.delete(path);
    previewMediaBytes = Math.max(0, previewMediaBytes - existing.bytes.byteLength);
  }
  while (
    previewMediaCache.size > 0 &&
    previewMediaBytes + bytes.byteLength > MAX_PREVIEW_MEDIA_TOTAL_BYTES
  ) {
    const oldest = previewMediaCache.entries().next().value;
    if (!oldest) break;
    previewMediaCache.delete(oldest[0]);
    previewMediaBytes = Math.max(0, previewMediaBytes - oldest[1].bytes.byteLength);
  }
  previewMediaCache.set(path, { bytes, expiresAt: now + PREVIEW_MEDIA_TTL_MS });
  previewMediaBytes += bytes.byteLength;
}

onCacheReset(() => {
  previewMediaCache.clear();
  previewMediaBytes = 0;
});

export async function fetchVideoRange(
  path: string,
  start: number,
  end: number,
  size: number,
  signal: AbortSignal
) {
  signal.throwIfAborted();
  assertMediaAvailable(path);
  if (![start, end, size].every(Number.isSafeInteger) || start < 0 || end <= start || end > size)
    throw new RangeError();
  const cache = mediaCache(path, api);
  if (!cache) {
    const bytes = await requestVideoRange(path, start, end, size, signal);
    signal.throwIfAborted();
    assertMediaAvailable(path);
    return bytes;
  }
  const variant = 'range-' + start + '-' + end;
  const cached = (await cache.read('', [start, end])) ?? (await cache.readVariant(variant));
  signal.throwIfAborted();
  assertMediaAvailable(path);
  if (cached) return new Uint8Array(cached);
  const key = cache.key() + variant;
  const data = await sharedDownload(key, signal, (abort) =>
    requestVideoRange(path, start, end, size, abort)
  );
  assertMediaAvailable(path);
  if (data.length === size || data.length >= 65536)
    void cache.save(asBlobPart(data), data.length === size ? '' : variant);
  return data;
}

async function sharedDownload(
  key: string,
  signal: AbortSignal,
  download: (signal: AbortSignal) => Promise<Uint8Array>
) {
  signal.throwIfAborted();
  let task = requests.get(key);
  if (!task) {
    const controller = new AbortController();
    const reply = download(controller.signal);
    task = { controller, reply, users: 0 };
    requests.set(key, task);
  }
  task.users++;
  const release = () => {
    if (--task.users === 0) {
      requests.delete(key);
      task.controller.abort();
    }
  };
  signal.addEventListener('abort', release, { once: true });
  try {
    const data = await task.reply;
    signal.throwIfAborted();
    return data;
  } finally {
    signal.removeEventListener('abort', release);
    if (!signal.aborted) release();
  }
}

async function requestVideoRange(
  path: string,
  start: number,
  end: number,
  size: number,
  signal: AbortSignal
) {
  if (isNativeDesktop()) {
    const data = asBytes(
      await nativeInvoke<ArrayBuffer | Uint8Array | number[]>('native_media_request', {
        path,
        range: [start, end]
      })
    );
    if (data.length !== end - start && data.length !== size)
      throw new Error('Incomplete video response.');
    return data;
  }
  const response = await fetchAuthenticatedMedia(
    path,
    'video/*, application/octet-stream;q=0.8, */*;q=0.1',
    signal,
    `bytes=${start}-${end - 1}`
  );
  const expected = response.status === 206 ? end - start : size;
  const range = response.headers.get('Content-Range');
  if (!response.ok || (range && range !== `bytes ${start}-${end - 1}/${size}`)) {
    throw new Error('Could not read this part of the video.');
  }
  const data = await boundedBytes(response, Math.min(expected, 100 * 1024 * 1024));
  if (data.length !== expected) throw new Error('Incomplete video response.');
  return data;
}

async function boundedBytes(response: Response, maximum: number): Promise<Uint8Array> {
  const reader = response.body?.getReader();
  if (!reader) return new Uint8Array();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maximum) throw new Error('Media response exceeded its safe in-memory limit.');
      chunks.push(value);
    }
  } catch (error) {
    void reader.cancel();
    throw error;
  }
  const result = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    result.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return result;
}

async function errorDetail(response: Response): Promise<Record<string, unknown>> {
  const contentLength = Number(response.headers.get('content-length') ?? '0');
  if (Number.isFinite(contentLength) && contentLength > MAX_ERROR_BYTES) return {};
  try {
    const bytes = await boundedBytes(response, MAX_ERROR_BYTES);
    const parsed = JSON.parse(new TextDecoder().decode(bytes)) as unknown;
    return typeof parsed === 'object' && parsed !== null ? (parsed as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

function abortableDelay(milliseconds: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const timer = window.setTimeout(resolve, milliseconds);
    signal.addEventListener(
      'abort',
      () => {
        window.clearTimeout(timer);
        reject(new DOMException('Media request cancelled', 'AbortError'));
      },
      { once: true }
    );
  });
}

function isBoundedThumbnail(source: AuthenticatedMediaSource): boolean {
  return source.contentType.startsWith('image/') && /\/thumbnail_(128|512|1024)$/.test(source.path);
}

function asBytes(value: ArrayBuffer | Uint8Array | number[]): Uint8Array {
  if (value instanceof Uint8Array) return value;
  if (value instanceof ArrayBuffer) return new Uint8Array(value);
  return Uint8Array.from(value);
}

function asBlobPart(value: ArrayBuffer | Uint8Array | number[]): ArrayBuffer {
  const bytes = asBytes(value);
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  return copy.buffer;
}

export function attachmentMediaPath(
  originDomain: string,
  attachmentId: string,
  variant: 'original' | 'thumbnail_128' | 'thumbnail_512' | 'thumbnail_1024' | 'poster',
  historyMediaUrl?: string | null,
  privateMediaUrl?: string | null
): string {
  const privatePath = privateInteractionAttachmentMediaPath(
    originDomain,
    attachmentId,
    variant,
    privateMediaUrl
  );
  if (privatePath) return privatePath;
  const historyPath = dmHistoryAttachmentMediaPath(
    originDomain,
    attachmentId,
    variant,
    historyMediaUrl
  );
  if (historyPath) return historyPath;
  return `/media/${encodeURIComponent(originDomain)}/${encodeURIComponent(attachmentId)}/${variant}`;
}

/**
 * Accept only the signed, identity-bound DM-history route projected by the
 * account authority. A federated attachment may not turn an authenticated
 * media fetch into an arbitrary same-origin GET.
 */
export function dmHistoryAttachmentMediaPath(
  originDomain: string,
  attachmentId: string,
  variant: 'original' | 'thumbnail_128' | 'thumbnail_512' | 'thumbnail_1024' | 'poster' | 'h264',
  value: string | null | undefined
): string | null {
  if (!isSafeSameOriginMediaPath(value)) return null;
  const parsed = new URL(value, 'https://kaede.invalid');
  const match =
    /^\/api\/v1\/(?:dms|channels)\/([^/]+)\/history-media\/([^/]+)\/([^/]+)\/(original|thumbnail_128|thumbnail_512|thumbnail_1024|poster|h264)$/u.exec(
      parsed.pathname
    );
  if (!match || match[4] !== variant || parsed.hash) return null;
  const conversation = parseCanonicalEntityRef(match[1]);
  const message = parseCanonicalEntityRef(match[2]);
  const attachment = parseCanonicalEntityRef(match[3]);
  const expires = parsed.searchParams.getAll('expires');
  const tokens = parsed.searchParams.getAll('token');
  if (
    !conversation ||
    !message ||
    !attachment ||
    (parsed.pathname.startsWith('/api/v1/channels/')
      ? message.origin_domain !== conversation.origin_domain
      : message.origin_domain !== attachment.origin_domain) ||
    attachment.id !== attachmentId ||
    attachment.origin_domain !== originDomain ||
    [...parsed.searchParams.keys()].some((key) => key !== 'expires' && key !== 'token') ||
    expires.length !== 1 ||
    !/^[1-9][0-9]*$/u.test(expires[0]) ||
    tokens.length !== 1 ||
    !/^[A-Za-z0-9_-]{40,48}$/u.test(tokens[0])
  ) {
    return null;
  }
  return value;
}

export function privateInteractionAttachmentMediaPath(
  originDomain: string,
  attachmentId: string,
  variant: 'original' | 'thumbnail_128' | 'thumbnail_512' | 'thumbnail_1024' | 'poster',
  value: string | null | undefined
): string | null {
  if (!isSafeSameOriginMediaPath(value)) return null;
  const match =
    /^\/api\/v1\/interactions\/([^/]+)\/responses\/([^/]+)\/attachments\/([^/]+)$/u.exec(value);
  if (!match) return null;
  const interaction = parseCanonicalEntityRef(match[1]);
  const response = parseCanonicalEntityRef(match[2]);
  const attachment = parseCanonicalEntityRef(match[3]);
  if (
    !interaction ||
    !response ||
    !attachment ||
    interaction.origin_domain !== response.origin_domain ||
    response.origin_domain !== attachment.origin_domain ||
    attachment.id !== attachmentId ||
    attachment.origin_domain !== originDomain
  ) {
    return null;
  }
  return `${value}/${variant}`;
}

/**
 * Federation history may supply a temporary authenticated proxy path. Never
 * accept a URL-like value here: authorization is reserved for the signed-in
 * Kaede API and must not be sent to a remote media host.
 */
export function isSafeSameOriginMediaPath(value: string | null | undefined): value is string {
  return Boolean(value?.startsWith('/') && !value.startsWith('//') && !value.includes('\\'));
}

export function authenticatedMedia(node: MediaElement, source: AuthenticatedMediaSource) {
  let generation = 0;
  let objectUrl = '';
  let controller: AbortController | null = null;
  let activeSource = source;
  const unsubscribe = onMediaRevoked((refs) => {
    if (!refs.has(mediaReference(activeSource.path) ?? '')) return;
    generation += 1;
    controller?.abort();
    revokeObjectUrl();
    node.removeAttribute('src');
    if (node instanceof HTMLMediaElement) node.load();
    node.setAttribute('data-media-error', 'true');
    node.setAttribute('data-media-error-message', 'This attachment is no longer available.');
    node.dispatchEvent(new Event('error'));
  });

  function revokeObjectUrl() {
    if (!objectUrl) return;
    revokeMediaObjectURL(objectUrl);
    objectUrl = '';
  }

  async function load(next: AuthenticatedMediaSource) {
    activeSource = next;
    const current = ++generation;
    controller?.abort();
    const requestController = new AbortController();
    controller = requestController;
    revokeObjectUrl();
    node.removeAttribute('data-media-error');
    node.removeAttribute('data-media-error-message');

    node.removeAttribute('src');
    try {
      assertMediaAvailable(next.path);
      const cache = mediaCache(next.path, api);
      const photo =
        next.path.split('?', 1)[0].endsWith('/original') &&
        /^image\/(heic|heif|avif|jxl)$/.test(next.contentType);
      const decodeOriginal = photo && next.fullPreview && (next.size ?? 0) <= 32 * 1024 * 1024;
      const limit = decodeOriginal ? 32 * 1024 * 1024 : MAX_THUMBNAIL_BYTES;
      if (
        !isNativeDesktop() &&
        !decodeOriginal &&
        !isBoundedThumbnail(next) &&
        !cache?.smallOriginal
      ) {
        node.src = next.path;
        if (node instanceof HTMLMediaElement) node.load();
        return;
      }
      const isPreviewMedia = LINK_PREVIEW_MEDIA_RE.test(next.path);
      const cached =
        (await cache?.read()) ?? (isPreviewMedia ? readPreviewMediaCache(next.path) : undefined);
      if (current !== generation) return;
      const download = async (abort: AbortSignal) => {
        if (isNativeDesktop()) {
          return asBytes(
            await nativeInvoke<ArrayBuffer | Uint8Array | number[]>('native_media_request', {
              path: next.path
            })
          );
        }
        let loaded: Uint8Array | null = null;
        for (let attempt = 0; loaded === null; attempt += 1) {
          const fetched = await fetchAuthenticatedMedia(next.path, next.contentType, abort);
          if (fetched.ok) {
            const declared = Number(fetched.headers.get('content-length') ?? '0');
            if (Number.isFinite(declared) && declared > limit)
              throw new Error('Media response exceeded its safe in-memory limit.');
            loaded = await boundedBytes(fetched, limit);
            break;
          }
          const detail = await errorDetail(fetched);
          const nested =
            typeof detail.detail === 'object' && detail.detail !== null
              ? (detail.detail as Record<string, unknown>)
              : detail;
          const code = typeof nested.code === 'string' ? nested.code : `HTTP_${fetched.status}`;
          const delay = mediaCapacityRetryDelay(
            fetched.status,
            code,
            fetched.headers.get('retry-after'),
            attempt,
            next.path
          );
          if (delay === null) {
            const failure = new Error(apiErrorMessage(code, fetched.status, nested));
            failure.name = 'MediaLoadError';
            throw failure;
          }
          await abortableDelay(delay, abort);
        }
        return loaded;
      };
      const response =
        cached && (isNativeDesktop() || cached.byteLength <= limit)
          ? cached
          : cache
            ? await sharedDownload(cache.key() + '-inline', requestController.signal, download)
            : await sharedDownload('ephemeral:' + next.path, requestController.signal, download);
      if (current !== generation) return;
      assertMediaAvailable(next.path);
      const bytes = asBlobPart(response);
      if (!cached) {
        if (cache) cache.save(bytes);
        else if (isPreviewMedia) writePreviewMediaCache(next.path, bytes);
      }
      let blob = trackMediaBlob(
        new Blob([bytes], { type: isBoundedThumbnail(next) ? 'image/webp' : next.contentType }),
        next.path
      );
      if (photo && blob.size <= 32 * 1024 * 1024) {
        const { photoPreview } = await import('./photo');
        blob = await photoPreview(blob, next.path).catch(() => blob);
        if (current !== generation) return;
      }
      objectUrl = createMediaObjectURL(blob);
      node.src = objectUrl;
      if (node instanceof HTMLMediaElement) node.load();
    } catch (error) {
      if (current === generation && !requestController.signal.aborted) {
        // Object storage may permit streaming playback but disallow CORS reads.
        if (!isNativeDesktop() && !isBoundedThumbnail(next) && error instanceof TypeError) {
          node.src = next.path;
          if (node instanceof HTMLMediaElement) node.load();
          return;
        }
        node.setAttribute('data-media-error', 'true');
        if (error instanceof Error && error.name === 'MediaLoadError') {
          node.setAttribute('data-media-error-message', error.message);
        }
        node.dispatchEvent(new Event('error'));
      }
    }
  }

  void load(source);
  return {
    update(next: AuthenticatedMediaSource) {
      void load(next);
    },
    destroy() {
      unsubscribe();
      generation += 1;
      controller?.abort();
      revokeObjectUrl();
    }
  };
}

/** Read authenticated same-origin media without ever forwarding session credentials off-origin. */
export async function authenticatedMediaBlob(
  source: AuthenticatedMediaSource,
  maximumBytes = 100 * 1024 * 1024,
  signal?: AbortSignal,
  verifyAndDecrypt?: (ciphertext: Blob) => Promise<Blob>
): Promise<Blob> {
  assertMediaAvailable(source.path);
  const controller = new AbortController();
  const unsubscribe = onMediaRevoked((refs) => {
    if (refs.has(mediaReference(source.path) ?? '')) controller.abort();
  });
  signal = signal ? AbortSignal.any([signal, controller.signal]) : controller.signal;
  try {
    if (!Number.isSafeInteger(maximumBytes) || maximumBytes < 1) {
      throw new TypeError('Authenticated media size limit is invalid.');
    }
    if (signal?.aborted) throw new DOMException('Media request cancelled', 'AbortError');
    const cache = mediaCache(source.path, api);
    // Separate authenticated ciphertext from older, unverified cache entries.
    const variant = verifyAndDecrypt ? 'verified-v1' : '';
    const cached = cache ? await cache.read(variant) : undefined;
    const checked = async (buffer: ArrayBuffer) => {
      const blob = trackMediaBlob(new Blob([buffer], { type: source.contentType }), source.path);
      if (!verifyAndDecrypt) return blob;
      const plaintext = await verifyAndDecrypt(blob);
      signal.throwIfAborted();
      assertMediaBlobAvailable(blob);
      return trackMediaBlob(plaintext, source.path);
    };
    signal.throwIfAborted();
    if (cached) {
      if (cached.byteLength > maximumBytes)
        throw new Error('Media response exceeded its safe in-memory limit.');
      return await checked(cached);
    }
    const download = async (abort: AbortSignal) => {
      if (isNativeDesktop()) {
        const bytes = asBytes(
          await nativeInvoke<ArrayBuffer | Uint8Array | number[]>('native_media_request', {
            path: source.path
          })
        );
        if (bytes.byteLength > maximumBytes)
          throw new Error('Media response exceeded its safe in-memory limit.');
        return bytes;
      }
      const response = await fetchAuthenticatedMedia(source.path, source.contentType, abort);
      if (!response.ok) throw new Error('Could not download the authenticated media.');
      if (Number(response.headers.get('content-length')) > maximumBytes)
        throw new Error('Media response exceeded its safe in-memory limit.');
      return boundedBytes(response, maximumBytes);
    };
    const bytes = cache
      ? await sharedDownload(cache.key() + '-full-' + maximumBytes, signal, download)
      : await download(signal);
    if (signal.aborted) throw new DOMException('Media request cancelled', 'AbortError');
    const buffer = asBlobPart(bytes);
    const result = await checked(buffer);
    void cache?.save(buffer, variant);
    return result;
  } finally {
    unsubscribe();
  }
}

export async function copyAuthenticatedImage(source: AuthenticatedMediaSource): Promise<void> {
  if (!source.contentType.startsWith('image/')) throw new TypeError('Media is not an image.');
  if (typeof ClipboardItem === 'undefined' || !navigator.clipboard?.write) {
    throw new Error('Image copying is not supported on this device.');
  }
  const blob = await authenticatedMediaBlob(source);
  assertMediaBlobAvailable(blob);
  await navigator.clipboard.write([new ClipboardItem({ [blob.type || source.contentType]: blob })]);
}

export async function downloadAuthenticatedMedia(
  source: AuthenticatedMediaSource,
  filename: string
): Promise<void> {
  await saveMediaBlob(await authenticatedMediaBlob(source), filename);
}

export async function saveMediaBlob(blob: Blob, filename: string): Promise<void> {
  assertMediaBlobAvailable(blob);
  if (isNativeDesktop()) {
    const name = new TextEncoder().encode(filename);
    const payload = new Uint8Array(4 + name.length + blob.size);
    new DataView(payload.buffer).setUint32(0, name.length, true);
    payload.set(name, 4);
    payload.set(new Uint8Array(await blob.arrayBuffer()), 4 + name.length);
    assertMediaBlobAvailable(blob);
    await nativeInvokeBytes('native_save_attachment', payload);
    return;
  }
  const objectUrl = createMediaObjectURL(blob);
  try {
    const anchor = document.createElement('a');
    anchor.href = objectUrl;
    anchor.download = filename;
    anchor.rel = 'noopener';
    anchor.click();
  } finally {
    window.setTimeout(() => revokeMediaObjectURL(objectUrl), 1000);
  }
}
