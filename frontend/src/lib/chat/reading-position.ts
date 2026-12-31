export interface SavedReadingPosition {
  atBottom: boolean;
  /** Timeline item key (e.g. "message:123@example.com") anchored near the top of the viewport. */
  anchorKey: string | null;
  /** Pixel offset of the anchor element's top edge relative to the viewport top. */
  anchorOffset: number;
  /** Message ref ("id@origin_domain") when the anchor is a message item, for reloading older history. */
  messageRef: string | null;
  /** Fallback scroll offset when the anchored element is unavailable. */
  scrollTop: number;
}

const STORAGE_KEY = 'kaede.reading-positions.v1';
const MAX_ENTRIES = 200;

const memoryStore = new Map<string, SavedReadingPosition>();
let hydrated = false;

function isValidPosition(value: unknown): value is SavedReadingPosition {
  if (!value || typeof value !== 'object') return false;
  const candidate = value as Record<string, unknown>;
  return (
    typeof candidate.atBottom === 'boolean' &&
    (candidate.anchorKey === null || typeof candidate.anchorKey === 'string') &&
    typeof candidate.anchorOffset === 'number' &&
    Number.isFinite(candidate.anchorOffset) &&
    (candidate.messageRef === null || typeof candidate.messageRef === 'string') &&
    typeof candidate.scrollTop === 'number' &&
    Number.isFinite(candidate.scrollTop)
  );
}

function hydrate(): void {
  if (hydrated) return;
  hydrated = true;
  if (typeof sessionStorage === 'undefined') return;
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return;
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (key && isValidPosition(value)) memoryStore.set(key, value);
    }
  } catch {
    // Ignore storage errors (private mode, disabled storage, corrupt payload).
  }
}

function persist(): void {
  if (typeof sessionStorage === 'undefined') return;
  try {
    const entries = Array.from(memoryStore.entries()).slice(-MAX_ENTRIES);
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(Object.fromEntries(entries)));
  } catch {
    // Keep the in-memory store functional even when sessionStorage is unavailable.
  }
}

export function readingPositionKey(
  accountRef: string | null | undefined,
  channelRef: string
): string {
  return accountRef ? `${accountRef}:${channelRef}` : channelRef;
}

export function readReadingPosition(key: string | null | undefined): SavedReadingPosition | null {
  if (!key) return null;
  hydrate();
  return memoryStore.get(key) ?? null;
}

export function saveReadingPosition(
  key: string | null | undefined,
  position: SavedReadingPosition
): void {
  if (!key || !isValidPosition(position)) return;
  hydrate();
  memoryStore.delete(key);
  memoryStore.set(key, position);
  while (memoryStore.size > MAX_ENTRIES) {
    const oldest = memoryStore.keys().next().value;
    if (oldest === undefined) break;
    memoryStore.delete(oldest);
  }
  persist();
}

export function clearReadingPosition(key: string | null | undefined): void {
  if (!key) return;
  hydrate();
  if (!memoryStore.delete(key)) return;
  persist();
}

export function resetReadingPositionsForTests(): void {
  memoryStore.clear();
  hydrated = false;
  if (typeof sessionStorage !== 'undefined') {
    try {
      sessionStorage.removeItem(STORAGE_KEY);
    } catch {
      // ignore
    }
  }
}

export function bottomReadingPosition(scrollTop = 0): SavedReadingPosition {
  return {
    atBottom: true,
    anchorKey: null,
    anchorOffset: 0,
    messageRef: null,
    scrollTop: Number.isFinite(scrollTop) ? Math.max(0, scrollTop) : 0
  };
}

function escapeSelectorValue(value: string): string {
  if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') return CSS.escape(value);
  return value.replaceAll('\\', '\\\\').replaceAll('"', '\\"');
}

export function captureViewportPosition(
  viewport: HTMLElement,
  atBottom: boolean
): SavedReadingPosition {
  if (atBottom) return bottomReadingPosition(viewport.scrollTop);
  const bounds = viewport.getBoundingClientRect();
  const candidates = Array.from(
    viewport.querySelectorAll<HTMLElement>('[data-virtual-key^="message:"]')
  );
  const pool = candidates.length
    ? candidates
    : Array.from(viewport.querySelectorAll<HTMLElement>('[data-virtual-key]'));
  const anchor = pool.find((element) => element.getBoundingClientRect().bottom > bounds.top);
  const anchorKey = anchor?.dataset.virtualKey ?? null;
  const anchorOffset = anchor ? anchor.getBoundingClientRect().top - bounds.top : 0;
  const messageRef =
    anchorKey && anchorKey.startsWith('message:') ? anchorKey.slice('message:'.length) : null;
  return {
    atBottom: false,
    anchorKey,
    anchorOffset: Number.isFinite(anchorOffset) ? anchorOffset : 0,
    messageRef,
    scrollTop: Math.max(0, viewport.scrollTop)
  };
}

export function restoreViewportPosition(
  viewport: HTMLElement,
  position: SavedReadingPosition
): boolean {
  if (position.atBottom) return false;
  if (position.anchorKey) {
    const escaped = escapeSelectorValue(position.anchorKey);
    const target = viewport.querySelector<HTMLElement>(`[data-virtual-key="${escaped}"]`);
    if (target) {
      const bounds = viewport.getBoundingClientRect();
      const targetTop = target.getBoundingClientRect().top - bounds.top;
      viewport.scrollTop = Math.max(0, viewport.scrollTop + targetTop - position.anchorOffset);
      return true;
    }
  }
  if (position.scrollTop > 0) {
    viewport.scrollTop = position.scrollTop;
    return true;
  }
  return false;
}
