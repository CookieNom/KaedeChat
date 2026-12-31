// @vitest-environment happy-dom
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import Route from '../../routes/(app)/home/[dmId]/+page.svelte';
import { ApiError } from '$lib/api/client';
import { acknowledgeEncryptedRoom } from '$lib/e2ee/disclosures';
import { authenticatedGateway } from '$lib/gateway/runtime.svelte';
import { chatEntities } from '$lib/stores/entities.svelte';
import { draftKey, writeDraft } from './local-drafts';
import type { Message } from './types';

const { api, initializeE2EE, pageState } = vi.hoisted(() => ({
  api: vi.fn(),
  initializeE2EE: vi.fn(),
  pageState: { params: { dmId: '2@chat.example' }, url: new URL('https://chat.example/home/2') }
}));
vi.mock('$app/state', () => ({
  page: pageState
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
const room = '/channels/2%40chat.example';
const key = draftKey('7@chat.example', '2@chat.example');
let component: ReturnType<typeof mount> | undefined;

afterEach(async () => {
  if (component) await unmount(component);
  chatEntities.clearSession();
  writeDraft(key, '');
  document.body.replaceChildren();
  localStorage.clear();
  pageState.params.dmId = '2@chat.example';
  pageState.url = new URL('https://chat.example/home/2');
});

it('keeps authorized pre-encryption history readable and gates sending through initialization failure and retry', async () => {
  const earlier: Message = {
    id: '10',
    origin_domain: 'chat.example',
    channel_id: '2',
    channel_domain: 'chat.example',
    author: peer,
    author_id: peer.id,
    author_domain: peer.origin_domain,
    content: 'Before encryption was enabled',
    encryption_policy_generation: '0',
    message_type: 0,
    flags: 0,
    client_nonce: null,
    referenced_message_id: null,
    referenced_message_domain: null,
    mention_user_refs: [],
    created_at: '2026-01-01T00:00:00Z',
    edited_at: null,
    deleted_at: null
  };
  const encrypted: Message = {
    ...earlier,
    id: '11',
    encryption_policy_generation: '1',
    e2ee: { operation: 'application' },
    content: 'Untrusted outer body'
  };
  api.mockImplementation(async (path: string) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels')
      return [
        {
          id: '2',
          origin_domain: 'chat.example',
          guild_id: null,
          type: 1,
          recipients: [peer],
          encryption_mode: 'e2ee',
          encryption_state: 'active',
          encryption_policy_generation: '1'
        }
      ];
    if (path === room + '/messages') return [encrypted, earlier];
    if (path === room + '/calls/active') return { call: null, joined: false };
    if (
      [
        '/users/@me/guilds',
        '/users/@me/read-states',
        '/users/@me/emojis',
        '/users/@me/stickers',
        room + '/application-commands',
        room + '/pins'
      ].includes(path)
    )
      return [];
    throw new Error(`Unexpected route request: ${path}`);
  });
  let failInitialization!: (error: Error) => void;
  const pending = new Promise<never>((_, reject) => {
    failInitialization = reject;
  });
  let finishDecryption!: () => void;
  const decrypting = new Promise<void>((resolve) => {
    finishDecryption = resolve;
  });
  const decryptMessages = vi.fn(async (_channel: unknown, messages: Message[]) => {
    await decrypting;
    return messages.map((message) =>
      message.e2ee ? { content: 'Verified encrypted reply', attachments: [] } : null
    );
  });
  const rekeyRoom = vi.fn(async () => ({
    ...chatEntities.channels.get('2@chat.example')!,
    encryption_state: 'active'
  }));
  initializeE2EE.mockReturnValueOnce(pending).mockResolvedValueOnce({
    decryptMessages,
    rekeyRoom,
    safetyNumber: async () => '12345'
  });
  acknowledgeEncryptedRoom('7@chat.example', '2@chat.example');
  chatEntities.ingestCurrentUser(viewer);
  writeDraft(key, 'Ready to send');
  component = mount(Route, { target: document.body });
  flushSync();

  const timeline = document.querySelector<HTMLElement>('[role="log"]')!;
  const composer = document.querySelector<HTMLTextAreaElement>('textarea')!;
  const send = document.querySelector<HTMLButtonElement>('.send-button')!;
  function expectReadableHistoryWhileLocked() {
    expect(timeline.textContent).toContain(earlier.content);
    expect(timeline.textContent).not.toContain(encrypted.content);
    expect(timeline.textContent).not.toContain('Verified encrypted reply');
    expect(composer.value).toBe('Ready to send');
    expect(composer.disabled).toBe(true);
    expect(send.disabled).toBe(true);
  }
  await vi.waitFor(() => expect(initializeE2EE).toHaveBeenCalledTimes(1));
  expectReadableHistoryWhileLocked();

  failInitialization(new Error('Could not open device storage.'));
  await vi.waitFor(() => expect(timeline.querySelector('[role="alert"] button')).not.toBeNull());
  expectReadableHistoryWhileLocked();
  timeline.querySelector<HTMLButtonElement>('[role="alert"] button')!.click();
  await vi.waitFor(() => expect(decryptMessages).toHaveBeenCalledOnce());
  expectReadableHistoryWhileLocked();

  finishDecryption();
  await vi.waitFor(() => expect(timeline.textContent).toContain('Verified encrypted reply'));
  expect(timeline.textContent).toContain(earlier.content);
  expect(timeline.textContent).not.toContain(encrypted.content);
  expect(timeline.querySelector('[role="alert"]')).toBeNull();
  expect(composer.disabled).toBe(false);
  expect(send.disabled).toBe(false);

  document.querySelector<HTMLButtonElement>('[aria-label="Search on this device"]')!.click();
  const search = document.querySelector<HTMLInputElement>('[aria-label="Search loaded messages"]')!;
  for (const [query, matches] of [
    ['verified encrypted', 1],
    ['untrusted outer', 0],
    ['before encryption', 1]
  ] as const) {
    search.value = query;
    search.dispatchEvent(new Event('input'));
    flushSync();
    expect(document.querySelectorAll('dialog .result')).toHaveLength(matches);
  }
  expect(api.mock.calls.some(([path]) => path === '/search/messages')).toBe(false);

  document.querySelector<HTMLDialogElement>('dialog[open]')?.close();
  chatEntities.channels.upsert({
    ...chatEntities.channels.get('2@chat.example')!,
    encryption_state: 'rekeying'
  });
  flushSync();
  expect(document.querySelector('textarea:not(:disabled)')).toBeNull();
  document.querySelector<HTMLButtonElement>('.e2ee-status-button')!.click();
  const secure = [...document.querySelectorAll<HTMLButtonElement>('dialog[open] button')].find(
    (button) => button.textContent?.trim() === 'Secure changes'
  );
  expect(secure).toBeDefined();
  secure!.click();
  await vi.waitFor(() =>
    expect(document.querySelector('.e2ee-status-button')?.textContent).toContain('Encrypted')
  );
  expect(rekeyRoom).toHaveBeenCalledExactlyOnceWith('2@chat.example');
});

it('follows an archived link through two continuations to the listed conversation', async () => {
  const next = {
    id: '4',
    origin_domain: 'chat.example',
    type: 1,
    guild_id: null,
    recipients: [peer]
  };
  const redirect = vi.spyOn(window.location, 'replace').mockImplementation(() => {});
  api.mockImplementation(async (path: string) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels') return [next];
    if (path.includes('plaintext-continuation/consent')) {
      return { channel_ref: path.includes('/2%40') ? '3@chat.example' : '4@chat.example' };
    }
    if (path.endsWith('/calls/active')) return { call: null, joined: false };
    return [];
  });
  try {
    component = mount(Route, { target: document.body });
    await vi.waitFor(() => expect(redirect).toHaveBeenCalledOnce());
    expect(decodeURIComponent(String(redirect.mock.calls[0][0]))).toContain('/home/4@chat.example');
  } finally {
    redirect.mockRestore();
  }
});

it('requires a local join when another session accepted the DM call', async () => {
  const call = {
    id: '901',
    channel_id: '2',
    channel_domain: 'chat.example',
    authority_domain: 'chat.example',
    caller: '8@chat.example',
    participants: ['7@chat.example', '8@chat.example'],
    created_at: 1,
    state: 'active',
    room: 'd.2.901',
    ended_at: null
  };
  const grants = vi.fn(() => {
    throw new ApiError('VOICE_ACTIVE_ELSEWHERE', 'Voice active elsewhere.', 409);
  });
  api.mockImplementation(async (path: string) => {
    if (path === '/calls/901%40chat.example/voice/token') return grants();
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels')
      return [
        {
          id: '2',
          origin_domain: 'chat.example',
          guild_id: null,
          type: 1,
          recipients: [peer],
          encryption_mode: 'plaintext'
        }
      ];
    if (path === room + '/calls/active') return { call, joined: true };
    return [];
  });
  chatEntities.ingestCurrentUser(viewer);
  component = mount(Route, { target: document.body });
  flushSync();
  await vi.waitFor(() => expect(document.body.textContent).toContain('Join here'));
  const receive = (t: string, d: typeof call & { acted_by_me?: boolean }) =>
    authenticatedGateway.client.dispatchEvent(
      new CustomEvent('dispatch', { detail: { t, d, s: 2 } })
    );
  receive('CALL_ACCEPT', { ...call, acted_by_me: true });
  flushSync();
  expect(document.querySelector('#dm-call-stage')).toBeNull();
  expect(document.querySelector('.call-ringing .decline')).toBeNull();
  document.querySelector<HTMLButtonElement>('.call-ringing button')!.click();
  flushSync();
  expect(document.querySelector('#dm-call-stage')).not.toBeNull();
  const keep = () =>
    [...document.querySelectorAll<HTMLButtonElement>('.takeover-actions button')].find(
      (button) => button.textContent?.trim() === 'Keep it there'
    );
  await vi.waitFor(() => expect(keep()).toBeDefined());
  flushSync(() => keep()!.click());
  expect(authenticatedGateway.joinedDmCall).toBeNull();
  expect(document.querySelector('.call-ringing')?.textContent).toContain('Join here');
  await unmount(component);
  component = mount(Route, { target: document.body });
  await vi.waitFor(() =>
    expect(document.querySelector('.call-ringing')?.textContent).toContain('Join here')
  );
  expect(grants).toHaveBeenCalledOnce();
  expect(document.querySelector('#dm-call-stage')).toBeNull();
  document.querySelector<HTMLButtonElement>('.call-ringing button')!.click();
  await vi.waitFor(() => expect(grants).toHaveBeenCalledTimes(2));
  receive('CALL_END', { ...call, state: 'ended' });
  flushSync();
  expect(document.querySelector('#dm-call-stage')).toBeNull();
});

it('leaves a DM call without ending it for everyone and allows rejoining while active', async () => {
  const call = {
    id: '902',
    channel_id: '2',
    channel_domain: 'chat.example',
    authority_domain: 'chat.example',
    caller: '8@chat.example',
    participants: ['7@chat.example', '8@chat.example'],
    created_at: 1,
    state: 'active',
    room: 'd.2.902',
    ended_at: null as number | null
  };
  let leaveResult = call;
  const actions: string[] = [];
  api.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/calls/902%40chat.example/voice/token') {
      throw new ApiError('VOICE_HOME_UNREACHABLE', 'Temporarily unavailable.', 503);
    }
    if (path === '/calls/902%40chat.example' && init?.method === 'POST') {
      const body = JSON.parse(String(init.body)) as { action: string };
      actions.push(body.action);
      return leaveResult;
    }
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels')
      return [
        {
          id: '2',
          origin_domain: 'chat.example',
          guild_id: null,
          type: 1,
          recipients: [peer],
          encryption_mode: 'plaintext'
        }
      ];
    if (path === room + '/calls/active') return { call, joined: true, connected: false };
    return [];
  });
  chatEntities.ingestCurrentUser(viewer);
  component = mount(Route, { target: document.body });
  flushSync();
  await vi.waitFor(() => {
    expect(document.querySelector('.call-ringing')?.textContent).toContain('Call in progress');
    expect(document.querySelector('.call-ringing')?.textContent).toContain('Join call');
  });
  // Rejoin the ongoing call without calling accept or re-ringing.
  document.querySelector<HTMLButtonElement>('.call-ringing button')!.click();
  flushSync();
  expect(document.querySelector('#dm-call-stage')).not.toBeNull();
  expect(document.querySelector('#dm-call-stage')?.textContent).not.toContain(
    'End call for everyone'
  );
  // Leave while the other participant stays: call stays available to rejoin.
  await vi.waitFor(() =>
    expect(document.querySelector<HTMLButtonElement>('#dm-call-stage .end-call')).not.toBeNull()
  );
  document.querySelector<HTMLButtonElement>('#dm-call-stage .end-call')!.click();
  await vi.waitFor(() => expect(actions).toEqual(['leave']));
  expect(document.querySelector('#dm-call-stage')).toBeNull();
  expect(document.querySelector('.call-ringing')?.textContent).toContain('Call in progress');
  expect(document.querySelector('.call-ringing')?.textContent).toContain('Join call');

  // Rejoin again, then leave as the last participant so the call ends.
  leaveResult = { ...call, state: 'ended', ended_at: 20 };
  document.querySelector<HTMLButtonElement>('.call-ringing button')!.click();
  flushSync();
  await vi.waitFor(() =>
    expect(document.querySelector<HTMLButtonElement>('#dm-call-stage .end-call')).not.toBeNull()
  );
  document.querySelector<HTMLButtonElement>('#dm-call-stage .end-call')!.click();
  await vi.waitFor(() => expect(actions).toEqual(['leave', 'leave']));
  expect(document.querySelector('#dm-call-stage')).toBeNull();
  expect(document.querySelector('.call-ringing')).toBeNull();
});

