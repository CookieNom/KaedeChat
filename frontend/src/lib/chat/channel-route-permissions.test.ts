// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/client';
import { mount, unmount, flushSync, tick } from 'svelte';
import Route from '../../routes/(app)/g/[guildId]/[channelId]/+page.svelte';
import { acknowledgeEncryptedRoom } from '$lib/e2ee/disclosures';
import { Permission } from '$lib/generated/permissions';
import { chatEntities } from '$lib/stores/entities.svelte';
import type { Channel, Guild, Message } from './types';
import { contentSafety, invalidateContentSafety } from './content-safety.svelte';
import { applyTtsPreferences } from './tts';
import { interactionResponses } from './interaction-responses.svelte';
import { authenticatedGateway } from '$lib/gateway/runtime.svelte';
import { activeVoice } from '$lib/voice/active.svelte';
const network = vi.hoisted(() => ({
  api: vi.fn(),
  initializeE2EE: vi.fn().mockResolvedValue(null),
  setParams: (_params: { guildId: string; channelId: string }) => {},
  setUrl: (_url: URL) => {},
  page: {
    route: { id: '/(app)/g/[guildId]/[channelId]' },
    params: { guildId: '1@chat.example', channelId: '2@chat.example' },
    url: new URL('https://chat.example/g/1/2')
  }
}));
const navigation = vi.hoisted(() => ({ beforeNavigate: vi.fn(), goto: vi.fn() }));
vi.mock('$app/navigation', () => navigation);
vi.mock('$app/state', async () => {
  const { writable, fromStore } = await import('svelte/store');
  const params = writable(network.page.params);
  const reactiveParams = fromStore(params);
  network.setParams = params.set;
  const url = writable(network.page.url);
  const reactiveUrl = fromStore(url);
  network.setUrl = url.set;
  return {
    page: {
      get params() {
        return reactiveParams.current;
      },
      get url() {
        return reactiveUrl.current;
      }
    }
  };
});
vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api: network.api
}));
vi.mock('$lib/auth/config', () => ({
  loadAuthConfiguration: vi
    .fn()
    .mockResolvedValue({ e2ee_activation_enabled: false, gif_picker_enabled: false })
}));
vi.mock('$lib/e2ee/client', async (original) => ({
  ...(await original<typeof import('$lib/e2ee/client')>()),
  initializeE2EE: network.initializeE2EE
}));
vi.mock('$lib/gateway/runtime.svelte', () => ({
  setDetachedHistoryChannel: vi.fn(),
  clearDetachedHistoryChannel: vi.fn(),
  authenticatedGateway: {
    client: Object.assign(new EventTarget(), {
      subscribeMembers: vi.fn(),
      releaseMembers: vi.fn(),
      requestChannelInfo: vi.fn(),
      setPresence: vi.fn(),
      typing: vi.fn()
    })
  }
}));
vi.mock('$lib/voice/session', async (original) => ({
  ...(await original<typeof import('$lib/voice/session')>()),
  VoiceSession: class extends EventTarget {
    connected = true;
    connecting = false;
    encrypted = false;
    microphone = false;
    deafened = false;
    camera = false;
    screen = false;
    canSpeak = true;
    canStream = true;
    pushToTalkRequired = false;
    participants = () => [];
    prioritySpeakers = () => new Set();
    tiles = () => [];
    attachAudio = () => () => undefined;
    watchCameras = () => () => undefined;
    reconcileBrowserPermissions = vi.fn().mockResolvedValue(undefined);
    reconcileParticipantPermissions = vi.fn().mockResolvedValue(undefined);
    disconnect = vi.fn().mockResolvedValue(undefined);
  }
}));
let guild: Guild;
let commands: unknown[];
let occupants: Record<string, unknown[]>;
let component: ReturnType<typeof mount> | undefined;
const root = '/guilds/1%40chat.example';
const room = '/channels/2%40chat.example';
const actor = {
  id: '7',
  origin_domain: 'chat.example',
  username: 'Actor',
  handle: 'Actor@chat.example',
  display_name: null,
  avatar_hash: null
};
const message = {
  id: '10',
  origin_domain: 'chat.example',
  channel_id: '2',
  channel_domain: 'chat.example',
  author: actor,
  author_id: '7',
  author_domain: 'chat.example',
  content: 'Private channel history',
  flags: 0,
  message_type: 0,
  created_at: '2026-01-01T00:00:00Z',
  edited_at: null,
  attachments: [],
  embeds: [],
  components: [],
  reactions: [],
  sticker_items: []
} as unknown as Message;
const dispatch = (t: string, d: unknown) =>
  authenticatedGateway.client.dispatchEvent(new CustomEvent('dispatch', { detail: { t, d } }));
