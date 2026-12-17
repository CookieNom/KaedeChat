import {
  initializeNativeInstance,
  isNativeDesktop,
  nativeError,
  nativeInvoke,
  type NativeError,
  type NativeResponse
} from '$lib/platform/native';
import {
  apiErrorMessage,
  ApiError,
  normalizeErrorDetail,
  trustedClientErrorMessage,
  validRetryAfterMs,
  validTraceId
} from './errors';
import { stripNetworkClientState } from './network-boundary';
import {
  cachedHistory,
  disconnectDeviceCache,
  invalidateDeviceCache
} from '$lib/chat/device-cache';
import { contentSafety, protectMessage } from '$lib/chat/content-safety.svelte';

export { ApiError, userErrorMessage } from './errors';

const PUBLIC_AUTH_PATHS = new Set([
  '/auth/config',
  '/support/config',
  '/support',
  '/auth/key-derivation',
  '/auth/login',
  '/auth/mfa',
  '/auth/register',
  '/auth/refresh',
  '/auth/verify-email',
  '/auth/verify-email/resend',
  '/auth/email/change/confirm',
  '/auth/password/forgot',
  '/auth/password/reset'
]);

export type RefreshResult = 'ok' | 'invalid' | 'unavailable';

// Rust reports a session it has already discarded locally without an HTTP
// status; treat it like the server's 401 so the app returns to sign-in.
const NATIVE_SESSION_ENDED_CODES = new Set(['NOT_AUTHENTICATED', 'ACCOUNT_SESSION_EXPIRED']);

let refreshPromise: Promise<RefreshResult> | null = null;
const trustedNativeMessages = new WeakMap<Response, string>();

function nativeErrorStatus(caught: unknown): number {
  const error = nativeError(caught);
  if (error.code && NATIVE_SESSION_ENDED_CODES.has(error.code)) return 401;
  return error.status && error.status > 0 ? error.status : 503;
}

function isStructuredNativeError(value: unknown): value is NativeError & {
  code: string;
  message: string;
  status: number;
} {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return false;
  const candidate = value as Record<string, unknown>;
  const validDetail =
    candidate.detail === undefined ||
    candidate.detail === null ||
    (typeof candidate.detail === 'object' &&
      candidate.detail !== null &&
      !Array.isArray(candidate.detail));
  return (
    typeof candidate.code === 'string' &&
    /^[A-Z][A-Z0-9_]{1,127}$/.test(candidate.code) &&
    typeof candidate.message === 'string' &&
    candidate.message.trim().length > 0 &&
    candidate.message.length <= 500 &&
    !/[\r\n\t]/.test(candidate.message) &&
    typeof candidate.status === 'number' &&
    Number.isInteger(candidate.status) &&
    (candidate.status === 0 || (candidate.status >= 400 && candidate.status <= 599)) &&
    validDetail
  );
}

function requestHeaders(init: RequestInit): Headers {
  const headers = new Headers(init.headers);
  headers.set('X-Kaede-Client', isNativeDesktop() ? 'desktop' : 'web');
  if (init.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
  return headers;
}

function requestSignal(init: RequestInit): AbortSignal {
  const timeout = AbortSignal.timeout(15_000);
  return init.signal ? AbortSignal.any([init.signal, timeout]) : timeout;
}

async function performRefresh(): Promise<RefreshResult> {
  try {
    if (isNativeDesktop()) {
      await initializeNativeInstance();
      // Rust already retries transient failures, so any 401 here is final.
      try {
        await nativeInvoke('native_api_request', {
          request: { method: 'POST', path: '/auth/refresh', body: {} }
        });
      } catch (caught) {
        return nativeErrorStatus(caught) === 401 ? 'invalid' : 'unavailable';
      }
      return 'ok';
    }
    const response = await fetch('/api/v1/auth/refresh', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Kaede-Client': 'web' },
      body: '{}',
      credentials: 'include',
      signal: AbortSignal.timeout(15_000)
    });
    if (response.ok) return 'ok';
    return response.status === 401 ? 'invalid' : 'unavailable';
  } catch {
    return 'unavailable';
  }
}