it('clears the DM call stage cleanly when joining an already-ended call', async () => {
  const call = {
    id: '903',
    channel_id: '2',
    channel_domain: 'chat.example',
    authority_domain: 'chat.example',
    caller: '8@chat.example',
    participants: ['7@chat.example', '8@chat.example'],
    created_at: 1,
    state: 'active',
    room: 'd.2.903',
    ended_at: null
  };
  api.mockImplementation(async (path: string) => {
    if (path === '/calls/903%40chat.example/voice/token') {
      throw new ApiError('CALL_NOT_FOUND', 'That call is no longer available.', 404);
    }
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels')
      return [
        {
          id: '2',
          origin_domain: 'chat.example',
          guild_id: null,
          type: 1,
          recipients: [peer],
          encryption_mode: 'plaintext'
        }
      ];
    if (path === room + '/calls/active') return { call, joined: true, connected: false };
    return [];
  });
  chatEntities.ingestCurrentUser(viewer);
  component = mount(Route, { target: document.body });
  await vi.waitFor(() => expect(document.querySelector('.call-ringing button')).not.toBeNull());
  document.querySelector<HTMLButtonElement>('.call-ringing button')!.click();
  await vi.waitFor(() => {
    expect(document.querySelector('#dm-call-stage')).toBeNull();
    expect(document.querySelector('.call-ringing')).toBeNull();
  });
});