async function render(
  selector = [2, 13].includes(guild.channels![0].type) ? '.voice-panel' : 'textarea'
) {
  component = mount(Route, { target: document.body });
  flushSync();
  await vi.waitFor(() => expect(document.querySelector(selector)).not.toBeNull());
  await tick();
}
beforeEach(() => {
  contentSafety.ready = true;
  network.initializeE2EE.mockReset().mockResolvedValue(null);
  network.setParams({ guildId: '1@chat.example', channelId: '2@chat.example' });
  network.setUrl(network.page.url);
  vi.mocked(authenticatedGateway.client.subscribeMembers).mockClear();
  commands = [];
  occupants = {};
  const permissions = (
    Permission.VIEW_CHANNEL |
    Permission.SEND_MESSAGES |
    Permission.READ_MESSAGE_HISTORY
  ).toString();
  guild = {
    id: '1',
    origin_domain: 'chat.example',
    name: 'Private Guild',
    description: null,
    icon_hash: null,
    permission_generation: '1',
    unavailable: false,
    owner_id: '99',
    owner_domain: 'chat.example',
    permissions,
    roles: [],
    channels: [
      {
        id: '2',
        origin_domain: 'chat.example',
        guild_id: '1',
        guild_domain: 'chat.example',
        type: 0,
        name: 'general',
        permissions,
        position: 0,
        encryption_mode: 'plaintext',
        rate_limit_per_user: 0
      } as Channel
    ]
  } as Guild;
  vi.spyOn(window.location, 'assign').mockImplementation(() => {});
  network.api.mockReset().mockImplementation(async (path: string) => {
    if (path.endsWith('/application-commands')) return commands;
    if (path.endsWith('/voice/occupancy')) return { participants: occupants[path] ?? [] };
    if (path.endsWith('/voice/move')) return {};
    if (path.endsWith('/interactions')) return { interaction_ref: '90@chat.example' };
    if (path.startsWith('/applications/directory')) return { items: [], total: 0, has_more: false };
    if (path.startsWith('/users/@me/applications')) return [];
    if (path === root) return structuredClone(guild);
    if (path === room) return structuredClone(guild.channels![0]);
    if (path === '/users/@me') return structuredClone(actor);
    if (path === '/users/@me/settings')
      return { locale: 'en-US', theme: 'system', notification_settings: {} };
    if (path === '/users/@me/guilds') return [structuredClone(guild)];
    if (path === `${room}/messages`) return [structuredClone(message)];
    if (path === `${root}/threads/active`)
      return { threads: [], members: [], has_more: false, next_cursor: null };
    if (path.endsWith('/moderation-status')) return { timed_out: false, timeout_until: null };
    if (
      path === '/users/@me/read-states' ||
      path === '/users/@me/emojis' ||
      path === '/users/@me/stickers' ||
      path.includes('/pins') ||
      path.endsWith('/application-commands') ||
      path.endsWith('/scheduled-events')
    )
      return [];
    if (path.endsWith('/ack')) return {};
    throw new Error(`Unexpected route request: ${path}`);
  });
});
afterEach(async () => {
  if (component) await unmount(component);
  component = undefined;
  chatEntities.clearSession();
  interactionResponses.reset();
  document.body.replaceChildren();
  vi.restoreAllMocks();
});