async function accessSessionIsLive(): Promise<boolean | null> {
  try {
    if (isNativeDesktop()) {
      await initializeNativeInstance();
      try {
        await nativeInvoke('native_api_request', {
          request: { method: 'GET', path: '/users/@me', body: null }
        });
      } catch (caught) {
        return nativeErrorStatus(caught) === 401 ? false : null;
      }
      return true;
    }
    const response = await fetch('/api/v1/users/@me', {
      headers: { 'X-Kaede-Client': 'web' },
      credentials: 'include',
      signal: AbortSignal.timeout(15_000)
    });
    if (response.ok) return true;
    return response.status === 401 ? false : null;
  } catch {
    return null;
  }
}

async function refreshIfNeeded(): Promise<RefreshResult> {
  // A different tab may have refreshed while this caller waited for the lock.
  const live = await accessSessionIsLive();
  if (live === true) return 'ok';
  if (live === null) return 'unavailable';
  return performRefresh();
}

async function refreshWithBrowserLock(): Promise<RefreshResult> {
  if (isNativeDesktop()) return refreshIfNeeded();
  if (typeof navigator !== 'undefined' && navigator.locks) {
    // Refresh cookies are shared by tabs. Serialize rotation across the origin so
    // two expired tabs cannot present the same token and trigger reuse revocation.
    return navigator.locks.request('kaede-auth-refresh', refreshIfNeeded);
  }
  return refreshIfNeeded();
}

export function expireBrowserSession(): void {
  void disconnectDeviceCache().catch(() => undefined);
  if (typeof sessionStorage !== 'undefined') {
    sessionStorage.removeItem('kaede.gateway.session');
    sessionStorage.removeItem('kaede.gateway.sequence');
  }
  if (typeof window !== 'undefined') window.dispatchEvent(new Event('kaede:session-expired'));
}

export function refreshSession(): Promise<RefreshResult> {
  if (refreshPromise) return refreshPromise;
  refreshPromise = refreshWithBrowserLock().finally(() => {
    refreshPromise = null;
  });
  return refreshPromise;
}

async function send(path: string, init: RequestInit): Promise<Response> {
  if (isNativeDesktop()) {
    await initializeNativeInstance();
    let body: unknown = null;
    if (typeof init.body === 'string' && init.body.length > 0) {
      try {
        body = JSON.parse(init.body);
      } catch {
        body = init.body;
      }
    }
    try {
      const callerHeaders = new Headers(init.headers);
      const ifMatch = callerHeaders.get('If-Match');
      // JSON framing and client identity belong to the native transport. All
      // remaining caller headers cross the Rust trust boundary, where a small
      // case-insensitive allowlist rejects anything except audit metadata.
      callerHeaders.delete('If-Match');
      callerHeaders.delete('Content-Type');
      callerHeaders.delete('X-Kaede-Client');
      const result = await nativeInvoke<NativeResponse>('native_api_request', {
        request: {
          method: init.method ?? 'GET',
          path,
          body,
          if_match: ifMatch,
          headers: Object.fromEntries(callerHeaders.entries())
        }
      });
      return new Response(result.status === 204 ? null : JSON.stringify(result.body), {
        status: result.status,
        headers: { 'Content-Type': 'application/json', ...result.headers }
      });
    } catch (caught) {
      const error = nativeError(caught);
      const status = nativeErrorStatus(caught);
      const detail = {
        ...(error.detail ?? {}),
        code: error.code ?? 'NATIVE_TRANSPORT_ERROR',
        message: error.message ?? 'The desktop transport could not complete the request.'
      };
      const response = new Response(JSON.stringify({ detail }), {
        status,
        headers: { 'Content-Type': 'application/json' }
      });
      // Only Rust's structured NativeError envelope contains wording that has
      // been deliberately written for users. Tauri can also reject with raw
      // strings or JavaScript errors; those must pass through normal filtering.
      if (isStructuredNativeError(caught)) {
        trustedNativeMessages.set(response, caught.message.trim());
      }
      return response;
    }
  }
  return fetch(`/api/v1${path}`, {
    ...init,
    headers: requestHeaders(init),
    signal: requestSignal(init),
    credentials: 'include'
  });
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const safetyRevision = contentSafety.revision;
  const history = /^\/channels\/([^/]+)\/messages(?:\?|$)/.exec(path);
  const data =
    history && !init.method && !init.signal && contentSafety.ready
      ? await cachedHistory(path, sendJson, (message) => protectMessage(message) === message)
      : await sendJson<T>(path, init);
  return stripNetworkClientState(data, safetyRevision) as T;
}