it('marks an inactive DM unread without moving the active conversation', async () => {
  let unread = false;
  api.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels')
      return ['2', '3'].map((id) => ({
        id,
        origin_domain: 'chat.example',
        guild_id: null,
        type: 1,
        recipients: [{ ...peer, id: '1' + id }],
        encryption_mode: 'plaintext'
      }));
    if (path === '/users/@me/read-states')
      return [
        {
          channel_id: '3',
          channel_domain: 'chat.example',
          last_message_id: '42',
          last_message_domain: 'remote.example',
          unread,
          mention_count: 0
        }
      ];
    if (path === '/channels/3%40chat.example/ack') {
      unread = JSON.parse(String(init?.body)).mark_unread;
      return;
    }
    if (path === room + '/calls/active') return { call: null, joined: false };
    return [];
  });
  chatEntities.ingestCurrentUser(viewer);
  initializeE2EE.mockResolvedValue(null);
  component = mount(Route, { target: document.body });
  const links = () => document.querySelectorAll<HTMLAnchorElement>('.home-dm-list a');
  await vi.waitFor(() => expect(links()).toHaveLength(2));
  const other = Array.from(links()).find((link) => link.href.includes('/home/3'))!;
  other.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
  flushSync();
  const action = Array.from(document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')).find(
    (item) => item.textContent?.includes('Mark Unread')
  );
  action!.click();
  await vi.waitFor(() => expect(other.querySelector('.unread-badge')).not.toBeNull());
  expect(document.querySelector('.read-position-banner')).toBeNull();
});