describe('live channel route permissions', () => {
  it('keeps the reader on older forum posts until they scroll back to the top', async () => {
    const forum = guild.channels![0];
    forum.type = 15;
    const post = {
      ...forum,
      id: '11',
      type: 11,
      parent_id: forum.id,
      parent_domain: forum.origin_domain
    };
    const older = {
      ...post,
      id: '10',
      name: 'Older post',
      starter_message: { ...message, channel_id: '10', content: 'Older preview' }
    };
    const incoming = { ...post, id: '12', name: 'New post' };
    const originalApi = network.api.getMockImplementation()!;
    let latest = post;
    network.api.mockImplementation(async (path: string, ...args: unknown[]) => {
      if (path.startsWith(`${room}/threads?`)) {
        if (path.includes('cursor=next')) return { threads: [older], has_more: false };
        return { threads: [latest], has_more: true, next_cursor: 'next' };
      }
      return originalApi(path, ...args);
    });
    await render('.forum-posts a');
    const view = document.querySelector<HTMLElement>('.forum-view')!;
    const scroll = (top: number) => {
      view.scrollTop = top;
      flushSync(() => view.dispatchEvent(new Event('scroll')));
    };
    scroll(500);
    await vi.waitFor(() => expect(view.textContent).toContain(older.name));
    vi.useFakeTimers();
    try {
      latest = incoming;
      dispatch('THREAD_LIST_SYNC', { threads: [incoming, post] });
      dispatch('THREAD_CREATE', incoming);
      await tick();
      await vi.advanceTimersByTimeAsync(500);
      expect(view.textContent).toContain(older.name);
      expect(view.textContent).not.toContain(incoming.name);
      expect(view.textContent).toContain('Older preview');
      dispatch('MESSAGE_DELETE', older.starter_message);
      await tick();
      expect(view.textContent).not.toContain('Older preview');
      scroll(0);
      await vi.advanceTimersByTimeAsync(500);
      expect(view.querySelector('.post-title')?.textContent).toContain(incoming.name);
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps a forum search usable when a new post arrives during the request', async () => {
    const forum = guild.channels![0];
    forum.type = 15;
    const post = {
      ...forum,
      type: 11,
      id: '12',
      name: 'Gardening',
      parent_id: forum.id,
      parent_domain: forum.origin_domain
    };
    const originalApi = network.api.getMockImplementation()!;
    let finishSearch!: () => void;
    const pending = new Promise<void>((resolve) => (finishSearch = resolve));
    const queries: string[] = [];
    network.api.mockImplementation(async (path: string, ...args: unknown[]) => {
      if (path.startsWith(`${room}/threads?`)) {
        const query = new URL(path, network.page.url).searchParams.get('query');
        if (!query) return { threads: [] };
        queries.push(query);
        if (queries.length === 1) await pending;
        return { threads: [post] };
      }
      return originalApi(path, ...args);
    });
    await render('.forum-search input');
    const search = document.querySelector<HTMLInputElement>('.forum-search input')!;
    vi.useFakeTimers();
    try {
      search.value = 'garden';
      flushSync(() => search.dispatchEvent(new Event('input')));
      await vi.advanceTimersByTimeAsync(300);
      dispatch('THREAD_CREATE', post);
      await tick();
      await vi.advanceTimersByTimeAsync(500);
      expect(queries).toEqual(['garden']);
      finishSearch();
      await vi.advanceTimersByTimeAsync(500);
      expect(queries).toEqual(['garden', 'garden']);
      expect(document.querySelector('.post-title')?.textContent).toContain(post.name);
      expect(search.value).toBe('garden');
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(['profile', 'roster'])(
    'keeps the selected member when an owner opens a ban confirmation from the %s',
    async (source) => {
      guild.owner_id = actor.id;
      guild.permissions = Permission.ADMINISTRATOR.toString();
      const target = { ...actor, id: '8', username: 'Target', handle: 'Target@chat.example' };
      const banPath = `${root}/bans/8%40chat.example`;
      const originalApi = network.api.getMockImplementation()!;
      network.api.mockImplementation(async (path: string, ...args: unknown[]) => {
        if (path === banPath) return;
        if (path === '/users/@me/relationships') return [];
        return originalApi(path, ...args);
      });
      await render();
      dispatch('GUILD_MEMBERS_CHUNK', {
        guild_id: guild.id,
        guild_domain: guild.origin_domain,
        members: [
          { guild_id: guild.id, guild_domain: guild.origin_domain, user: target, role_ids: [] }
        ]
      });
      await tick();
      const row = document.querySelector<HTMLButtonElement>('.roster-member')!;
      if (source === 'roster') {
        const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true });
        row.dispatchEvent(event);
        await tick();
        expect(event.defaultPrevented).toBe(true);
        expect(document.querySelector('.user-popover')).toBeNull();
        expect(document.querySelector('.app-context-menu')?.textContent).toContain('Add Friend');
        expect(document.querySelector('.app-context-menu')?.textContent).toContain('Timeout');
        expect(document.querySelector('.app-context-menu')?.textContent).toContain('Kick');
      } else {
        row.click();
        await tick();
        document
          .querySelector<HTMLButtonElement>('.user-popover-icon-btn[aria-label="More options"]')!
          .click();
        await tick();
      }
      const ban = Array.from(
        document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')
      ).find((button) => button.textContent?.trim() === 'Ban');
      ban!.click();
      await tick();
      expect(document.querySelector('#moderation-dialog-title')?.textContent).toContain('Target');
      expect(network.api).not.toHaveBeenCalledWith(banPath, expect.anything());
      document
        .querySelector<HTMLButtonElement>('.confirmation-dialog button[type="submit"]')!
        .click();
      expect(network.api).toHaveBeenCalledWith(banPath, expect.objectContaining({ method: 'PUT' }));
      await vi.waitFor(() => expect(document.querySelector('.roster-member')).toBeNull());
    }
  );

  it.each([0, 1])(
    'reconciles a live reaction when history already contains %i reactions',
    async (count) => {
      const originalApi = network.api.getMockImplementation()!;
      network.api.mockImplementation(async (path: string, ...args: unknown[]) => {
        if (path === room + '/messages') {
          dispatch('MESSAGE_REACTION_ADD', {
            id: message.id,
            origin_domain: message.origin_domain,
            reaction: '👋',
            user_id: actor.id,
            user_domain: actor.origin_domain
          });
          return [{ ...message, reaction_counts: { '👋': count } }];
        }
        if (path === room + '/messages?around=10%40chat.example&limit=1')
          return [{ ...message, reaction_counts: { '👋': 1 }, reacted_emoji: ['👋'] }];
        return originalApi(path, ...args);
      });
      await render();
      await vi.waitFor(() =>
        expect(chatEntities.messages.get('10@chat.example')).toMatchObject({
          reaction_counts: { '👋': 1 },
          reacted_emoji: ['👋']
        })
      );
    }
  );

  it('keeps the wave count already applied by the gateway', async () => {
    await render();
    const key = '10@chat.example';
    chatEntities.messages.update(key, (item) => ({
      ...item,
      reaction_counts: { '👋': 1 },
      reacted_emoji: ['👋']
    }));
    dispatch('MESSAGE_REACTION_ADD', {
      id: message.id,
      origin_domain: message.origin_domain,
      reaction: '👋',
      user_id: actor.id,
      user_domain: actor.origin_domain
    });
    expect(chatEntities.messages.get(key)?.reaction_counts).toEqual({ '👋': 1 });
  });

  const poll: NonNullable<Message['poll']> = {
    question: { text: 'Pick one', emoji: null },
    answers: [
      { answer_id: 1, poll_media: { text: 'A', emoji: null } },
      { answer_id: 2, poll_media: { text: 'B', emoji: null } }
    ],
    expiry: '2099-01-01T00:00:00Z',
    allow_multiselect: false,
    layout_type: 1,
    results: {
      is_finalized: false,
      answer_counts: [
        { id: 1, count: 1, me_voted: true },
        { id: 2, count: 0, me_voted: false }
      ]
    }
  };
  const vote = {
    message_id: message.id,
    message_domain: message.origin_domain,
    channel_id: message.channel_id,
    channel_domain: message.channel_domain,
    user_id: actor.id,
    user_domain: actor.origin_domain,
    answer_id: 1
  };

  it('counts a poll vote only once after the gateway updates the shared message', async () => {
    await render();
    const key = '10@chat.example';
    chatEntities.messages.update(key, (item) => ({ ...item, poll }));
    dispatch('MESSAGE_POLL_VOTE_ADD', vote);
    expect(chatEntities.messages.get(key)?.poll?.results.answer_counts[0].count).toBe(1);
  });

  it('keeps the original poll text and refreshes again if another vote races the first refresh', async () => {
    const originalApi = network.api.getMockImplementation()!;
    let requests = 0;
    network.api.mockImplementation(async (path: string, ...args: unknown[]) => {
      if (path === room + '/messages') {
        dispatch('MESSAGE_POLL_VOTE_ADD', vote);
        return [{ ...message, poll }];
      }
      if (path === room + '/messages?around=10%40chat.example&limit=1') {
        if (++requests === 1) {
          dispatch('MESSAGE_POLL_VOTE_ADD', { ...vote, user_id: '8' });
          return [{ ...message, poll }];
        }
        const fresh = structuredClone(poll);
        fresh.results.answer_counts[0].count = 2;
        fresh.question.text = 'Different text';
        return [{ ...message, poll: fresh }];
      }
      return originalApi(path, ...args);
    });
    await render();
    await vi.waitFor(() =>
      expect(chatEntities.messages.get('10@chat.example')?.poll).toMatchObject({
        question: poll.question,
        results: {
          answer_counts: [
            { id: 1, count: 2, me_voted: true },
            { id: 2, count: 0 }
          ]
        }
      })
    );
  });

  it('reads verified history while a rekey keeps sending disabled', async () => {
    Object.assign(guild.channels![0], { encryption_mode: 'e2ee', encryption_state: 'rekeying' });
    const originalApi = network.api.getMockImplementation()!;
    network.api.mockImplementation(async (path: string, ...args: unknown[]) =>
      path === room + '/messages'
        ? [{ ...message, content: null, e2ee: { version: 2 } }]
        : originalApi(path, ...args)
    );
    acknowledgeEncryptedRoom('7@chat.example', '2@chat.example');
    network.initializeE2EE.mockResolvedValue({
      decryptMessages: async (_channel: Channel, messages: Message[]) =>
        messages.map(() => ({ content: 'Verified old message', attachments: [] })),
      safetyNumber: async () => ''
    });
    component = mount(Route, { target: document.body });
    flushSync();
    await vi.waitFor(() => expect(document.body.textContent).toContain('Verified old message'));
    expect(document.querySelector('textarea:not(:disabled)')).toBeNull();
  });

  it('sends the guild invite to selected people and retries only the failed DM', async () => {
    guild.channels![0].permissions = (
      BigInt(guild.channels![0].permissions!) | Permission.CREATE_INVITE
    ).toString();
    const people = ['Alice', 'Bob'].map((username, index) => ({
      ...actor,
      id: String(index + 10),
      username,
      handle: username + '@chat.example'
    }));
    const dms = people.map((user) => ({
      ...guild.channels![0],
      id: user.id,
      guild_id: null,
      guild_domain: null,
      type: 1,
      recipients: [user]
    }));
    const base = network.api.getMockImplementation()!;
    const deliveries: Array<{ path: string; body: string }> = [];
    let acceptAlice!: () => void;
    network.api.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === root + '/invites') return { code: 'abcd1234' };
      if (path === '/users/@me/channels') return dms;
      if (options?.method === 'POST' && path.endsWith('/messages')) {
        deliveries.push({ path, body: String(options.body) });
        if (deliveries.length === 1)
          await new Promise<void>((resolve) => {
            acceptAlice = resolve;
          });
        if (path === '/channels/11%40chat.example/messages') {
          if (deliveries.length === 2) throw new Error('Try again later.');
          if (deliveries.length === 3) return { delivery_status: 'failed' };
        }
        return {};
      }
      return base(path, options);
    });
    await render();
    document.querySelector<HTMLButtonElement>('.guild-quick-invite')!.click();
    const pane = () => document.querySelector<HTMLDialogElement>('.quick-invite-dialog')!;
    const select = (name: string) =>
      [...pane().querySelectorAll<HTMLButtonElement>('[aria-pressed]')].find((button) =>
        button.textContent?.includes(name)
      )!;
    const send = () => pane().querySelector<HTMLButtonElement>('.send-invite')!;
    const link = 'https://chat.example/invite/abcd1234';
    await vi.waitFor(() =>
      expect(pane().querySelector<HTMLInputElement>('input[readonly]')?.value).toBe(link)
    );
    expect(send().disabled).toBe(true);
    select('Alice').click();
    const search = pane().querySelector<HTMLInputElement>('input[type="search"]')!;
    search.value = 'bob';
    search.dispatchEvent(new Event('input', { bubbles: true }));
    await tick();
    expect(select('Alice')).toBeUndefined();
    select('Bob').click();
    await tick();
    send().click();
    await tick();
    expect(send().disabled).toBe(true);
    expect(select('Bob').disabled).toBe(true);
    expect(deliveries.map((item) => JSON.parse(item.body).content)).toEqual([link, link]);
    acceptAlice();
    await vi.waitFor(() =>
      expect(pane().querySelector('[role="alert"]')?.textContent).toContain('Bob')
    );
    expect(select('Bob').getAttribute('aria-pressed')).toBe('true');
    send().click();
    await vi.waitFor(() =>
      expect(pane().querySelector('[role="alert"]')?.textContent).toContain('Could not send')
    );
    expect(deliveries[2]).toEqual(deliveries[1]);
    send().click();
    await vi.waitFor(() => expect(pane().textContent).toContain('2 invites sent.'));
    expect(deliveries).toHaveLength(4);
    expect(deliveries[3].path).toBe(deliveries[2].path);
    expect(JSON.parse(deliveries[3].body).client_nonce).not.toBe(
      JSON.parse(deliveries[2].body).client_nonce
    );
    expect(select('Bob').disabled).toBe(true);
    expect(network.api.mock.calls.filter(([path]) => path === root + '/invites')).toHaveLength(1);
  });

  it('keeps guild navigation and members mounted while the next channel loads', async () => {
    guild.channels!.push({ ...guild.channels![0], id: '3', name: 'other' });
    const originalApi = network.api.getMockImplementation()!;
    network.api.mockImplementation(async (path: string, ...args: unknown[]) => {
      if (path === '/channels/3%40chat.example') return structuredClone(guild.channels![1]);
      if (path === '/channels/3%40chat.example/messages') return [];
      return originalApi(path, ...args);
    });
    await render();
    dispatch('GUILD_MEMBER_LIST_UPDATE', {
      guild_id: '1',
      guild_domain: 'chat.example',
      ops: [
        {
          op: 'SYNC',
          range: [0, 99],
          items: [
            {
              guild_id: '1',
              guild_domain: 'chat.example',
              user: actor,
              role_ids: [],
              presence: 'online'
            }
          ]
        }
      ]
    });
    await tick();
    expect(document.querySelector('.member-roster')?.textContent).toContain('Actor');

    const navigation = document.querySelector('#guild-channel-navigation')!;
    const channelLink = navigation.querySelector('a[aria-current="page"]')!;
    let finishLoading!: (value: Guild) => void;
    const pendingGuild = new Promise<Guild>((resolve) => (finishLoading = resolve));
    network.api.mockImplementation(async (path: string, ...args: unknown[]) => {
      if (path === root) return pendingGuild;
      if (path === '/channels/3%40chat.example') return structuredClone(guild.channels![1]);
      if (path === '/channels/3%40chat.example/messages') return [];
      return originalApi(path, ...args);
    });

    network.setParams({ guildId: '1@chat.example', channelId: '3@chat.example' });
    await vi.waitFor(() => expect(network.api).toHaveBeenCalledWith('/channels/3%40chat.example'));
    await tick();
    expect(navigation.textContent).toContain('Private Guild');
    expect(channelLink.isConnected).toBe(true);
    expect(document.body.textContent).not.toContain('Private channel history');
    expect(document.querySelector('textarea')?.disabled).toBe(true);
    expect(document.querySelector('.member-roster')?.textContent).toContain('Actor');
    expect(chatEntities.members.values).toHaveLength(1);
    expect(authenticatedGateway.client.subscribeMembers).toHaveBeenCalledTimes(1);
    finishLoading(structuredClone(guild));
    await vi.waitFor(() => expect(document.querySelector('textarea')?.disabled).toBe(false));
    expect(channelLink.isConnected).toBe(true);

    network.setParams({ guildId: '9@chat.example', channelId: '4@chat.example' });
    await tick();
    expect(channelLink.isConnected).toBe(false);
    expect(navigation.textContent).not.toContain('Private Guild');
  });

  it('preserves the draft without reloading when the same account profile refreshes', async () => {
    await render();
    const composer = document.querySelector('textarea')!;
    composer.value = 'Unsent draft';
    composer.dispatchEvent(new Event('input', { bubbles: true }));
    await tick();
    network.api.mockClear();
    chatEntities.ingestCurrentUser({ ...actor, display_name: 'Updated profile' });
    await tick();
    expect(document.querySelector('textarea')!.value).toBe('Unsent draft');
    expect(network.api.mock.calls.some(([path]) => path === '/users/@me')).toBe(false);
    composer.value = '';
    composer.dispatchEvent(new Event('input', { bubbles: true }));
    await tick();
  });

  it('keeps history-backed controls behind READ_MESSAGE_HISTORY', async () => {
    guild.channels![0].permissions = (
      Permission.VIEW_CHANNEL | Permission.SEND_MESSAGES
    ).toString();
    await render();
    expect(document.body.textContent).toContain('Message history is unavailable');
    expect(document.querySelector('[aria-label="Show pinned messages"]')).toBeNull();
    expect(document.querySelector('[aria-label="Search messages"]')).toBeNull();
    expect(
      network.api.mock.calls.some(
        ([path]) =>
          path.includes('/messages') || path.includes('/pins') || path.includes('/threads')
      )
    ).toBe(false);
  });

  it('purges and leaves a channel when live access is revoked', async () => {
    await render();
    expect(chatEntities.messages.get('10@chat.example')?.content).toBe('Private channel history');
    dispatch('CHANNEL_ACCESS_REVOKED', {
      guild_id: '1',
      guild_domain: 'chat.example',
      channel_id: '2',
      channel_domain: 'chat.example'
    });
    await tick();
    expect(window.location.assign).toHaveBeenCalledWith('/home');
    expect(chatEntities.channels.get('2@chat.example')).toBeUndefined();
    expect(chatEntities.messages.get('10@chat.example')).toBeUndefined();
    expect(document.body.textContent).not.toContain('Private channel history');
    expect(document.querySelector('[aria-label="Show pinned messages"]')).toBeNull();
  });

  it('purges and leaves active guild routes after normalized access loss', async () => {
    await render();
    expect(chatEntities.messages.get('10@chat.example')?.content).toBe('Private channel history');
    chatEntities.removeGuild(guild);
    await tick();
    expect(window.location.assign).toHaveBeenCalledWith('/home');
    expect(chatEntities.messages.get('10@chat.example')).toBeUndefined();
    expect(document.body.textContent).not.toContain('Private channel history');
    expect(document.querySelector('textarea')).toBeNull();
  });
});

