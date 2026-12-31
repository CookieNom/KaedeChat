import { entityKey } from '$lib/chat/refs';

export type MediaUploadStage = 'preparing' | 'uploading' | 'scanning' | 'finalizing';

export interface MediaUploadTask {
  key: string;
  label: string;
  previewUrl: string;
  stage: MediaUploadStage;
  progress: number;
  uploadPercent: number;
  scanAttempt: number;
  maxScanAttempts: number;
}

export interface MediaUploadNotification {
  id: number;
  kind: 'success' | 'error';
  message: string;
  key: string;
}

export interface MediaUploadControls {
  signal: AbortSignal;
  setPreview: (url: string, revokePrevious?: boolean) => void;
  setStage: (stage: MediaUploadStage) => void;
  setUploadProgress: (percent: number) => void;
  setScanProgress: (attempt: number, maxAttempts: number) => void;
}

type EntityIdentity = { id: string; origin_domain: string };

const clamp = (value: number, min: number, max: number) =>
  Math.min(max, Math.max(min, Number.isFinite(value) ? value : min));

export function userAssetKey(user: EntityIdentity, kind: 'avatar' | 'banner'): string {
  return `user:${entityKey(user)}:${kind}`;
}

export function guildAssetKey(guild: EntityIdentity, kind: 'icon' | 'banner'): string {
  return `guild:${entityKey(guild)}:${kind}`;
}

export function applicationAssetKey(applicationRef: string, kind: 'icon' | 'cover'): string {
  return `app:${applicationRef}:${kind}`;
}

export function overallUploadProgress(
  stage: MediaUploadStage,
  uploadPercent: number,
  scanAttempt: number,
  maxScanAttempts: number
): number {
  switch (stage) {
    case 'preparing':
      return 5;
    case 'uploading':
      return 10 + Math.round(clamp(uploadPercent, 0, 100) * 0.55);
    case 'scanning': {
      const safeMax = Math.max(1, maxScanAttempts);
      const safeAttempt = Math.max(0, scanAttempt);
      const ratio = Math.min(1, safeAttempt / Math.min(safeMax, 12));
      const smooth = 1 - Math.exp(-safeAttempt / 3.5);
      const blended = Math.max(smooth, ratio * 0.85);
      return Math.min(95, 65 + Math.round(blended * 30));
    }
    case 'finalizing':
      return 97;
  }
}

function revokeUrl(url: string | undefined, delayMs = 0): void {
  if (!url || !url.startsWith('blob:')) return;
  if (delayMs > 0) {
    window.setTimeout(() => {
      URL.revokeObjectURL(url);
    }, delayMs);
    return;
  }
  URL.revokeObjectURL(url);
}

class MediaUploadStore {
  tasks = $state<Record<string, MediaUploadTask>>({});
  completions = $state<Record<string, number>>({});
  notifications = $state<MediaUploadNotification[]>([]);
  private controllers = new Map<string, AbortController>();
  private nextNotificationId = 1;
  private nextCompletionId = 1;

  get(key: string): MediaUploadTask | undefined {
    return this.tasks[key];
  }

  isActive(key: string): boolean {
    return key in this.tasks;
  }

  previewFor(key: string | null | undefined): string {
    if (!key) return '';
    return this.tasks[key]?.previewUrl ?? '';
  }

  dismissNotification(id: number): void {
    this.notifications = this.notifications.filter((item) => item.id !== id);
  }

  private notify(kind: 'success' | 'error', key: string, message: string): void {
    if (!message) return;
    const id = this.nextNotificationId++;
    this.notifications = [...this.notifications, { id, kind, message, key }];
  }

  private updateTask(key: string, patch: Partial<MediaUploadTask>): void {
    const current = this.tasks[key];
    if (!current) return;
    const next = { ...current, ...patch };
    next.progress = overallUploadProgress(
      next.stage,
      next.uploadPercent,
      next.scanAttempt,
      next.maxScanAttempts
    );
    this.tasks = { ...this.tasks, [key]: next };
  }

  private removeTask(key: string, delayRevokeMs = 0): void {
    const current = this.tasks[key];
    if (!current) return;
    const next = { ...this.tasks };
    delete next[key];
    this.tasks = next;
    this.controllers.delete(key);
    revokeUrl(current.previewUrl, delayRevokeMs);
  }

  async start(options: {
    key: string;
    label: string;
    previewUrl: string;
    run: (controls: MediaUploadControls) => Promise<string>;
    formatError?: (caught: unknown) => string;
  }): Promise<boolean> {
    if (this.isActive(options.key)) {
      revokeUrl(options.previewUrl);
      return false;
    }
    const controller = new AbortController();
    this.controllers.set(options.key, controller);
    this.tasks = {
      ...this.tasks,
      [options.key]: {
        key: options.key,
        label: options.label,
        previewUrl: options.previewUrl,
        stage: 'preparing',
        progress: overallUploadProgress('preparing', 0, 0, 45),
        uploadPercent: 0,
        scanAttempt: 0,
        maxScanAttempts: 45
      }
    };

    const controls: MediaUploadControls = {
      signal: controller.signal,
      setPreview: (url, revokePrevious = true) => {
        const current = this.tasks[options.key];
        if (!current) {
          revokeUrl(url);
          return;
        }
        const previous = current.previewUrl;
        if (previous === url) return;
        this.updateTask(options.key, { previewUrl: url });
        if (revokePrevious && previous) revokeUrl(previous);
      },
      setStage: (stage) => {
        this.updateTask(options.key, { stage });
      },
      setUploadProgress: (percent) => {
        const clamped = Math.round(clamp(percent, 0, 100));
        this.updateTask(options.key, { stage: 'uploading', uploadPercent: clamped });
      },
      setScanProgress: (attempt, maxAttempts) => {
        this.updateTask(options.key, {
          stage: 'scanning',
          uploadPercent: 100,
          scanAttempt: attempt,
          maxScanAttempts: maxAttempts
        });
      }
    };

    try {
      const successMessage = await options.run(controls);
      if (controller.signal.aborted) {
        this.removeTask(options.key, 0);
        return false;
      }
      this.completions = { ...this.completions, [options.key]: this.nextCompletionId++ };
      // Delay revoking blob URL briefly so the browser finishes painting the committed asset URL without flicker.
      this.removeTask(options.key, 1000);
      this.notify('success', options.key, successMessage);
      return true;
    } catch (caught) {
      if (controller.signal.aborted) {
        this.removeTask(options.key, 0);
        return false;
      }
      this.removeTask(options.key, 0);
      const message = options.formatError
        ? options.formatError(caught)
        : caught instanceof Error && caught.message
          ? caught.message
          : `Could not update ${options.label.toLowerCase()}. Try again.`;
      this.notify('error', options.key, message);
      return false;
    }
  }

  reset(): void {
    for (const controller of this.controllers.values()) controller.abort();
    this.controllers.clear();
    for (const task of Object.values(this.tasks)) revokeUrl(task.previewUrl, 0);
    this.tasks = {};
    this.completions = {};
    this.notifications = [];
  }
}

export const mediaUploads = new MediaUploadStore();