it('opens the DM sidebar context menu inside an active conversation to view profile, remove or add a friend, and block or unblock', async () => {
  const otherFriend = {
    ...viewer,
    id: '9',
    origin_domain: 'remote.example',
    username: 'OtherFriend',
    handle: 'OtherFriend@remote.example'
  };
  const friendRelationships = [
    {
      type: 'friend' as const,
      user: peer,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z'
    },
    {
      type: 'friend' as const,
      user: otherFriend,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z'
    }
  ];
  let resolveBlock!: () => void;
  api.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/relationships' && init?.method === 'POST') {
      return { ...friendRelationships[0], type: 'pending_out' };
    }
    if (path === '/users/@me/relationships') return [...chatEntities.relationships.values];
    if (path === '/users/@me/channels') {
      return [
        {
          id: '2',
          origin_domain: 'chat.example',
          guild_id: null,
          type: 1,
          recipients: [peer],
          encryption_mode: 'plaintext'
        },
        {
          id: '3',
          origin_domain: 'remote.example',
          guild_id: null,
          type: 1,
          recipients: [otherFriend],
          encryption_mode: 'plaintext'
        },
        {
          id: '4',
          origin_domain: 'chat.example',
          guild_id: null,
          type: 3,
          conversation_type: 'group',
          name: 'Study Group',
          recipients: [peer, otherFriend],
          encryption_mode: 'plaintext'
        }
      ];
    }
    if (path === room + '/messages')
      return [
        {
          id: '10',
          origin_domain: 'chat.example',
          channel_id: '2',
          channel_domain: 'chat.example',
          author: peer,
          author_id: peer.id,
          author_domain: peer.origin_domain,
          content: 'See you on Saturday',
          message_type: 0,
          flags: 0,
          mention_user_refs: [],
          created_at: '2026-01-01T00:00:00Z'
        }
      ];
    if (path === room + '/calls/active') return { call: null, joined: false };
    if (path === '/users/@me/relationships/8%40chat.example' && init?.method === 'DELETE') {
      return undefined;
    }
    if (path === '/users/@me/relationships/9%40remote.example/block' && init?.method === 'PUT') {
      await new Promise<void>((resolve) => {
        resolveBlock = resolve;
      });
      return undefined;
    }
    if (path === '/users/@me/relationships/9%40remote.example/block' && init?.method === 'DELETE') {
      return undefined;
    }
    return [];
  });

  chatEntities.ingestCurrentUser(viewer);
  initializeE2EE.mockResolvedValue(null);
  chatEntities.relationships.replace(friendRelationships);
  component = mount(Route, { target: document.body });
  flushSync();

  await vi.waitFor(() => expect(document.querySelectorAll('.home-dm-list a')).toHaveLength(3));
  const [activeDmLink, otherDmLink, groupDmLink] = Array.from(
    document.querySelectorAll<HTMLAnchorElement>('.home-dm-list a')
  );

  const menuItem = (label: string) =>
    Array.from(
      document.querySelectorAll<HTMLButtonElement>('[role="menu"] [role="menuitem"]')
    ).find((item) => item.textContent?.includes(label));

  expect(document.querySelector('[role="log"]')?.textContent).toContain('See you on Saturday');

  // Right-click the currently open 1:1 DM: opens menu directly on /home/[dmId]
  // without redundant "Open Conversation", and supports View Profile + Remove Friend + Block User.
  activeDmLink.dispatchEvent(
    new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 120 })
  );
  flushSync();
  expect(menuItem('Leave Group')).toBeUndefined();
  expect(menuItem('Open Conversation')).toBeUndefined();
  expect(menuItem('View Profile')).toBeDefined();
  expect(menuItem('Remove Friend')).toBeDefined();
  expect(menuItem('Block User')).toBeDefined();

  // View Profile opens UserProfileCard for that friend.
  menuItem('View Profile')!.click();
  flushSync();
  await vi.waitFor(() =>
    expect(document.querySelector('[aria-label="Peer\'s profile"]')).not.toBeNull()
  );
  document
    .querySelector<HTMLElement>('.user-popover-layer')!
    .dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
  flushSync();

  const requestRemoval = async () => {
    activeDmLink.dispatchEvent(
      new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 120 })
    );
    flushSync();
    await vi.waitFor(() => expect(menuItem('Remove Friend')?.disabled).toBe(false));
    menuItem('Remove Friend')!.click();
    flushSync();
    return document.querySelector<HTMLDialogElement>('dialog[open]')!;
  };
  const removal = await requestRemoval();
  expect(removal.textContent).toContain('@Peer@chat.example');
  removal.querySelector<HTMLButtonElement>('button[value="cancel"]')!.click();
  await vi.waitFor(() => expect(document.querySelector('dialog[open]')).toBeNull());

  const dialog = await requestRemoval();
  vi.spyOn(dialog, 'getBoundingClientRect').mockReturnValue(new DOMRect(100, 100, 400, 200));
  for (const x of [120, 10]) {
    const position = { clientX: x, clientY: 150, bubbles: true };
    dialog.dispatchEvent(new PointerEvent('pointerdown', position));
    dialog.dispatchEvent(new MouseEvent('click', position));
    expect(dialog.open).toBe(x === 120);
  }
  expect(chatEntities.relationships.get('8@chat.example')?.type).toBe('friend');
  expect(api).not.toHaveBeenCalledWith('/users/@me/relationships/8%40chat.example', {
    method: 'DELETE'
  });

  const retry = await requestRemoval();
  retry.querySelector<HTMLButtonElement>('button[value="confirm"]')!.click();
  await vi.waitFor(() => {
    expect(api).toHaveBeenCalledWith('/users/@me/relationships/8%40chat.example', {
      method: 'DELETE'
    });
    expect(chatEntities.relationships.get('8@chat.example')).toBeUndefined();
    expect(activeDmLink.isConnected).toBe(true);
    expect(document.querySelector('[role="log"]')?.textContent).toContain('See you on Saturday');
  });

  activeDmLink.dispatchEvent(
    new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 120 })
  );
  flushSync();
  expect(menuItem('Remove Friend')).toBeUndefined();
  expect(menuItem('Block User')).toBeDefined();

  menuItem('Add Friend')!.click();
  await vi.waitFor(() => {
    expect(chatEntities.relationships.get('8@chat.example')?.type).toBe('pending_out');
  });
  expect(api).toHaveBeenCalledWith('/users/@me/relationships', {
    method: 'POST',
    body: JSON.stringify({ handle: '@Peer@chat.example' })
  });
  activeDmLink.dispatchEvent(
    new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 120 })
  );
  flushSync();
  expect(menuItem('Add Friend')).toBeUndefined();
  expect(menuItem('Friend Request Sent')?.disabled).toBe(true);

  // Right-click a different friend DM: includes "Open Conversation", blocks with in-flight guard, then swaps to "Unblock".
  otherDmLink.dispatchEvent(
    new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 160 })
  );
  flushSync();
  expect(menuItem('Open Conversation')).toBeDefined();
  expect(menuItem('Remove Friend')).toBeDefined();
  menuItem('Block User')!.click();
  flushSync();
  const block = document.querySelector<HTMLDialogElement>('dialog[open]')!;
  expect(block.textContent).toContain('@OtherFriend@remote.example');
  block.querySelector<HTMLButtonElement>('button[value="confirm"]')!.click();
  await vi.waitFor(() => expect(resolveBlock).toBeDefined());

  // Re-opening while block is still in flight disables relationship actions to prevent duplicate clicks.
  otherDmLink.dispatchEvent(
    new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 160 })
  );
  flushSync();
  expect(menuItem('Block User')?.disabled).toBe(true);
  expect(menuItem('Remove Friend')?.disabled).toBe(true);

  resolveBlock();
  await vi.waitFor(() => expect(chatEntities.isBlocked(otherFriend)).toBe(true));

  // Once blocked, "Remove Friend" and "Block User" are replaced by "Unblock".
  expect(menuItem('Remove Friend')).toBeUndefined();
  expect(menuItem('Block User')).toBeUndefined();
  expect(menuItem('Add Friend')).toBeUndefined();
  expect(menuItem('Unblock')?.disabled).toBe(false);
  menuItem('Unblock')!.click();
  await vi.waitFor(() => expect(chatEntities.isBlocked(otherFriend)).toBe(false));

  // Group DMs do not expose single-user profile/friend/block actions.
  groupDmLink.dispatchEvent(
    new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 200 })
  );
  flushSync();
  expect(menuItem('Open Conversation')).toBeDefined();
  expect(menuItem('View Profile')).toBeUndefined();
  expect(menuItem('Add Friend')).toBeUndefined();
  expect(menuItem('Remove Friend')).toBeUndefined();
  expect(menuItem('Block User')).toBeUndefined();
  menuItem('Leave Group')!.click();
  flushSync();
  await vi.waitFor(() =>
    expect(document.querySelector('dialog.kaede-action-dialog')).not.toBeNull()
  );
  const leaveDialog = document.querySelector<HTMLDialogElement>('dialog.kaede-action-dialog')!;
  expect(leaveDialog.textContent).toContain('Are you sure you want to leave Study Group?');
  leaveDialog.querySelector<HTMLButtonElement>('button[type="submit"]')!.click();
  await vi.waitFor(() =>
    expect(api).toHaveBeenCalledWith('/users/@me/channels/4%40chat.example/group/leave', {
      method: 'POST'
    })
  );
  await vi.waitFor(() => expect(groupDmLink.isConnected).toBe(false));
  expect(activeDmLink.isConnected).toBe(true);
});