describe('channel menus and voice actions', () => {
  it('keeps the same voice session through a user settings visit and disconnects on teardown', async () => {
    guild.channels![0].type = 2;
    guild.channels![0].permissions = (Permission.VIEW_CHANNEL | Permission.CONNECT).toString();
    await render();
    const session = activeVoice.session!;
    const cancel = vi.fn();
    const profile = document.querySelector<HTMLAnchorElement>(
      '.account-panel a[href$="#profile"]'
    )!;
    const openSettings = navigation.beforeNavigate.mock.lastCall![0];
    openSettings({
      from: network.page,
      to: { route: { id: '/(app)/settings' }, url: new URL(profile.href) },
      cancel
    });
    expect(cancel).toHaveBeenCalledOnce();
    const settings = new URL(navigation.goto.mock.lastCall![0], network.page.url);
    expect(settings.pathname).toBe(network.page.url.pathname);
    expect(settings.hash).toBe('#profile');
    network.setUrl(settings);
    await tick();
    await vi.dynamicImportSettled();
    await vi.waitFor(() => expect(document.querySelector('dialog[open] #profile')).not.toBeNull());
    const back = document.querySelector<HTMLAnchorElement>('dialog[open] .settings-back')!;
    expect(back.textContent).toContain('Back to call');
    expect(activeVoice.session).toBe(session);
    const destination = new URL(back.getAttribute('href')!, settings);
    expect(destination.href).toBe(network.page.url.href);
    network.setUrl(destination);
    await tick();
    expect(back.isConnected).toBe(false);
    expect(activeVoice.session).toBe(session);
    expect(session.disconnect).not.toHaveBeenCalled();
    await unmount(component!);
    component = undefined;
    expect(session.disconnect).toHaveBeenCalledOnce();
  });

  it.each([false, true])(
    'marks the latest channel message unread and preserves intervening unread messages (arrival: %s)',
    async (arrival) => {
      const base = network.api.getMockImplementation()!;
      let unread = false;
      const writes: unknown[] = [];
      network.api.mockImplementation(async (path: string, options?: RequestInit) => {
        if (path === '/users/@me/read-states')
          return [
            {
              channel_id: '2',
              channel_domain: 'chat.example',
              last_message_id: message.id,
              last_message_domain: 'remote.example',
              read_message_id: unread ? null : message.id,
              read_message_domain: unread ? null : 'remote.example',
              first_unread_message_id: unread ? message.id : null,
              first_unread_message_domain: unread ? 'remote.example' : null,
              read_version: 4,
              unread,
              unread_count: unread ? 1 : 0,
              mention_count: 0
            }
          ];
        if (path === `${room}/ack`) {
          const body = JSON.parse(String(options?.body));
          writes.push(body);
          if (body.mark_unread) unread = true;
          return;
        }
        return base(path, options);
      });
      await render();
      const openMenu = async () => {
        document
          .querySelector<HTMLElement>('.channel-row a')!
          .dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
        await tick();
      };
      const action = (label: string) =>
        Array.from(document.querySelectorAll<HTMLButtonElement>('button[role="menuitem"]')).find(
          (item) => item.textContent?.trim() === label
        );
      await openMenu();
      writes.length = 0; // Ignore automatic acknowledgements on initial load.
      unread = arrival;
      action('Mark Unread')!.click();
      await vi.waitFor(() =>
        expect(document.querySelector('.read-position-banner')).not.toBeNull()
      );
      expect(writes).toEqual(
        arrival
          ? []
          : [{ message_id: `${message.id}@remote.example`, mark_unread: true, read_version: 4 }]
      );
      await openMenu();
      expect(action('Mark Unread')).toBeUndefined();
      expect(action('Mark as Read')).toBeDefined();
    }
  );

  it('discovers invite and webhook-only channel settings with the correct initial panel', async () => {
    guild.channels![0].permissions = (
      Permission.VIEW_CHANNEL |
      Permission.SEND_MESSAGES |
      Permission.CREATE_INVITE
    ).toString();
    await render();
    const openMenu = async () => {
      document
        .querySelector<HTMLElement>('.channel-row a')!
        .dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
      await tick();
    };
    const manage = () =>
      Array.from(document.querySelectorAll<HTMLAnchorElement>('a[role="menuitem"]')).find(
        (item) => item.textContent?.replace(/\s+/g, ' ').trim() === 'Manage Channel'
      )!;
    await openMenu();
    expect(new URL(manage().href).searchParams.get('panel')).toBe('invites');
    dispatch('CHANNEL_PERMISSION_UPDATE', {
      channel_id: '2',
      channel_domain: 'chat.example',
      permissions: (
        Permission.VIEW_CHANNEL |
        Permission.SEND_MESSAGES |
        Permission.MANAGE_WEBHOOKS
      ).toString()
    });
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await tick();
    await openMenu();
    expect(new URL(manage().href).searchParams.get('panel')).toBe('integrations');
    expect(manage().pathname).toContain('/2%40chat.example/settings');
    dispatch('CHANNEL_PERMISSION_UPDATE', {
      channel_id: '2',
      channel_domain: 'chat.example',
      permissions: (Permission.VIEW_CHANNEL | Permission.SEND_MESSAGES).toString()
    });
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await tick();
    await openMenu();
    expect(manage()).toBeUndefined();
  });

  it('requires MOVE_MEMBERS in both voice move channels', async () => {
    guild.actor_highest_role_id = '6';
    guild.roles = [
      { id: '5', origin_domain: 'chat.example', name: 'Member', position: 1, permissions: '0' },
      { id: '6', origin_domain: 'chat.example', name: 'Moderator', position: 5, permissions: '0' }
    ] as Guild['roles'];
    const source = {
      ...guild.channels![0],
      id: '3',
      name: 'Source voice',
      type: 2,
      permissions: (Permission.VIEW_CHANNEL | Permission.MOVE_MEMBERS).toString()
    };
    const destination = {
      ...source,
      id: '4',
      name: 'Destination voice',
      permissions: Permission.VIEW_CHANNEL.toString()
    };
    guild.channels!.push(source, destination);
    occupants['/channels/3%40chat.example/voice/occupancy'] = [
      {
        identity: '8@chat.example',
        user_id: '8',
        user_domain: 'chat.example',
        room: 'g.1.3',
        channel_id: '3',
        guild_id: '1',
        joined_at: 1
      }
    ];
    await render();
    dispatch('GUILD_MEMBERS_CHUNK', {
      guild_id: '1',
      guild_domain: 'chat.example',
      members: [
        {
          guild_id: '1',
          guild_domain: 'chat.example',
          user: { ...actor, id: '8', username: 'Target' },
          role_ids: ['5']
        }
      ]
    });
    await tick();
    const target = () =>
      document.querySelector<HTMLButtonElement>('[aria-label="People in Source voice"] button')!;
    const drop = async () => {
      target().dispatchEvent(
        new DragEvent('dragstart', {
          bubbles: true,
          cancelable: true,
          dataTransfer: new DataTransfer()
        })
      );
      Array.from(document.querySelectorAll<HTMLElement>('.channel-row a'))
        .find((item) => item.textContent?.includes('Destination voice'))!
        .dispatchEvent(
          new DragEvent('drop', {
            bubbles: true,
            cancelable: true,
            dataTransfer: new DataTransfer()
          })
        );
      await tick();
    };
    const moves = () => network.api.mock.calls.filter(([path]) => path.endsWith('/voice/move'));
    await vi.waitFor(() => expect(target()).not.toBeNull());
    expect(target().getAttribute('draggable')).toBe('true');
    await drop();
    expect(moves()).toEqual([]);
    dispatch('CHANNEL_PERMISSION_UPDATE', {
      channel_id: '4',
      channel_domain: 'chat.example',
      permissions: source.permissions
    });
    dispatch('CHANNEL_PERMISSION_UPDATE', {
      channel_id: '3',
      channel_domain: 'chat.example',
      permissions: Permission.VIEW_CHANNEL.toString()
    });
    await tick();
    expect(target().getAttribute('draggable')).toBe('false');
    await drop();
    expect(moves()).toEqual([]);
    dispatch('CHANNEL_PERMISSION_UPDATE', {
      channel_id: '3',
      channel_domain: 'chat.example',
      permissions: source.permissions
    });
    await tick();
    await drop();
    expect(moves()).toHaveLength(1);
    expect(moves()[0][0]).toBe('/guilds/1%40chat.example/members/8%40chat.example/voice/move');
    expect(JSON.parse(moves()[0][1].body)).toEqual({ channel_id: '4@chat.example' });
  });

  it.each([2, 13])('does not offer slash-command apps in voice channel type %s', async (type) => {
    guild.channels![0].type = type;
    guild.channels![0].permissions = (
      Permission.VIEW_CHANNEL | Permission.USE_APPLICATION_COMMANDS
    ).toString();
    commands = [
      {
        id: '5',
        application_ref: '6@apps.example',
        application_name: 'Helper',
        integration_type: 'guild_install',
        interaction_context: 'guild',
        name: 'echo',
        type: 'chat_input',
        description: 'Echo a word',
        options: [{ name: 'word', type: 'string', description: 'Word to echo', required: true }]
      }
    ];
    await render();
    expect(document.querySelector('[aria-label="Open Apps"]')).toBeNull();
    expect(document.querySelector('[aria-labelledby="apps-launcher-title"]')).toBeNull();
    expect(document.querySelector('[aria-labelledby="voice-command-dialog-title"]')).toBeNull();
  });
});

