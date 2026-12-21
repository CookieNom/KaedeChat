// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import UserProfileCard from './UserProfileCard.svelte';
import PinnedMessagesPanel from './PinnedMessagesPanel.svelte';
import type { Role, UserSummary } from '$lib/chat/types';

const mocks = vi.hoisted(() => ({ api: vi.fn() }));
vi.mock('$lib/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/api/client')>()),
  api: mocks.api
}));
const bot: UserSummary = {
  id: '7',
  origin_domain: 'apps.remote',
  username: 'weather',
  handle: 'weather@apps.remote',
  display_name: 'Weather',
  avatar_hash: null,
  account_type: 'bot',
  bio: 'Forecasts for your guild'
};
const role: Role = {
  id: '9',
  origin_domain: 'guild.remote',
  guild_id: '1',
  guild_domain: 'guild.remote',
  name: 'Weather reports',
  color: 0,
  permissions: '0',
  position: 1,
  hoist: false,
  mentionable: false
};
let component: ReturnType<typeof mount>;
let preview: ReturnType<typeof mount> | undefined;
afterEach(async () => {
  if (component) await unmount(component);
  if (preview) {
    await unmount(preview);
    preview = undefined;
  }
  document.body.innerHTML = '';
  vi.restoreAllMocks();
  vi.resetAllMocks();
});
function findButton(label: string): HTMLButtonElement | undefined {
  return [...document.querySelectorAll('button')].find(
    (item) =>
      item.textContent?.trim() === label ||
      item.getAttribute('aria-label') === label ||
      item.querySelector('.dropdown-item-copy > span')?.textContent?.trim() === label
  );
}
function button(label: string): HTMLButtonElement {
  const found = findButton(label);
  expect(found, label).toBeTruthy();
  return found!;
}

it('completes a custom emoji in the middle of a bio and renders the saved profile as plain text with emoji', async () => {
  const user = { ...bot, account_type: 'human' as const, bio: 'Hi <b>there</b>' };
  const bio = 'Hi <a:wave:123@chat.example> <b>there</b>';
  mocks.api.mockImplementation(async (path) =>
    path === '/users/@me/emojis'
      ? [
          {
            id: '123',
            origin_domain: 'chat.example',
            name: 'wave',
            animated: true,
            media_hash: 'a'.repeat(64),
            guild_id: '1',
            guild_domain: 'chat.example'
          }
        ]
      : { ...user, bio }
  );
  component = mount(UserProfileCard, {
    target: document.body,
    props: { user, isSelf: true, x: 0, y: 0, onClose: vi.fn() }
  });
  flushSync(() => button('Edit Bio').click());
  const input = document.querySelector('textarea')!;
  flushSync(() => {
    input.value = 'Hi :wav <b>there</b>';
    input.setSelectionRange(7, 7);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await vi.waitFor(() =>
    expect(document.querySelector('[role=option]')?.textContent).toContain(':wave:')
  );
  flushSync(() =>
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
  );
  expect(input.value).toBe(bio);
  button('Save').click();
  await vi.waitFor(() =>
    expect(document.querySelector('.bio img')?.getAttribute('src')).toBe(
      '/media/profile-emojis/123@chat.example'
    )
  );
  flushSync(() => document.querySelector('.bio img')!.dispatchEvent(new Event('error')));
  expect(document.querySelector('.bio img')).toBeNull();
  expect(document.querySelector('.bio')?.textContent).toContain(':wave:');
  expect(document.querySelector('.bio')?.textContent).toContain('<b>there</b>');
  expect(mocks.api).toHaveBeenCalledWith('/users/@me', {
    method: 'PATCH',
    body: JSON.stringify({ bio })
  });
});

it('shares bot profile controls, 3-dots menu actions, and links to local federated authorization', async () => {
  mocks.api.mockResolvedValue({
    bot_ref: '7@apps.remote',
    application_ref: '8@apps.remote',
    origin_domain: 'apps.remote',
    name: 'Weather',
    directory_listed: false,
    install_template: {
      slug: 'community',
      name: 'Community',
      description: null,
      install_types: ['guild_install'],
      default_install_type: 'guild_install'
    }
  });
  const writeText = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue();
  const onRoleChange = vi.fn().mockResolvedValue(undefined);
  const onMessage = vi.fn();
  const onModerate = vi.fn();
  component = mount(UserProfileCard, {
    target: document.body,
    props: {
      user: bot,
      x: 0,
      y: 0,
      onClose: vi.fn(),
      onMessage,
      roles: [role],
      roleIds: [],
      manageableRoles: [role],
      onRoleChange,
      moderationActions: [{ id: 'kick', label: 'Kick member' }],
      onModerate
    }
  });
  await vi.waitFor(() => expect(document.body.textContent).toContain('Add bot to a guild'));
  expect(document.querySelector('.app-badge')?.textContent).toBe('BOT');
  expect(document.body.textContent).toContain(bot.bio);
  expect(mocks.api).toHaveBeenCalledExactlyOnceWith(
    '/application-directory/bot-profiles/7%40apps.remote',
    { signal: expect.any(AbortSignal) }
  );
  button('Copy Username').click();
  await vi.waitFor(() => expect(writeText).toHaveBeenCalledExactlyOnceWith('@weather@apps.remote'));
  writeText.mockClear();

  const invite = [...document.querySelectorAll('a')].find((a) =>
    a.textContent?.includes('Add bot')
  )!;
  expect(decodeURIComponent(invite.getAttribute('href')!)).toBe(
    '/applications/8@apps.remote/install/community'
  );

  button('More options').click();
  await vi.waitFor(() => expect(button('Copy User ID')).toBeTruthy());
  expect(button('Block User').disabled).toBe(false);
  expect(findButton('Add Friend')).toBeUndefined();
  const menuCopy = [...document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')].find(
    (item) => item.textContent?.trim() === 'Copy Username'
  );
  menuCopy!.click();
  await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith('@weather@apps.remote'));

  button('More options').click();
  await vi.waitFor(() => expect(button('Copy User ID')).toBeTruthy());
  button('Copy User ID').click();
  await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith('7@apps.remote'));

  button('Add role').click();
  await vi.waitFor(() => expect(document.querySelector('.user-role-picker')).not.toBeNull());
  button(role.name).click();
  await vi.waitFor(() => expect(onRoleChange).toHaveBeenCalledWith(bot, role, true));

  button('Message').click();
  expect(onMessage).toHaveBeenCalledWith(bot);

  button('More options').click();
  await vi.waitFor(() => expect(button('Kick member')).toBeTruthy());
  button('Kick member').click();
  expect(onModerate).toHaveBeenCalledWith(bot, 'kick');
});

