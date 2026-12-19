import type { Attachment, Message } from '$lib/chat/types';
import {
  isNativeDesktop,
  nativeError,
  nativeInvoke,
  type DiagnosticsCategory,
  type DiagnosticsLevel,
  type FrontendTelemetryEvent,
  type NativeDiagnosticsExportResult,
  type NativeDiagnosticsStatus
} from './native';

const FLUSH_INTERVAL_MS = 5_000;
const MAX_QUEUED_EVENTS = 120;
const FRAME_SUMMARY_INTERVAL_MS = 15_000;
const LONG_FRAME_THRESHOLD_MS = 50;
const FREEZE_FRAME_THRESHOLD_MS = 150;
const STORM_WINDOW_MS = 2_000;
const STORM_THRESHOLD = 5;

function errorMessage(caught: unknown, fallback: string): string {
  const parsed = nativeError(caught);
  return typeof parsed.message === 'string' && parsed.message.trim() ? parsed.message : fallback;
}

function sanitizeUrlPath(value: string | undefined): string | undefined {
  if (!value) return undefined;
  try {
    const parsed = new URL(value, 'https://desktop.kaede.invalid');
    return parsed.pathname;
  } catch {
    return value.split('?')[0]?.slice(0, 256);
  }
}

function sanitizeStack(stack: string | undefined): string | undefined {
  if (!stack) return undefined;
  return stack
    .replace(/Bearer\s+\S+/gi, 'Bearer [REDACTED]')
    .replace(/\?[^\s)'"]+/g, '')
    .slice(0, 2000);
}

function probeGpuInfo(): Record<string, unknown> {
  if (typeof document === 'undefined') return { supported: false };
  try {
    const canvas = document.createElement('canvas');
    const gl =
      canvas.getContext('webgl2') ??
      canvas.getContext('webgl') ??
      (canvas.getContext('experimental-webgl') as WebGLRenderingContext | null);
    if (!gl) return { supported: false };
    const debugInfo = gl.getExtension('WEBGL_debug_renderer_info');
    const info: Record<string, unknown> = {
      supported: true,
      version: gl.getParameter(gl.VERSION),
      vendor: gl.getParameter(gl.VENDOR),
      renderer: gl.getParameter(gl.RENDERER)
    };
    if (debugInfo) {
      info.unmasked_vendor = gl.getParameter(debugInfo.UNMASKED_VENDOR_WEBGL);
      info.unmasked_renderer = gl.getParameter(debugInfo.UNMASKED_RENDERER_WEBGL);
    }
    return info;
  } catch {
    return { supported: false };
  }
}

export function collectClientEnvironmentSnapshot(): Record<string, unknown> {
  if (typeof window === 'undefined') return {};
  const nav = navigator as Navigator & { deviceMemory?: number };
  return {
    user_agent: navigator.userAgent,
    language: navigator.language,
    hardware_concurrency: navigator.hardwareConcurrency ?? null,
    device_memory_gb: nav.deviceMemory ?? null,
    online: navigator.onLine,
    device_pixel_ratio: window.devicePixelRatio,
    screen: {
      width: window.screen?.width ?? null,
      height: window.screen?.height ?? null,
      avail_width: window.screen?.availWidth ?? null,
      avail_height: window.screen?.availHeight ?? null,
      color_depth: window.screen?.colorDepth ?? null
    },
    viewport: {
      inner_width: window.innerWidth,
      inner_height: window.innerHeight,
      outer_width: window.outerWidth,
      outer_height: window.outerHeight
    },
    prefers_reduced_motion: window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? null,
    prefers_color_scheme_dark: window.matchMedia?.('(prefers-color-scheme: dark)').matches ?? null,
    route: window.location?.pathname ?? null,
    gpu: probeGpuInfo()
  };
}

class DesktopDiagnostics {
  status = $state<NativeDiagnosticsStatus | null>(null);
  loading = $state(false);
  saving = $state(false);
  exporting = $state(false);
  clearing = $state(false);
  openingFolder = $state(false);
  error = $state('');
  notice = $state('');

  #queue: FrontendTelemetryEvent[] = [];
  #recentAttachmentIssues = new Map<string, number>();
  #flushing = false;
  #flushTimer: ReturnType<typeof setInterval> | null = null;
  #collectorsActive = false;
  #cleanupCollectors: (() => void) | null = null;

  get enabled(): boolean {
    return this.status?.enabled === true;
  }

  get hasData(): boolean {
    return (this.status?.log_files ?? 0) > 0 || (this.status?.crash_count ?? 0) > 0;
  }

  get canExport(): boolean {
    return this.enabled || this.hasData;
  }

  async initialize(): Promise<void> {
    if (!isNativeDesktop()) return;
    await this.refreshStatus();
    if (this.enabled) {
      this.#startCollectors();
    }
  }

  async refreshStatus(): Promise<void> {
    if (!isNativeDesktop()) return;
    this.loading = true;
    try {
      this.status = await nativeInvoke<NativeDiagnosticsStatus>('native_diagnostics_status');
      if (this.status.enabled) {
        this.#startCollectors();
      } else {
        this.#stopCollectors();
      }
    } catch (caught) {
      this.error = errorMessage(caught, 'Kaede could not read local diagnostics status.');
    } finally {
      this.loading = false;
    }
  }

  async setEnabled(enabled: boolean): Promise<void> {
    if (!isNativeDesktop() || this.saving) return;
    this.saving = true;
    this.error = '';
    this.notice = '';
    try {
      this.status = await nativeInvoke<NativeDiagnosticsStatus>('native_diagnostics_set_enabled', {
        enabled
      });
      if (this.status.enabled) {
        this.#startCollectors();
        this.record('system', 'frontend.diagnostics_attached', {
          route: typeof window !== 'undefined' ? window.location.pathname : null,
          dpr: typeof window !== 'undefined' ? window.devicePixelRatio : null
        });
      } else {
        this.#stopCollectors();
        this.#queue = [];
      }
    } catch (caught) {
      this.error = errorMessage(caught, 'Kaede could not update the local diagnostics setting.');
    } finally {
      this.saving = false;
    }
  }

  record(
    category: DiagnosticsCategory,
    name: string,
    data?: Record<string, unknown>,
    level: DiagnosticsLevel = 'info'
  ): void {
    if (!isNativeDesktop() || !this.enabled) return;
    if (this.#queue.length >= MAX_QUEUED_EVENTS) {
      this.#queue.shift();
    }
    this.#queue.push({
      ts_ms: Date.now(),
      category,
      name,
      level,
      data
    });
    if (category === 'crash' || level === 'fatal' || this.#queue.length >= 32) {
      void this.flush();
    }
  }

  recordAttachmentIssue(
    message: Message,
    issue: 'empty_message' | 'rejected' | 'processing_failed' | 'load_failed',
    attachment?: Attachment
  ): void {
    if (!this.enabled || !isNativeDesktop()) return;
    // Virtualized rows can remount repeatedly while scrolling through history.
    const key = JSON.stringify([
      message.id,
      message.origin_domain,
      attachment?.id,
      attachment?.origin_domain,
      issue
    ]);
    const now = Date.now();
    const last = this.#recentAttachmentIssues.get(key);
    if (last !== undefined && now - last < 60_000) return;
    for (const [prior, time] of this.#recentAttachmentIssues) {
      if (now - time < 60_000 && this.#recentAttachmentIssues.size < MAX_QUEUED_EVENTS) break;
      this.#recentAttachmentIssues.delete(prior);
    }
    this.#recentAttachmentIssues.set(key, now);

    // Only include public status and bounded metadata, never user-supplied filenames or URLs.
    const data: Record<string, unknown> = {
      message_id: message.id,
      encrypted: Boolean(message.e2ee),
      attachment_count: message.attachments?.length ?? 0
    };
    if (attachment && !message.e2ee && attachment.encryption_mode !== 'e2ee') {
      data.attachment_id = attachment.id;
      data.scan_status =
        attachment.scan_status === 'infected' ? 'rejected' : attachment.scan_status;
      data.content_type = /^(image|audio|video)\/[a-z0-9.+-]{1,32}$/i.test(attachment.content_type)
        ? attachment.content_type
        : 'other';
      data.size_bytes = attachment.size;
      data.width = attachment.width;
      data.height = attachment.height;
    }
    this.record('render', 'attachment.' + issue, data, 'warn');
  }

  async flush(): Promise<void> {
    if (!isNativeDesktop() || !this.enabled || this.#flushing || this.#queue.length === 0) return;
    this.#flushing = true;
    const batch = this.#queue.splice(0, 64);
    try {
      await nativeInvoke<number>('native_diagnostics_record', { events: batch });
    } catch {
      // Never surface telemetry transport failures to the user.
    } finally {
      this.#flushing = false;
    }
  }

  async exportPackage(): Promise<NativeDiagnosticsExportResult | null> {
    if (!isNativeDesktop() || this.exporting || !this.canExport) return null;
    this.exporting = true;
    this.error = '';
    this.notice = '';
    try {
      await this.flush();
      const result = await nativeInvoke<NativeDiagnosticsExportResult>(
        'native_diagnostics_export',
        {
          clientSnapshot: collectClientEnvironmentSnapshot()
        }
      );
      if (result.saved) {
        this.notice = result.filename ?? 'Diagnostic package saved.';
      }
      await this.refreshStatus();
      return result;
    } catch (caught) {
      this.error = errorMessage(caught, 'Kaede could not create the diagnostic package.');
      return null;
    } finally {
      this.exporting = false;
    }
  }

  async openFolder(): Promise<void> {
    if (!isNativeDesktop() || this.openingFolder) return;
    this.openingFolder = true;
    this.error = '';
    try {
      await nativeInvoke<void>('native_diagnostics_open_folder');
    } catch (caught) {
      this.error = errorMessage(caught, 'Kaede could not open the local diagnostics folder.');
    } finally {
      this.openingFolder = false;
    }
  }

  async clearData(): Promise<void> {
    if (!isNativeDesktop() || this.clearing || !this.hasData) return;
    this.clearing = true;
    this.error = '';
    this.notice = '';
    try {
      this.#queue = [];
      this.status = await nativeInvoke<NativeDiagnosticsStatus>('native_diagnostics_clear');
    } catch (caught) {
      this.error = errorMessage(caught, 'Kaede could not clear local diagnostic files.');
    } finally {
      this.clearing = false;
    }
  }

  dispose(): void {
    this.#stopCollectors();
  }

  #startCollectors(): void {
    if (this.#collectorsActive || typeof window === 'undefined') return;
    this.#collectorsActive = true;

    this.#flushTimer = setInterval(() => {
      void this.flush();
    }, FLUSH_INTERVAL_MS);

    const onError = (event: ErrorEvent) => {
      this.record(
        'crash',
        'window.error',
        {
          message: event.message || 'Uncaught error',
          source: sanitizeUrlPath(event.filename),
          lineno: event.lineno,
          colno: event.colno,
          stack: sanitizeStack(event.error instanceof Error ? event.error.stack : undefined),
          route: window.location.pathname
        },
        'fatal'
      );
    };

    const onUnhandledRejection = (event: PromiseRejectionEvent) => {
      const reason = event.reason;
      this.record(
        'crash',
        'unhandled_rejection',
        {
          message:
            reason instanceof Error
              ? reason.message
              : typeof reason === 'string'
                ? reason.slice(0, 500)
                : 'Unhandled promise rejection',
          stack: sanitizeStack(reason instanceof Error ? reason.stack : undefined),
          route: window.location.pathname
        },
        'error'
      );
    };

    const onWebglLost = () => {
      this.record(
        'render',
        'webgl.context_lost',
        { route: window.location.pathname, dpr: window.devicePixelRatio },
        'error'
      );
    };

    const onWebglRestored = () => {
      this.record(
        'render',
        'webgl.context_restored',
        { route: window.location.pathname, dpr: window.devicePixelRatio },
        'info'
      );
    };

    const onPageHide = () => {
      void this.flush();
    };

    // Visual stability / flashing / resize & focus oscillation storm detector
    const stormBuckets: Record<string, number[]> = Object.create(null) as Record<string, number[]>;
    let lastStormReportAt = 0;
    let lastDpr = window.devicePixelRatio;

    const trackStorm = (kind: string) => {
      const now = Date.now();
      const bucket = stormBuckets[kind] ?? [];
      bucket.push(now);
      while (bucket.length > 0 && now - bucket[0] > STORM_WINDOW_MS) {
        bucket.shift();
      }
      stormBuckets[kind] = bucket;
      if (bucket.length >= STORM_THRESHOLD && now - lastStormReportAt > STORM_WINDOW_MS) {
        lastStormReportAt = now;
        this.record(
          'render',
          'visual.storm',
          {
            kind,
            count_in_window: bucket.length,
            window_ms: STORM_WINDOW_MS,
            inner_width: window.innerWidth,
            inner_height: window.innerHeight,
            dpr: window.devicePixelRatio,
            visibility: document.visibilityState,
            route: window.location.pathname
          },
          'warn'
        );
      }
    };

    const onResize = () => {
      trackStorm('resize');
      if (window.devicePixelRatio !== lastDpr) {
        const previousDpr = lastDpr;
        lastDpr = window.devicePixelRatio;
        this.record('render', 'dpr_changed', {
          from: previousDpr,
          to: lastDpr,
          inner_width: window.innerWidth,
          inner_height: window.innerHeight
        });
      }
    };

    const onFocusBlur = () => trackStorm('focus_blur');

    window.addEventListener('error', onError);
    window.addEventListener('unhandledrejection', onUnhandledRejection);
    window.addEventListener('webglcontextlost', onWebglLost, true);
    window.addEventListener('webglcontextrestored', onWebglRestored, true);
    window.addEventListener('resize', onResize);
    window.addEventListener('focus', onFocusBlur);
    window.addEventListener('blur', onFocusBlur);
    window.addEventListener('pagehide', onPageHide);

    // Frame jank & freeze monitor via requestAnimationFrame
    let rafId: number | null = null;
    let lastFrameAt: number | null = null;
    let windowStartAt = 0;
    let totalFrames = 0;
    let longFrames = 0;
    let freezeFrames = 0;
    let maxFrameMs = 0;

    const resetFrameWindow = (now: number) => {
      windowStartAt = now;
      totalFrames = 0;
      longFrames = 0;
      freezeFrames = 0;
      maxFrameMs = 0;
    };
    const onVisibility = () => {
      // WebView2 can suspend every animation frame while the window is hidden.
      lastFrameAt = null;
      trackStorm('visibility');
    };
    document.addEventListener('visibilitychange', onVisibility);

    const onFrame = (now: number) => {
      if (!this.#collectorsActive) return;
      const visible = document.visibilityState === 'visible';
      if (!visible || lastFrameAt === null) {
        resetFrameWindow(now);
      } else {
        const delta = now - lastFrameAt;
        totalFrames += 1;
        if (delta > maxFrameMs) maxFrameMs = delta;
        if (delta >= FREEZE_FRAME_THRESHOLD_MS) {
          freezeFrames += 1;
        } else if (delta >= LONG_FRAME_THRESHOLD_MS) {
          longFrames += 1;
        }
        if (now - windowStartAt >= FRAME_SUMMARY_INTERVAL_MS) {
          if (freezeFrames > 0 || longFrames >= 3) {
            const elapsedSec = Math.max(0.1, (now - windowStartAt) / 1000);
            this.record(
              'render',
              freezeFrames > 0 ? 'frame.freeze' : 'frame.jank',
              {
                approx_fps: Math.round(totalFrames / elapsedSec),
                long_frames: longFrames,
                freeze_frames: freezeFrames,
                max_frame_ms: Math.round(maxFrameMs),
                route: window.location.pathname
              },
              freezeFrames > 0 ? 'warn' : 'info'
            );
          }
          resetFrameWindow(now);
        }
      }
      lastFrameAt = visible ? now : null;
      rafId = window.requestAnimationFrame(onFrame);
    };
    if (typeof window.requestAnimationFrame === 'function') {
      rafId = window.requestAnimationFrame(onFrame);
    }

    // PerformanceObservers for longtask and layout-shift (CLS)
    const observers: PerformanceObserver[] = [];
    if (typeof PerformanceObserver !== 'undefined') {
      const supported = PerformanceObserver.supportedEntryTypes ?? [];
      if (supported.includes('longtask')) {
        try {
          let lastLongTaskAt = 0;
          const observer = new PerformanceObserver((list) => {
            for (const entry of list.getEntries()) {
              const now = Date.now();
              if (entry.duration >= 100 && now - lastLongTaskAt >= 2_000) {
                lastLongTaskAt = now;
                this.record(
                  'render',
                  'long_task',
                  {
                    duration_ms: Math.round(entry.duration),
                    route: window.location.pathname
                  },
                  entry.duration >= 250 ? 'warn' : 'info'
                );
              }
            }
          });
          observer.observe({ type: 'longtask', buffered: false });
          observers.push(observer);
        } catch {
          // Ignore unsupported observer options.
        }
      }
      if (supported.includes('layout-shift')) {
        try {
          let lastShiftAt = 0;
          const observer = new PerformanceObserver((list) => {
            for (const entry of list.getEntries()) {
              const shift = entry as PerformanceEntry & {
                value?: number;
                hadRecentInput?: boolean;
              };
              const now = Date.now();
              if (
                !shift.hadRecentInput &&
                typeof shift.value === 'number' &&
                shift.value >= 0.05 &&
                now - lastShiftAt >= 2_000
              ) {
                lastShiftAt = now;
                this.record(
                  'render',
                  'layout_shift',
                  {
                    score: Number(shift.value.toFixed(4)),
                    route: window.location.pathname
                  },
                  shift.value >= 0.2 ? 'warn' : 'info'
                );
              }
            }
          });
          observer.observe({ type: 'layout-shift', buffered: false });
          observers.push(observer);
        } catch {
          // Ignore unsupported observer options.
        }
      }
    }

    this.#cleanupCollectors = () => {
      if (this.#flushTimer !== null) {
        clearInterval(this.#flushTimer);
        this.#flushTimer = null;
      }
      if (rafId !== null && typeof window.cancelAnimationFrame === 'function') {
        window.cancelAnimationFrame(rafId);
        rafId = null;
      }
      for (const observer of observers) {
        observer.disconnect();
      }
      window.removeEventListener('error', onError);
      window.removeEventListener('unhandledrejection', onUnhandledRejection);
      window.removeEventListener('webglcontextlost', onWebglLost, true);
      window.removeEventListener('webglcontextrestored', onWebglRestored, true);
      window.removeEventListener('resize', onResize);
      window.removeEventListener('focus', onFocusBlur);
      window.removeEventListener('blur', onFocusBlur);
      window.removeEventListener('pagehide', onPageHide);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }

  #stopCollectors(): void {
    this.#recentAttachmentIssues.clear();
    this.#collectorsActive = false;
    this.#cleanupCollectors?.();
    this.#cleanupCollectors = null;
  }
}

export const desktopDiagnostics = new DesktopDiagnostics();