describe('saved unread navigation', () => {
  it('keeps replay silent and waits until the timeline is visible before marking it read', async () => {
    const speak = vi.fn();
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    vi.stubGlobal('speechSynthesis', { speak });
    vi.stubGlobal('SpeechSynthesisUtterance', class {});
    applyTtsPreferences({ enabled: true, playback: 'current', rate: 1 });
    try {
      await render();
      await vi.waitFor(() =>
        expect(network.api).toHaveBeenCalledWith(`${room}/ack`, expect.anything())
      );
      network.api.mockClear();
      invalidateContentSafety('reconnecting');
      dispatch('MESSAGE_CREATE', { ...message, id: '11', tts: true });
      await tick();
      expect(speak).not.toHaveBeenCalled();
      expect(network.api).not.toHaveBeenCalledWith(`${room}/ack`, expect.anything());
      contentSafety.resuming = false;
      contentSafety.ready = true;
      await tick();
      expect(network.api).toHaveBeenCalledWith(
        `${room}/ack`,
        expect.objectContaining({
          body: JSON.stringify({ message_id: '11@chat.example', read_version: 0 })
        })
      );
      expect(speak).not.toHaveBeenCalled();
      dispatch('MESSAGE_CREATE', { ...message, id: '12', tts: true });
      expect(speak).toHaveBeenCalledOnce();
    } finally {
      applyTtsPreferences({});
      vi.unstubAllGlobals();
    }
  });

  it.each([
    [0, false],
    [120, false],
    [120, true]
  ] as const)(
    'marks unread history read locally or on another device (%s, %s)',
    async (count, remote) => {
      let marked = false;
      let failAck = true;
      const base = network.api.getMockImplementation()!;
      const saved = {
        ...message,
        id: '9007199254741010',
        origin_domain: 'remote.example',
        content: 'Saved remote message'
      };
      const latest = {
        ...message,
        id: '9007199254741130',
        origin_domain: 'remote.example',
        content: 'Latest remote message'
      };
      network.api.mockImplementation(async (path: string) => {
        if (path === `${room}/ack`) {
          if (failAck) throw new Error('Connection lost');
          marked = true;
          return;
        }
        if (path === '/users/@me/read-states')
          return [
            {
              channel_id: '2',
              channel_domain: 'chat.example',
              guild_id: '1',
              guild_domain: 'chat.example',
              last_message_id: latest.id,
              last_message_domain: latest.origin_domain,
              read_message_id: count && !marked ? saved.id : latest.id,
              read_message_domain: 'remote.example',
              unread: count > 0 && !marked,
              unread_count: marked ? 0 : count,
              first_unread_at: '2026-09-14T15:32:00Z',
              mention_count: 0
            }
          ];
        if (path === `${room}/messages`) return [latest];
        if (path.startsWith(`${room}/messages?around=`)) return [saved];
        if (path === `${room}/messages?after=9007199254741010%40remote.example&limit=1`)
          return [latest];
        if (path.startsWith(`${room}/messages?`)) return [];
        return base(path);
      });
      await render();
      if (!count) {
        expect(document.querySelector('.read-position-banner')).toBeNull();
        return;
      }
      expect(document.querySelector('.unread-count')?.textContent).toBe('120 new messages');
      document.querySelector<HTMLButtonElement>('.new-message-pill')!.click();
      await vi.waitFor(() => expect(document.body.textContent).toContain('Latest remote message'));
      document.querySelector<HTMLButtonElement>('.unread-jump')!.click();
      await vi.waitFor(() => expect(document.body.textContent).toContain('Saved remote message'));
      expect(network.api).toHaveBeenCalledWith(
        `${room}/messages?around=9007199254741010%40remote.example`
      );
      expect(document.querySelector('.unread-since')?.textContent).toContain('since ');
      if (remote) {
        dispatch('READ_STATE_UPDATE', {
          channel_id: '2',
          channel_domain: 'chat.example',
          last_message_id: latest.id,
          last_message_domain: latest.origin_domain,
          mention_count: 0,
          read_version: 0,
          unread: false
        });
      } else {
        document.querySelector<HTMLButtonElement>('.unread-mark-read')!.click();
        await vi.waitFor(() => expect(document.body.textContent).toContain('Connection lost'));
        expect(document.querySelector('.read-position-banner')).not.toBeNull();
        failAck = false;
        document.querySelector<HTMLButtonElement>('.unread-mark-read')!.click();
        await vi.waitFor(() => expect(marked).toBe(true));
        expect(network.api).toHaveBeenCalledWith(
          `${room}/ack`,
          expect.objectContaining({
            body: JSON.stringify({ message_id: `${latest.id}@remote.example`, read_version: 0 })
          })
        );
      }
      await vi.waitFor(() => expect(document.querySelector('.read-position-banner')).toBeNull());
      // Remounting the history window must not restore a read banner.
      document.querySelector<HTMLButtonElement>('.new-message-pill')!.click();
      await vi.waitFor(() => expect(document.body.textContent).toContain('Latest remote message'));
      expect(document.querySelector('.read-position-banner')).toBeNull();
    }
  );
});