it('keeps the member menu inside group settings and opens profiles on left click', async () => {
  api.mockImplementation(async (path: string) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels')
      return [
        {
          id: '2',
          origin_domain: 'chat.example',
          guild_id: null,
          type: 3,
          conversation_type: 'group',
          name: 'Study Group',
          owner_id: viewer.id,
          owner_domain: viewer.origin_domain,
          recipients: [peer],
          encryption_mode: 'plaintext'
        }
      ];
    if (path === room + '/calls/active') return { call: null, joined: false };
    return [];
  });
  chatEntities.ingestCurrentUser(viewer);
  component = mount(Route, { target: document.body });
  await vi.waitFor(() =>
    expect(document.querySelector('[aria-label="Show member list"]')).not.toBeNull()
  );
  document.querySelector<HTMLButtonElement>('[aria-label="Show member list"]')!.click();
  flushSync();
  const members = document.querySelector('[aria-label="Members"]')!;
  const rows = members.querySelectorAll('button.roster-member');
  expect(rows).toHaveLength(2);
  expect(rows[0].textContent).toContain('Owner');
  expect(rows[1].textContent).toContain(peer.username);
  const actions = members.querySelectorAll<HTMLButtonElement>('button[aria-haspopup="menu"]');
  expect(actions).toHaveLength(2);
  chatEntities.relationships.upsert({
    type: 'pending_in',
    user: peer,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z'
  });
  for (const trigger of actions) {
    trigger.click();
    flushSync();
    const menu = document.querySelector('[role="menu"]')!;
    expect(menu.textContent).toContain('Copy User ID');
    expect(menu.textContent?.includes('Message')).toBe(trigger === actions[1]);
    expect(menu.textContent?.includes('Accept Friend Request')).toBe(trigger === actions[1]);
    expect(menu.textContent).not.toContain('Add Friend');
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    flushSync();
    expect(document.activeElement).toBe(trigger);
  }
  members.querySelector<HTMLButtonElement>('[aria-label="Group settings"]')!.click();
  flushSync();
  const dialog = document.querySelector<HTMLDialogElement>('.group-dm-dialog')!;
  api.mockClear();
  dialog.querySelector<HTMLButtonElement>('.group-member-action')!.click();
  flushSync();
  await vi.waitFor(() =>
    expect(document.querySelector('dialog.kaede-action-dialog')).not.toBeNull()
  );
  const removeDialog = document.querySelector<HTMLDialogElement>('dialog.kaede-action-dialog')!;
  expect(removeDialog.textContent).toContain(
    'Are you sure you want to remove Peer from this group?'
  );
  removeDialog.querySelector<HTMLButtonElement>('button.secondary-button')!.click();
  await vi.waitFor(() => expect(document.querySelector('dialog.kaede-action-dialog')).toBeNull());

  dialog.querySelector<HTMLButtonElement>('.group-leave-button')!.click();
  flushSync();
  await vi.waitFor(() =>
    expect(document.querySelector('dialog.kaede-action-dialog')).not.toBeNull()
  );
  const leaveDialog = document.querySelector<HTMLDialogElement>('dialog.kaede-action-dialog')!;
  expect(leaveDialog.textContent).toContain('Are you sure you want to leave Study Group?');
  leaveDialog.querySelector<HTMLButtonElement>('button.secondary-button')!.click();
  await vi.waitFor(() => expect(document.querySelector('dialog.kaede-action-dialog')).toBeNull());
  expect(api).not.toHaveBeenCalled();
  expect(dialog.open).toBe(true);
  const [self, other] = dialog.querySelectorAll<HTMLButtonElement>('.group-member-profile');
  for (const row of [self, other]) {
    row.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
    flushSync();
    const menu = dialog.querySelector('[role="menu"]')!;
    expect(menu.textContent).toContain('View Profile');
    expect(menu.textContent?.includes('Block User')).toBe(row === other);
    expect(menu.textContent?.includes('Message')).toBe(row === other);
    expect(menu.textContent).not.toContain('Ban');
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    flushSync();
    expect(dialog.open).toBe(true);
  }
  other.click();
  flushSync();
  expect(dialog.open).toBe(false);
  await vi.waitFor(() =>
    expect(document.querySelector('[aria-label="Peer\'s profile"]')).not.toBeNull()
  );
});