it('keeps profiles and role removal usable when installation is unavailable', async () => {
  mocks.api.mockRejectedValue(new Error('Unavailable'));
  const onRoleChange = vi.fn().mockResolvedValue(undefined);
  component = mount(UserProfileCard, {
    target: document.body,
    props: {
      user: bot,
      x: 0,
      y: 0,
      onClose: vi.fn(),
      roles: [role],
      roleIds: [role.id],
      manageableRoles: [role],
      onRoleChange
    }
  });
  await vi.waitFor(() =>
    expect(document.querySelector('[role="alert"]')?.textContent).toContain('Unavailable')
  );
  expect(document.body.textContent).not.toContain('Add bot to a guild');
  button('Remove Weather reports').click();
  await vi.waitFor(() => expect(onRoleChange).toHaveBeenCalledWith(bot, role, false));
  button('More options').click();
  await vi.waitFor(() => expect(button('Copy User ID')).toBeTruthy());
  expect(document.querySelector('[role="menu"]')?.textContent).toContain('Copy Username');
});

it('shows the system badge without friendship, app installation, or message actions', async () => {
  mocks.api.mockResolvedValue([]);
  const onMessage = vi.fn();
  component = mount(UserProfileCard, {
    target: document.body,
    props: {
      user: { ...bot, account_type: 'system', display_name: 'Kaede System' },
      x: 0,
      y: 0,
      onClose: vi.fn(),
      onMessage
    }
  });
  await vi.waitFor(() => expect(document.querySelector('.app-badge')?.textContent).toBe('SYSTEM'));
  expect(document.querySelector('.face img')?.getAttribute('src')).toBe('/favicon.ico');
  expect(findButton('Message')).toBeUndefined();
  expect(findButton('Add Friend')).toBeUndefined();
  expect(findButton('Friends')).toBeUndefined();
  expect(mocks.api.mock.calls.some(([path]) => String(path).includes('/bot-profiles/'))).toBe(
    false
  );
});