it('sends proxy text once without saving a draft or leaving a pending message', async () => {
  guild.channels![0].federation_delivery = 'proxy';
  const writes = vi.spyOn(Storage.prototype, 'setItem');
  await render();
  const field = document.querySelector('textarea')!;
  field.value = 'Ephemeral draft';
  field.dispatchEvent(new Event('input', { bubbles: true }));
  await tick();
  expect(writes.mock.calls.some(([, value]) => value.includes('Ephemeral draft'))).toBe(false);
  const form = field.closest('form')!;
  network.api.mockRejectedValueOnce(new Error('Offline'));
  form.dispatchEvent(new Event('submit', { cancelable: true }));
  form.dispatchEvent(new Event('submit', { cancelable: true }));
  await tick();
  const nonces = () =>
    network.api.mock.calls
      .filter(([path, options]) => path === room + '/messages' && options?.method === 'POST')
      .map(([, options]) => JSON.parse(options.body).client_nonce);
  expect(nonces()).toHaveLength(1);
  const [first] = nonces();
  expect(first).toBeTruthy();
  const retry = async () => {
    network.api.mockRejectedValueOnce(new Error('Response lost'));
    form.dispatchEvent(new Event('submit', { cancelable: true }));
    await tick();
  };
  await retry();
  expect(nonces()).toEqual([first, first]);
  expect(field.value).toBe('Ephemeral draft');
  expect(chatEntities.messages.values.some((m) => m.pending || m.content === field.value)).toBe(
    false
  );
  field.value = 'Edited message';
  field.dispatchEvent(new Event('input', { bubbles: true }));
  await tick();
  await retry();
  expect(nonces()).toHaveLength(3);
  expect(nonces()[2]).not.toBe(first);
});

