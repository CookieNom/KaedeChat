// @vitest-environment happy-dom
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import Route from '../../routes/(app)/home/[dmId]/+page.svelte';
import { chatEntities } from '$lib/stores/entities.svelte';

const { api, initializeE2EE, params } = vi.hoisted(() => ({
  params: { dmId: '3@chat.example' },
  api: vi.fn(),
  initializeE2EE: vi.fn()
}));
vi.mock('$app/state', () => ({
  page: { params, url: new URL('https://chat.example/home/3') }
}));
vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api
}));
vi.mock('$lib/auth/config', () => ({
  loadAuthConfiguration: async () => ({ gif_picker_enabled: false, e2ee_activation_enabled: true })
}));
vi.mock('$lib/e2ee/client', async (original) => ({
  ...(await original<typeof import('$lib/e2ee/client')>()),
  initializeE2EE
}));

const viewer = {
  id: '7',
  origin_domain: 'chat.example',
  username: 'Viewer',
  handle: 'Viewer@chat.example',
  display_name: null,
  avatar_hash: null
};
const peer = { ...viewer, id: '8', username: 'Peer', handle: 'Peer@chat.example' };
const successor = {
  id: '3',
  origin_domain: 'chat.example',
  guild_id: null,
  type: 1,
  recipients: [peer],
  encryption_mode: 'plaintext',
  dm_previous_id: '2'
};
const previous = {
  ...successor,
  id: '2',
  encryption_mode: 'e2ee',
  dm_previous_id: '1',
  dm_successor_id: '3'
};
const earlier = {
  id: '10',
  origin_domain: 'chat.example',
  channel_id: '2',
  channel_domain: 'chat.example',
  author: peer,
  author_id: peer.id,
  author_domain: peer.origin_domain,
  content: 'Before encryption',
  message_type: 0,
  flags: 0,
  mention_user_refs: [],
  created_at: '2026-01-01T00:00:00Z'
};
const encrypted = {
  ...earlier,
  id: '11',
  content: 'Untrusted outer text',
  e2ee: { operation: 'create' }
};
const log = () => document.querySelector('[role="log"]')?.textContent;
const button = () => document.querySelector<HTMLButtonElement>('.history-button');
let component: ReturnType<typeof mount>;

function openContinuation(page: unknown[], source: typeof previous | null = previous) {
  api.mockImplementation(async (path: string) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels') return [successor];
    if (path === '/e2ee/channels/2%40chat.example/plaintext-continuation/consent')
      return { channel_ref: '3@chat.example' };
    if (path.endsWith('/calls/active')) return { call: null, joined: false };
    if (path === '/e2ee/channels/3%40chat.example/previous-segment') return { channel: source };
    if (path === '/channels/2%40chat.example/messages') return page;
    return [];
  });
  chatEntities.ingestCurrentUser(viewer);
  component = mount(Route, { target: document.body });
  flushSync();
}

afterEach(async () => {
  vi.useRealTimers();
  await unmount(component);
  chatEntities.clearSession();
  document.body.replaceChildren();
  localStorage.clear();
  params.dmId = '3@chat.example';
  vi.restoreAllMocks();
  vi.resetAllMocks();
});

it('shows readable history during a cold start and restores verified text without navigation', async () => {
  const redirect = vi.spyOn(window.location, 'replace').mockImplementation(() => {});
  params.dmId = '2@chat.example';
  openContinuation([encrypted, earlier]);
  await vi.waitFor(() => expect(redirect).toHaveBeenCalledOnce());
  expect(decodeURIComponent(String(redirect.mock.calls[0][0]))).toContain('/home/3@chat.example');
  await unmount(component);
  params.dmId = '3@chat.example';

  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  const ready = Promise.withResolvers<unknown>();
  initializeE2EE.mockReturnValue(ready.promise);
  openContinuation([encrypted, earlier]);
  await vi.advanceTimersByTimeAsync(0);
  expect(log()).toContain('encryption was turned off');
  expect(log()).toContain(earlier.content);
  expect(log()).not.toContain(encrypted.content);
  expect(button()?.disabled).toBe(true);
  await vi.advanceTimersByTimeAsync(10_001);
  expect(button()?.disabled).toBe(false);
  ready.resolve({
    decryptMessages: async () => [null, { content: 'Verified reply', attachments: [] }]
  });
  await vi.advanceTimersByTimeAsync(0);
  expect(log()).toContain('Verified reply');
  expect(document.querySelector('[role="log"] [role="alert"]')).toBeNull();
  expect(log()).not.toContain(encrypted.content);
  expect(button()?.textContent).toContain('Load earlier messages');
  expect(log()!.indexOf(earlier.content)).toBeLessThan(log()!.indexOf('Verified reply'));
});

it('allows retry of a stalled encrypted page and ignores its late result', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  const pending = Promise.withResolvers<unknown>();
  const decryptMessages = vi
    .fn()
    .mockReturnValueOnce(pending.promise)
    .mockResolvedValueOnce([{ content: 'Verified retry', attachments: [] }]);
  initializeE2EE.mockResolvedValue({ decryptMessages });
  openContinuation([encrypted]);
  await vi.advanceTimersByTimeAsync(10_001);
  expect(decryptMessages).toHaveBeenCalledOnce();
  expect(button()?.disabled).toBe(false);
  expect(button()?.textContent).toContain('Retry loading');
  button()!.click();
  await vi.advanceTimersByTimeAsync(0);
  expect(log()).toContain('Verified retry');
  expect(button()?.textContent).toContain('Load earlier messages');
  pending.resolve([{ content: 'Stale reply', attachments: [] }]);
  await vi.advanceTimersByTimeAsync(0);
  expect(log()).toContain('Verified retry');
  expect(log()).not.toContain('Stale reply');
});

it('paginates a full pre-encryption page even if device initialization never completes', async () => {
  initializeE2EE.mockReturnValue(new Promise(() => {}));
  openContinuation(
    Array.from({ length: 50 }, (_, index) => ({
      ...earlier,
      id: String(100 - index),
      content: 'History ' + index
    }))
  );
  await vi.waitFor(() => expect(log()).toContain('History 49'));
  expect(button()?.textContent).toContain('Load earlier messages');
  button()!.click();
  await vi.waitFor(() =>
    expect(api).toHaveBeenCalledWith('/channels/2%40chat.example/messages?before=51%40chat.example')
  );
});

it('does not publish a pending page after leaving and returning without predecessor access', async () => {
  const pending = Promise.withResolvers<unknown>();
  const decryptMessages = vi.fn(() => pending.promise);
  initializeE2EE.mockResolvedValue({ decryptMessages });
  openContinuation([encrypted]);
  await vi.waitFor(() => expect(decryptMessages).toHaveBeenCalledOnce());
  await unmount(component);
  openContinuation([], null);
  await vi.waitFor(() => expect(log()).toContain('encryption was turned off'));
  pending.resolve([{ content: 'Late reply', attachments: [] }]);
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(button()).toBeNull();
  expect(log()).not.toContain('Late reply');
  expect(chatEntities.messages.get('11@chat.example')).toBeUndefined();
});