it('hides Load earlier messages in a new unread DM with no earlier history and checks before boundary for around links', async () => {
  const onlyMessage: Message = {
    id: '10',
    origin_domain: 'chat.example',
    channel_id: '2',
    channel_domain: 'chat.example',
    author: peer,
    author_id: peer.id,
    author_domain: peer.origin_domain,
    content: 'Hey there',
    message_type: 0,
    flags: 0,
    client_nonce: null,
    referenced_message_id: null,
    referenced_message_domain: null,
    mention_user_refs: [],
    created_at: '2026-12-29T07:36:00Z',
    edited_at: null,
    deleted_at: null
  };
  api.mockImplementation(async (path: string) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels')
      return [
        {
          id: '2',
          origin_domain: 'chat.example',
          guild_id: null,
          type: 1,
          recipients: [peer],
          encryption_mode: 'plaintext'
        }
      ];
    if (path === '/users/@me/read-states')
      return [
        {
          channel_id: '2',
          channel_domain: 'chat.example',
          read_message_id: null,
          read_message_domain: null,
          first_unread_message_id: '10',
          first_unread_message_domain: 'chat.example',
          unread: true,
          unread_count: 1,
          mention_count: 0
        }
      ];
    if (path === room + '/messages') return [onlyMessage];
    if (path === room + '/messages?around=10%40chat.example') return [onlyMessage];
    if (path === room + '/messages?after=10%40chat.example&limit=1') return [];
    if (path === room + '/messages?before=10%40chat.example&limit=1') return [];
    if (path === room + '/calls/active') return { call: null, joined: false };
    return [];
  });

  chatEntities.ingestCurrentUser(viewer);
  initializeE2EE.mockResolvedValue(null);
  component = mount(Route, { target: document.body });
  flushSync();

  await vi.waitFor(() =>
    expect(document.querySelector('[role="log"]')?.textContent).toContain('Hey there')
  );
  expect(document.querySelector('.history-button')).toBeNull();
  expect(document.querySelector('[role="log"]')?.textContent).not.toContain(
    'Load earlier messages'
  );
  expect(api).not.toHaveBeenCalledWith(room + '/messages?around=10%40chat.example');

  await unmount(component);
  api.mockClear();
  pageState.url = new URL('https://chat.example/home/2?around=10@chat.example');
  component = mount(Route, { target: document.body });
  flushSync();

  await vi.waitFor(() =>
    expect(document.querySelector('[role="log"]')?.textContent).toContain('Hey there')
  );
  expect(api).toHaveBeenCalledWith(room + '/messages?before=10%40chat.example&limit=1');
  expect(document.querySelector('.history-button')).toBeNull();

  await unmount(component);
  api.mockImplementation(async (path: string) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels')
      return [
        {
          id: '2',
          origin_domain: 'chat.example',
          guild_id: null,
          type: 1,
          recipients: [peer],
          encryption_mode: 'plaintext'
        }
      ];
    if (path === room + '/messages?around=10%40chat.example') return [onlyMessage];
    if (path === room + '/messages?after=10%40chat.example&limit=1') return [];
    if (path === room + '/messages?before=10%40chat.example&limit=1')
      return [{ ...onlyMessage, id: '9', content: 'Earlier message' }];
    if (path === room + '/calls/active') return { call: null, joined: false };
    return [];
  });
  component = mount(Route, { target: document.body });
  flushSync();

  await vi.waitFor(() =>
    expect(document.querySelector('.history-button')?.textContent).toContain(
      'Load earlier messages'
    )
  );
});