async function sendJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  let response = await send(path, init);
  if (response.status === 401 && !PUBLIC_AUTH_PATHS.has(path)) {
    const detail = normalizeErrorDetail(
      await response
        .clone()
        .json()
        .catch(() => ({}))
    );
    const code = typeof detail.code === 'string' ? detail.code : '';
    if (isNativeDesktop()) {
      // Rust has already handled any session refresh before returning this response.
      if (NATIVE_SESSION_ENDED_CODES.has(code) || code === 'INVALID_REFRESH_TOKEN') {
        expireBrowserSession();
      }
    } else if (code !== 'INVALID_CREDENTIALS' && code !== 'INVALID_MFA') {
      const refresh = await refreshSession();
      if (refresh === 'ok') {
        response = await send(path, init);
      } else if (refresh === 'invalid') {
        expireBrowserSession();
      } else {
        throw new ApiError(
          'SESSION_REFRESH_UNAVAILABLE',
          'The server is temporarily unavailable. Try again shortly; your session was not cleared.',
          503
        );
      }
    }
  }
  if (!response.ok) {
    const channel = /^\/channels\/([^/]+)\/messages(?:\?|$)/.exec(path);
    if (channel && [403, 404].includes(response.status))
      invalidateDeviceCache(new Set(), decodeURIComponent(channel[1]));
    const body = await response.json().catch(() => ({}));
    const detail = normalizeErrorDetail(body);
    if (!validTraceId(detail.trace_id)) {
      const headerTraceId = validTraceId(response.headers.get('X-Kaede-Trace-Id'));
      if (headerTraceId) detail.trace_id = headerTraceId;
    }
    if (validRetryAfterMs(detail.retry_after_ms) === null) {
      const retryAfterHeader = response.headers.get('Retry-After');
      const retryAfterSeconds = retryAfterHeader === null ? Number.NaN : Number(retryAfterHeader);
      if (Number.isFinite(retryAfterSeconds) && retryAfterSeconds >= 0) {
        detail.retry_after_ms = Math.min(retryAfterSeconds * 1000, 86_400_000);
      }
    }
    const code = typeof detail.code === 'string' ? detail.code : 'REQUEST_FAILED';
    const trustedNativeMessage = trustedNativeMessages.get(response);
    throw new ApiError(
      code,
      trustedNativeMessage
        ? trustedClientErrorMessage(trustedNativeMessage, code, response.status, detail)
        : apiErrorMessage(code, response.status, detail),
      response.status,
      detail
    );
  }
  if (response.status === 204) return undefined as T;
  try {
    return (await response.json()) as T;
  } catch {
    const traceId = validTraceId(response.headers.get('X-Kaede-Trace-Id'));
    const detail: Record<string, unknown> = traceId ? { trace_id: traceId } : {};
    throw new ApiError(
      'INVALID_SERVER_RESPONSE',
      apiErrorMessage('INVALID_SERVER_RESPONSE', 502, detail),
      502,
      detail
    );
  }
}