const member: UserSummary = {
  ...bot,
  id: String((BigInt(Date.parse('2026-01-14T12:00:00Z')) - 1_767_225_600_000n) << 22n),
  account_type: 'human'
};

it('shows creation and guild join dates without friendship history in guilds', async () => {
  mocks.api.mockResolvedValue([
    { type: 'friend', user: member, updated_at: '2026-03-01T12:00:00Z' }
  ]);
  component = mount(UserProfileCard, {
    target: document.body,
    props: {
      user: member,
      profileContext: 'guild',
      joinedAt: '2026-02-02T12:00:00Z',
      x: 0,
      y: 0,
      onClose: vi.fn()
    }
  });
  await vi.waitFor(() => expect(button('Friends').classList.contains('is-friend')).toBe(true));
  expect([...document.querySelectorAll('time')].map((time) => time.dateTime)).toEqual([
    '2026-01-14T12:00:00.000Z',
    '2026-02-02T12:00:00.000Z'
  ]);
  expect(document.body.textContent).toContain('Account created');
  expect(document.body.textContent).toContain('Joined guild');
  expect(document.body.textContent).not.toContain('Friends since');
});

it('uses acceptance time and matches the full user identity in DMs', async () => {
  vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-03-11T12:00:00Z'));
  mocks.api.mockResolvedValue([
    {
      type: 'friend',
      user: { ...member, origin_domain: 'other.remote' },
      updated_at: '2026-01-01T12:00:00Z'
    },
    {
      type: 'friend',
      user: member,
      created_at: '2026-02-02T12:00:00Z',
      updated_at: '2026-03-01T12:00:00Z'
    }
  ]);
  component = mount(UserProfileCard, {
    target: document.body,
    props: { user: member, x: 0, y: 0, onClose: vi.fn() }
  });
  await vi.waitFor(() => expect(document.body.textContent).toContain('Friends for 10 days'));
  expect([...document.querySelectorAll('time')].map((time) => time.dateTime)).toEqual([
    '2026-01-14T12:00:00.000Z',
    '2026-03-01T12:00:00.000Z'
  ]);
  expect(document.body.textContent).not.toContain('Joined guild');
});

it.each(['pending_in', 'pending_out', 'blocked'])(
  'hides friendship duration for %s',
  async (type) => {
    mocks.api.mockResolvedValue([{ type, user: member, updated_at: '2026-03-01T12:00:00Z' }]);
    component = mount(UserProfileCard, {
      target: document.body,
      props: { user: member, x: 0, y: 0, onClose: vi.fn() }
    });
    await vi.waitFor(() =>
      expect(
        button(
          type === 'pending_in'
            ? 'Respond to Friend Request'
            : type === 'pending_out'
              ? 'Friend Request Sent'
              : 'Unblock this user to add them as a friend'
        )
      ).toBeTruthy()
    );
    expect(document.body.textContent).not.toContain('Friends since');
    expect(document.querySelectorAll('time')).toHaveLength(1);
  }
);

it('hides unavailable dates instead of inventing membership history', async () => {
  component = mount(UserProfileCard, {
    target: document.body,
    props: {
      user: { ...member, profile_resolved: false },
      profileContext: 'guild',
      joinedAt: 'invalid',
      x: 0,
      y: 0,
      onClose: vi.fn()
    }
  });
  await vi.waitFor(() => expect(document.body.textContent).toContain('Profile unavailable'));
  expect(document.querySelector('.user-popover-membership')).toBeNull();
});

