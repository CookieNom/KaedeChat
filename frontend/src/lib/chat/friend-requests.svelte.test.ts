// @vitest-environment happy-dom
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import HomeRoute from '../../routes/(app)/home/+page.svelte';
import { chatEntities } from '$lib/stores/entities.svelte';
import type { Relationship, UserSummary } from './types';

const { api, routeState } = vi.hoisted(() => ({
  api: vi.fn(),
  routeState: {
    url: new URL('https://chat.example/home/friends'),
    params: {}
  }
}));

vi.mock('$app/state', () => ({
  get page() {
    return routeState;
  }
}));

vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api
}));

const viewer: UserSummary = {
  id: '7',
  origin_domain: 'chat.example',
  username: 'viewer',
  handle: 'viewer@chat.example',
  display_name: 'Viewer',
  avatar_hash: null
};

const avatarHash = 'a'.repeat(64);
const updatedAvatarHash = 'c'.repeat(64);
const bannerHash = 'b'.repeat(64);

const incomingSender: UserSummary = {
  id: String((BigInt(Date.parse('2026-02-10T12:00:00Z')) - 1_767_225_600_000n) << 22n),
  origin_domain: 'remote.example',
  username: 'maple',
  handle: 'maple@remote.example',
  display_name: 'Maple',
  avatar_hash: avatarHash,
  banner_hash: null,
  bio: 'Initial federation bio',
  custom_status: 'Sipping tea',
  account_type: 'human'
};

const outgoingTarget: UserSummary = {
  id: '99',
  origin_domain: 'chat.example',
  username: 'cedar',
  handle: 'cedar@chat.example',
  display_name: 'Cedar',
  avatar_hash: 'd'.repeat(64),
  account_type: 'human'
};

let component: ReturnType<typeof mount> | undefined;

afterEach(async () => {
  if (component) await unmount(component);
  component = undefined;
  chatEntities.clearSession();
  document.body.replaceChildren();
  localStorage.clear();
  vi.restoreAllMocks();
  vi.resetAllMocks();
  routeState.url = new URL('https://chat.example/home/friends');
});

it('renders friend request avatars, preserves handles, and opens a live-hydrated full profile card', async () => {
  const refreshedSender: UserSummary = {
    ...incomingSender,
    avatar_hash: updatedAvatarHash,
    banner_hash: bannerHash,
    bio: 'Full updated profile bio from home server',
    profile_version: '2'
  };

  let currentRelationships: Relationship[] = [
    {
      type: 'pending_in',
      user: incomingSender,
      created_at: '2026-03-01T10:00:00Z',
      updated_at: '2026-03-01T10:00:00Z'
    },
    {
      type: 'pending_out',
      user: outgoingTarget,
      created_at: '2026-03-01T11:00:00Z',
      updated_at: '2026-03-01T11:00:00Z'
    }
  ];

  let resolveAccept!: () => void;

  api.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/guilds') return [];
    if (path === '/users/@me/channels') return [];
    if (path === '/users/@me/read-states') return [];
    if (path === '/users/@me/relationships' && (!init || !init.method || init.method === 'GET')) {
      return currentRelationships;
    }
    if (path === `/users/lookup?handle=${encodeURIComponent(incomingSender.handle)}`) {
      return refreshedSender;
    }
    if (
      path ===
        `/users/@me/relationships/${encodeURIComponent(`${incomingSender.id}@${incomingSender.origin_domain}`)}` &&
      init?.method === 'PUT'
    ) {
      await new Promise<void>((resolve) => {
        resolveAccept = resolve;
      });
      currentRelationships = [
        {
          type: 'friend',
          user: refreshedSender,
          created_at: '2026-03-01T10:00:00Z',
          updated_at: '2026-03-05T12:00:00Z'
        },
        currentRelationships[1]
      ];
      return currentRelationships[0];
    }
    return [];
  });

  component = mount(HomeRoute, { target: document.body });
  flushSync();

  await vi.waitFor(() => {
    expect(document.querySelectorAll('.incoming-request-list .relationship-row')).toHaveLength(1);
  });

  const incomingRow = document.querySelector<HTMLElement>(
    '.incoming-request-list .relationship-row'
  )!;
  const incomingAvatar = incomingRow.querySelector<HTMLImageElement>('.avatar img');
  expect(incomingAvatar).not.toBeNull();
  expect(incomingAvatar?.getAttribute('src')).toContain(
    `https://remote.example/media/assets/${avatarHash}/thumbnail_128`
  );
  // Keep actual federated handle visible even when custom_status is set, plus bio preview.
  expect(incomingRow.textContent).toContain('Maple');
  expect(incomingRow.textContent).toContain('@maple@remote.example');
  expect(incomingRow.textContent).toContain('Initial federation bio');
  // Non-friends do not render presence indicators.
  expect(incomingRow.querySelector('.presence-indicator')).toBeNull();

  // Outgoing request row also renders its avatar and View Profile button.
  const allRows = Array.from(document.querySelectorAll<HTMLElement>('.relationship-row'));
  expect(allRows).toHaveLength(2);
  expect(allRows[1].querySelector<HTMLImageElement>('.avatar img')?.getAttribute('src')).toContain(
    `/media/assets/${outgoingTarget.avatar_hash}/thumbnail_128`
  );

  // Clicking View Profile on the incoming request opens UserProfileCard and hydrates via /users/lookup.
  const viewProfileBtn = Array.from(incomingRow.querySelectorAll<HTMLButtonElement>('button')).find(
    (btn) => btn.textContent?.trim() === 'View Profile'
  );
  expect(viewProfileBtn).toBeDefined();
  viewProfileBtn!.click();
  flushSync();

  await vi.waitFor(() => {
    const dialog = document.querySelector<HTMLElement>('[aria-label="Maple\'s profile"]');
    expect(dialog).not.toBeNull();
    expect(dialog?.textContent).toContain('Full updated profile bio from home server');
    expect(
      dialog?.querySelector<HTMLImageElement>('.user-popover-banner img')?.getAttribute('src')
    ).toContain(`https://remote.example/media/assets/${bannerHash}/thumbnail_512`);
    expect(dialog?.querySelector<HTMLImageElement>('.face img')?.getAttribute('src')).toContain(
      `https://remote.example/media/assets/${updatedAvatarHash}/thumbnail_128`
    );
  });

  // The incoming friend request row updates live with the hydrated avatar and bio too.
  expect(incomingRow.querySelector<HTMLImageElement>('.avatar img')?.getAttribute('src')).toContain(
    `https://remote.example/media/assets/${updatedAvatarHash}/thumbnail_128`
  );
  expect(incomingRow.textContent).toContain('Full updated profile bio from home server');

  // Close the profile card, then click the requester's identity block (avatar/name) directly to reopen.
  document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  flushSync();
  expect(document.querySelector('[aria-label="Maple\'s profile"]')).toBeNull();

  incomingRow.querySelector<HTMLButtonElement>('.relationship-identity')!.click();
  flushSync();
  await vi.waitFor(() => {
    expect(document.querySelector('[aria-label="Maple\'s profile"]')).not.toBeNull();
  });
  document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  flushSync();

  // Accepting from the row prevents duplicate clicks while in flight and promotes to Friends.
  const acceptBtn = Array.from(incomingRow.querySelectorAll<HTMLButtonElement>('button')).find(
    (btn) => btn.textContent?.trim() === 'Accept'
  )!;
  acceptBtn.click();
  flushSync();
  expect(acceptBtn.disabled).toBe(true);
  expect(acceptBtn.textContent).toContain('Updating');
  incomingRow.querySelector<HTMLButtonElement>('.relationship-identity')!.click();
  await vi.waitFor(() => {
    expect(document.querySelector<HTMLButtonElement>('.request-accept')?.disabled).toBe(true);
    expect(document.querySelector<HTMLButtonElement>('.request-decline')?.disabled).toBe(true);
  });
  document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));

  resolveAccept();
  await vi.waitFor(() => {
    expect(document.querySelector('.incoming-request-list')).toBeNull();
    expect(document.body.textContent).toContain('Friend request accepted.');
  });
  document.querySelector<HTMLButtonElement>('.friends-tabs button')!.click();
  flushSync();
  expect(document.querySelector('.relationship-list')?.textContent).toContain('Maple');
  expect(document.querySelector('.relationship-list')?.textContent).not.toContain('Cedar');
});

