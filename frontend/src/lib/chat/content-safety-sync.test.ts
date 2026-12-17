import { afterEach, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/errors';
import type { Message, UserSummary } from './types';
const network = vi.hoisted(() => ({
  api: vi.fn(),
  purge: vi.fn().mockResolvedValue(undefined),
  messages: [] as Message[]
}));
vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api: network.api
}));
vi.mock('$lib/e2ee/client', () => ({
  vaultCacheReferences: async () => ({ messageRefs: [], attachmentRefs: [] }),
  purgeSafetyE2EEState: network.purge
}));
vi.mock('$lib/stores/entities.svelte', () => ({
  chatEntities: { messages: { values: network.messages, replace: vi.fn() } }
}));
import {
  applyContentSafetyUpdate,
  contentSafety,
  invalidateContentSafety,
  safetyMessageRestriction,
  syncContentSafety
} from './content-safety.svelte';
import { stripNetworkClientState } from '$lib/api/network-boundary';
afterEach(() => {
  vi.clearAllMocks();
  network.messages.length = 0;
});
const user = { id: '1', origin_domain: 'home.example' } as UserSummary;

it.each([404, 405])(
  'allows legacy servers only when the safety endpoint is unsupported (%s)',
  async (status) => {
    network.api.mockRejectedValue(new ApiError('UNSUPPORTED', 'Unsupported', status));
    await syncContentSafety(user);
    expect(contentSafety.ready).toBe(true);
    expect(network.purge).toHaveBeenCalledOnce();
  }
);

it.each([401, 403, 429, 500, 503])(
  'keeps content closed when safety synchronization fails (%s)',
  async (status) => {
    network.api.mockRejectedValue(new ApiError('FAILED', 'Failed', status));
    await expect(syncContentSafety(user)).rejects.toBeInstanceOf(ApiError);
    expect(contentSafety.ready).toBe(false);
    expect(contentSafety.error).toContain('Could not check');
    expect(network.purge).not.toHaveBeenCalled();
  }
);

it('does not finish synchronization before durable encrypted cache cleanup completes', async () => {
  network.api.mockResolvedValue({ items: [], next_cursor: '0', has_more: false });
  let release!: () => void;
  network.purge.mockImplementationOnce(
    () =>
      new Promise<void>((resolve) => {
        release = resolve;
      })
  );
  const pending = syncContentSafety(user);
  await vi.waitFor(() => expect(network.purge).toHaveBeenCalledOnce());
  expect(contentSafety.ready).toBe(false);
  release();
  await pending;
  expect(contentSafety.ready).toBe(true);
});

it('checks saved messages and uploaded attachments while a failed send is still in the timeline', async () => {
  network.messages.push(
    {
      id: 'pending-local-send',
      origin_domain: '',
      failed: true,
      attachments: [{ id: '54', origin_domain: 'home.example' }]
    } as Message,
    { id: '83', origin_domain: 'remote.example', queued: true } as Message
  );
  network.api.mockResolvedValue({
    items: [],
    next_cursor: '0',
    has_more: false,
    checked: 2,
    edits: {},
    bindings: {},
    changes: []
  });
  await syncContentSafety(user);
  expect(network.api).toHaveBeenCalledOnce();
  expect(network.api).toHaveBeenCalledWith('/safety/cache-sync', {
    method: 'POST',
    body: JSON.stringify({
      after: '0',
      message_refs: ['83@remote.example'],
      attachment_refs: ['54@home.example']
    })
  });
  expect(contentSafety.ready).toBe(true);
});

it('waits for a fresh check when a reconnect supersedes ongoing cleanup', async () => {
  network.api.mockResolvedValue({ items: [], next_cursor: '0', has_more: false });
  let finishOld!: () => void;
  let finishNew!: () => void;
  network.purge
    .mockImplementationOnce(() => new Promise<void>((resolve) => (finishOld = resolve)))
    .mockImplementationOnce(() => new Promise<void>((resolve) => (finishNew = resolve)));
  const old = syncContentSafety(user);
  await vi.waitFor(() => expect(finishOld).toBeDefined());
  invalidateContentSafety();
  const fresh = syncContentSafety({ ...user, id: '202' });
  finishOld();
  await old;
  await vi.waitFor(() => expect(finishNew).toBeDefined());
  expect(contentSafety.ready).toBe(false);
  expect(network.purge.mock.calls[1][0].id).toBe('202');
  finishNew();
  await fresh;
  expect(contentSafety.ready).toBe(true);
});

it('invalidates request authorization revisions when reconnecting', async () => {
  network.api.mockResolvedValue({ items: [], next_cursor: '0', has_more: false });
  const before = contentSafety.revision;
  contentSafety.ready = false;
  const pending = syncContentSafety(user);
  expect(contentSafety.revision).toBeGreaterThan(before);
  const message = {
    id: '9201',
    origin_domain: 'home.example',
    channel_id: '1',
    channel_domain: 'home.example',
    author_id: '2',
    author_domain: 'home.example',
    created_at: '2026-10-26T00:00:00Z',
    content: 'old response',
    e2ee: null,
    attachments: []
  } as unknown as Message;
  applyContentSafetyUpdate({
    state: 'unavailable',
    reason: 'Unavailable',
    message_refs: ['9201@home.example'],
    attachment_refs: []
  });
  expect(stripNetworkClientState(message, before).safety_unavailable).toBe(true);
  await pending;
});

it('falls back to legacy cursor and inventory only for unsupported batch endpoints', async () => {
  network.messages.push({ id: '85', origin_domain: 'remote.example' } as Message);
  network.api
    .mockRejectedValueOnce(new ApiError('UNSUPPORTED', 'Unsupported', 405))
    .mockResolvedValueOnce({ items: [], next_cursor: '0', has_more: false })
    .mockResolvedValueOnce({ items: [] });
  await syncContentSafety(user);
  expect(network.api.mock.calls.map(([path]) => path)).toEqual([
    '/safety/cache-sync',
    '/safety/client-state?after=0&limit=200',
    '/safety/content-status'
  ]);
});

it('does not release unchecked cache entries or retry individually after overload', async () => {
  network.messages.push({ id: '86', origin_domain: 'remote.example' } as Message);
  network.api.mockRejectedValueOnce(new ApiError('LIMIT', 'Limited', 429)).mockResolvedValueOnce({
    items: [],
    next_cursor: '0',
    has_more: false,
    changes: [],
    edits: {},
    bindings: {},
    checked: 0
  });
  await expect(syncContentSafety(user)).rejects.toBeInstanceOf(ApiError);
  await expect(syncContentSafety(user)).rejects.toThrow('Invalid cache sync');
  expect(network.api).toHaveBeenCalledTimes(2);
  expect(contentSafety.ready).toBe(false);
});

it('preserves a live review hold arriving during an older inventory check', async () => {
  network.messages.push({ id: '87', origin_domain: 'remote.example' } as Message);
  network.api.mockImplementationOnce(async () => {
    applyContentSafetyUpdate({
      state: 'pending_review',
      reason: 'Review',
      message_refs: ['87@remote.example'],
      attachment_refs: []
    });
    return {
      items: [],
      next_cursor: '0',
      has_more: false,
      changes: [],
      edits: {},
      bindings: {},
      checked: 1
    };
  });
  await syncContentSafety(user);
  expect(safetyMessageRestriction('87@remote.example')?.state).toBe('pending_review');
});