it('supports accepting, removing, adding, and canceling friendship from the banner friend icon', async () => {
  const { chatEntities } = await import('$lib/stores/entities.svelte');
  chatEntities.relationships.replace([]);
  const acceptedAt = new Date().toISOString();
  mocks.api
    .mockResolvedValueOnce([{ type: 'pending_in', user: member }])
    .mockResolvedValueOnce({ type: 'friend', user: member, updated_at: acceptedAt })
    .mockResolvedValueOnce(undefined)
    .mockResolvedValueOnce({ type: 'pending_out', user: member })
    .mockResolvedValueOnce(undefined);

  component = mount(UserProfileCard, {
    target: document.body,
    props: { user: member, x: 0, y: 0, onClose: vi.fn() }
  });
  await vi.waitFor(() => expect(button('Respond to Friend Request')).toBeTruthy());
  button('Respond to Friend Request').click();
  await vi.waitFor(() => expect(button('Accept Friend Request')).toBeTruthy());
  button('Accept Friend Request').click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('Friends for less than a day')
  );
  expect([...document.querySelectorAll('time')].at(-1)?.dateTime).toBe(acceptedAt);
  expect(mocks.api).toHaveBeenLastCalledWith(
    `/users/@me/relationships/${encodeURIComponent(`${member.id}@${member.origin_domain}`)}`,
    { method: 'PUT' }
  );
  expect(button('Friends').classList.contains('is-friend')).toBe(true);

  // Clicking the friend icon when friends opens the Remove Friend menu action.
  button('Friends').click();
  await vi.waitFor(() => expect(button('Remove Friend')).toBeTruthy());
  button('Remove Friend').click();
  flushSync();
  const confirmation = document.querySelector<HTMLDialogElement>('dialog[open]')!;
  expect(confirmation.textContent).toContain('remove Weather from your friends?');
  expect(mocks.api).toHaveBeenCalledTimes(2);
  confirmation.querySelector<HTMLButtonElement>('button[value="confirm"]')!.click();
  await vi.waitFor(() => expect(button('Add Friend').disabled).toBe(false));
  expect(mocks.api).toHaveBeenLastCalledWith(
    `/users/@me/relationships/${encodeURIComponent(`${member.id}@${member.origin_domain}`)}`,
    { method: 'DELETE' }
  );

  // Clicking the friend icon when not friends sends a friend request, and can be canceled there.
  button('Add Friend').click();
  await vi.waitFor(() => expect(button('Friend Request Sent')).toBeTruthy());
  expect(mocks.api).toHaveBeenLastCalledWith('/users/@me/relationships', {
    method: 'POST',
    body: JSON.stringify({ handle: `@${member.handle}` })
  });
  button('Friend Request Sent').click();
  await vi.waitFor(() => expect(button('Cancel Friend Request')).toBeTruthy());
  button('Cancel Friend Request').click();
  await vi.waitFor(() => expect(button('Add Friend').disabled).toBe(false));
});