it('keeps the blocked list open after unblocking the last person', async () => {
  api.mockImplementation(async (path: string) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/relationships') {
      return [
        { type: 'blocked', user: { ...outgoingTarget, avatar_hash: null } },
        { type: 'friend', user: incomingSender }
      ];
    }
    return [];
  });
  component = mount(HomeRoute, { target: document.body });
  await vi.waitFor(() => expect(document.querySelector('.relationship-row')).toBeTruthy());
  const blocked = Array.from(
    document.querySelectorAll<HTMLButtonElement>('.friends-tabs button')
  ).find((button) => button.textContent?.trim() === 'Blocked')!;
  blocked.click();
  flushSync();
  const list = document.querySelector('.relationship-list')!;
  expect(list.textContent).toContain('cedar@chat.example');
  expect(list.textContent).not.toContain('Maple');
  Array.from(list.querySelectorAll('button'))
    .find((button) => button.textContent?.trim() === 'Unblock')!
    .click();
  await vi.waitFor(() =>
    expect(document.querySelector('.empty-state')?.textContent).toContain('No blocked users')
  );
  expect(blocked.getAttribute('aria-pressed')).toBe('true');
});

it('shows current custom statuses only on individual DM rows', async () => {
  const recipient = { ...incomingSender, avatar_hash: null };
  const channel = { origin_domain: 'chat.example', type: 1, recipients: [recipient] };
  api.mockImplementation(async (path: string) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels')
      return [
        { ...channel, id: '2' },
        {
          ...channel,
          id: '3',
          recipients: [
            {
              ...outgoingTarget,
              custom_status: 'Away',
              custom_status_expires_at: '2000-01-01T00:00:00Z'
            }
          ]
        },
        { ...channel, id: '4', type: 3, conversation_type: 'group', name: 'Study Group' }
      ];
    return [];
  });
  component = mount(HomeRoute, { target: document.body });
  await vi.waitFor(() => expect(document.querySelectorAll('.dm-list-label')).toHaveLength(3));
  const statusSelector = '.dm-list-label small';
  expect(document.querySelector(statusSelector)).toBeNull();
  flushSync(() => {
    chatEntities.setPresence(recipient, 'idle');
    chatEntities.setPresence(outgoingTarget, 'online');
  });
  const statuses = document.querySelectorAll(statusSelector);
  expect(statuses).toHaveLength(1);
  expect(statuses[0].textContent).toBe('Sipping tea');
  expect(statuses[0].previousElementSibling?.textContent).toBe('Maple');
  flushSync(() => chatEntities.setPresence(recipient, 'offline'));
  expect(document.querySelector(statusSelector)).toBeNull();
});