it('loads the missing message before showing a proxy send that beat its checkpoint', async () => {
  guild.channels![0].federation_delivery = 'proxy';
  const base = network.api.getMockImplementation()!;
  const previous = {
    ...message,
    id: '20',
    author_id: '99',
    content: 'Earlier remote post',
    history_transient: true
  };
  const saved = { ...message, id: '30', content: 'My remote post', history_transient: true };
  const pages: string[] = [];
  network.api.mockImplementation(async (path: string, options?: RequestInit) => {
    if (path === room + '/messages' && options?.method === 'POST') return saved;
    if (path.startsWith(room + '/messages?after=')) {
      pages.push(path);
      if (pages.length === 1)
        throw new ApiError('FEDERATED_GUILD_HISTORY_UNAVAILABLE', 'Retry', 503, {
          retry_after_ms: 500
        });
      return path === room + '/messages?after=10%40chat.example' ? [saved, previous] : [];
    }
    return base(path, options);
  });
  await render();
  const field = document.querySelector('textarea')!;
  field.value = saved.content!;
  field.dispatchEvent(new Event('input', { bubbles: true }));
  await tick();
  field.closest('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
  await vi.waitFor(() => expect(pages).toHaveLength(1));
  expect(chatEntities.messages.values.map((m) => m.id)).toEqual(['10']);
  await vi.waitFor(
    () => expect(chatEntities.messages.values.map((m) => m.id)).toEqual(['10', '20', '30']),
    { timeout: 2000 }
  );
  expect(pages).toEqual([
    room + '/messages?after=10%40chat.example',
    room + '/messages?after=10%40chat.example'
  ]);
  for (const row of [previous, saved])
    dispatch('MESSAGE_CREATE', { ...row, content: null, history_checkpoint: true });
  await tick();
  expect(chatEntities.messages.values.map((m) => m.id)).toEqual(['10', '20', '30']);
});