it('blocks a friend from the 3-dots menu, prevents duplicate requests, and unblocks without restoring friendship', async () => {
  const { chatEntities } = await import('$lib/stores/entities.svelte');
  const user = { ...bot, account_type: 'human' as const };
  const relationship = {
    type: 'friend' as const,
    user,
    created_at: '2026-01-01',
    updated_at: '2026-01-01'
  };
  chatEntities.relationships.replace([relationship]);
  preview = mount(PinnedMessagesPanel, {
    target: document.body,
    props: {
      messages: [
        {
          id: '9',
          origin_domain: user.origin_domain,
          channel_id: '3',
          channel_domain: 'home.example',
          author_id: user.id,
          author_domain: user.origin_domain,
          author: user,
          content: 'Message from blocked friend',
          message_type: 0,
          flags: 0,
          client_nonce: null,
          referenced_message_id: null,
          referenced_message_domain: null,
          mention_user_refs: [],
          edited_at: null,
          deleted_at: null,
          created_at: '2026-09-28T00:00:00Z'
        }
      ],
      onClose: vi.fn(),
      onJump: vi.fn()
    }
  });
  mocks.api.mockResolvedValueOnce([relationship]);
  component = mount(UserProfileCard, {
    target: document.body,
    props: { user, x: 0, y: 0, onClose: vi.fn() }
  });
  await vi.waitFor(() => expect(button('Friends')).toBeTruthy());
  button('More options').click();
  await vi.waitFor(() => expect(button('Block User').disabled).toBe(false));
  let finish!: () => void;
  mocks.api.mockImplementationOnce(
    () =>
      new Promise<void>((resolve) => {
        finish = resolve;
      })
  );
  button('Block User').click();
  flushSync();
  const confirmation = document.querySelector<HTMLDialogElement>('dialog[open]')!;
  expect(confirmation.textContent).toContain('block Weather?');
  confirmation.querySelector<HTMLButtonElement>('button[value="cancel"]')!.click();
  await vi.waitFor(() => expect(document.activeElement).toBe(button('More options')));
  expect(chatEntities.isBlocked(user)).toBe(false);
  expect(mocks.api).toHaveBeenCalledTimes(1);

  button('More options').click();
  flushSync();
  button('Block User').click();
  flushSync();
  document.querySelector<HTMLButtonElement>('dialog[open] button[value="confirm"]')!.click();
  await vi.waitFor(() => expect(mocks.api).toHaveBeenCalledTimes(2));
  button('More options').click();
  await vi.waitFor(() => expect(button('Block User').disabled).toBe(true));
  button('Block User').click();
  expect(mocks.api).toHaveBeenCalledTimes(2);
  finish();
  await vi.waitFor(() => expect(document.querySelector('.user-popover-dropdown')).toBeNull());
  expect(button('Unblock this user to add them as a friend').disabled).toBe(true);
  expect(document.body.textContent).not.toContain('Message from blocked friend');
  expect(chatEntities.isBlocked(user)).toBe(true);
  expect(
    chatEntities.isMessageBlocked({
      author_id: user.id,
      author_domain: user.origin_domain
    } as import('$lib/chat/types').Message)
  ).toBe(true);
  expect(chatEntities.relationships.values.some((item) => item.type === 'friend')).toBe(false);
  expect(chatEntities.isBlocked({ ...user, origin_domain: 'other.example' })).toBe(false);
  expect(mocks.api).toHaveBeenLastCalledWith('/users/@me/relationships/7%40apps.remote/block', {
    method: 'PUT'
  });

  button('More options').click();
  await vi.waitFor(() => expect(button('Unblock').disabled).toBe(false));
  mocks.api.mockRejectedValueOnce(new Error('offline'));
  button('Unblock').click();
  await vi.waitFor(() => expect(document.querySelector('[role="alert"]')).toBeTruthy());
  expect(chatEntities.isBlocked(user)).toBe(true);
  mocks.api.mockResolvedValueOnce(undefined);
  button('Unblock').click();
  await vi.waitFor(() => expect(button('Add Friend').disabled).toBe(false));
  expect(document.body.textContent).toContain('Message from blocked friend');
  expect(chatEntities.isBlocked(user)).toBe(false);
  expect(chatEntities.relationships.values).toEqual([]);
  expect(mocks.api).toHaveBeenLastCalledWith('/users/@me/relationships/7%40apps.remote/block', {
    method: 'DELETE'
  });
});

it.each([
  { width: 360, height: 640 },
  { width: 1280, height: 800 }
])(
  'keeps banner friend and 3-dots menus within viewport bounds at $width x $height',
  async ({ width, height }) => {
    vi.spyOn(window, 'innerWidth', 'get').mockReturnValue(width);
    vi.spyOn(window, 'innerHeight', 'get').mockReturnValue(height);
    mocks.api.mockResolvedValue([
      { type: 'friend', user: member, updated_at: '2026-03-01T12:00:00Z' }
    ]);
    component = mount(UserProfileCard, {
      target: document.body,
      props: { user: member, x: width - 12, y: 24, onClose: vi.fn(), onMessage: vi.fn() }
    });
    await vi.waitFor(() => expect(button('Friends')).toBeTruthy());

    button('Friends').click();
    await vi.waitFor(() => expect(document.querySelector('.user-popover-dropdown')).not.toBeNull());
    const friendDropdown = document.querySelector<HTMLElement>('.user-popover-dropdown')!;
    expect(Number.parseInt(friendDropdown.style.left, 10)).toBeGreaterThanOrEqual(8);
    expect(Number.parseInt(friendDropdown.style.top, 10)).toBeGreaterThanOrEqual(8);

    // Pressing Escape dismisses the open dropdown without closing the profile card itself.
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await vi.waitFor(() => expect(document.querySelector('.user-popover-dropdown')).toBeNull());
    expect(document.querySelector('.user-popover')).not.toBeNull();

    button('More options').click();
    await vi.waitFor(() => expect(document.querySelector('.user-popover-dropdown')).not.toBeNull());
    const moreDropdown = document.querySelector<HTMLElement>('.user-popover-dropdown')!;
    expect(Number.parseInt(moreDropdown.style.left, 10)).toBeGreaterThanOrEqual(8);
    expect(moreDropdown.textContent).toContain('Block User');
    expect(moreDropdown.textContent).toContain('Copy Username');
    expect(moreDropdown.textContent).toContain('Copy User ID');
  }
);
