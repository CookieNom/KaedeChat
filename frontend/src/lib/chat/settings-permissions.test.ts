// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, unmount, flushSync, tick } from 'svelte';
import Settings from '../../routes/(app)/g/[guildId]/settings/+page.svelte';
import { Permission } from '$lib/generated/permissions';
import { chatEntities } from '$lib/stores/entities.svelte';
import type { Channel, Guild, GuildMemberSummary, Role, UserSummary } from './types';
const network = vi.hoisted(() => ({
  api: vi.fn(),
  uploadObject: vi.fn().mockResolvedValue(undefined),
  page: {
    params: { guildId: '1@chat.example', channelId: '' },
    url: new URL('https://chat.example/settings')
  }
}));
vi.mock('$app/state', () => ({ page: network.page }));
vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api: network.api
}));
vi.mock('$lib/media/uploads', async (original) => ({
  ...(await original<typeof import('$lib/media/uploads')>()),
  uploadObject: network.uploadObject
}));
vi.mock('$lib/auth/config', () => ({
  loadAuthConfiguration: vi.fn().mockResolvedValue({ e2ee_activation_enabled: false })
}));
vi.mock('$lib/e2ee/client', () => ({ initializeE2EE: vi.fn().mockResolvedValue(null) }));
const root = '/guilds/1%40chat.example';
const user = (id: string, username: string) =>
  ({
    id,
    origin_domain: 'chat.example',
    username,
    display_name: null,
    avatar_hash: null
  }) as UserSummary;
const role = (id: string, name: string, position: number) =>
  ({
    id,
    origin_domain: 'chat.example',
    guild_id: '1',
    guild_domain: 'chat.example',
    name,
    position,
    permissions: '0',
    color: 0,
    mentionable: false,
    hoist: false
  }) as Role;
const channel = (id: string, name: string, permissions: bigint, type = 0) =>
  ({
    id,
    origin_domain: 'chat.example',
    guild_id: '1',
    guild_domain: 'chat.example',
    name,
    type,
    permissions: permissions.toString(),
    position: Number(id),
    encryption_mode: 'plaintext'
  }) as Channel;
let guild: Guild;
let members: GuildMemberSummary[];
let component: ReturnType<typeof mount> | undefined;
const button = (label: string, within: ParentNode = document) =>
  Array.from(within.querySelectorAll<HTMLButtonElement>('button')).find(
    (item) => item.textContent?.trim() === label
  )!;
const select = (label: string, within: ParentNode = document) =>
  Array.from(within.querySelectorAll('label'))
    .find((item) => item.querySelector('span')?.textContent?.trim() === label)!
    .querySelector('select')!;
const values = (element: HTMLSelectElement) =>
  Array.from(element.options).map((option) => option.value);
async function render(channelId = '', panel = '') {
  network.page.params.channelId = channelId;
  network.page.url = new URL(`https://chat.example/settings?panel=${panel}`);
  component = mount(Settings, { target: document.body });
  flushSync();
  await vi.waitFor(() =>
    expect(document.querySelector('[aria-label="Loading guild settings"]')).toBeNull()
  );
  await tick();
}
beforeEach(() => {
  guild = {
    id: '1',
    origin_domain: 'chat.example',
    name: 'Private Guild',
    description: 'Private description',
    icon_hash: null,
    permission_generation: '1',
    unavailable: false,
    owner_id: '99',
    owner_domain: 'chat.example',
    actor_highest_role_id: '6',
    permissions: Permission.VIEW_CHANNEL.toString(),
    roles: [role('1', '@everyone', 0), role('5', 'Helper', 1), role('6', 'Moderator', 5)],
    channels: [channel('2', 'general', Permission.VIEW_CHANNEL)]
  } as Guild;
  members = [
    { guild_id: '1', guild_domain: 'chat.example', user: user('7', 'Actor'), role_ids: ['6'] },
    { guild_id: '1', guild_domain: 'chat.example', user: user('8', 'Target'), role_ids: ['5'] }
  ] as GuildMemberSummary[];
  network.uploadObject.mockReset().mockResolvedValue(undefined);
  network.api.mockReset().mockImplementation(async (path: string) => {
    if (path === root) return structuredClone(guild);
    if (path === '/users/@me') return user('7', 'Actor');
    if (path === `${root}/notification-settings`) return { level: 'all' };
    if (path === `${root}/privacy-settings`) return { allow_direct_messages: true };
    if (path.startsWith(`${root}/members?`)) return structuredClone(members);
    if (
      path.includes('/scheduled-events') ||
      path.endsWith('/invites') ||
      path.endsWith('/webhooks') ||
      path.endsWith('/overwrites') ||
      path.endsWith('/followers') ||
      path.endsWith('/emojis') ||
      path.endsWith('/stickers') ||
      path.endsWith('/automod/rules') ||
      path.endsWith('/soundboard-sounds')
    )
      return path.endsWith('/soundboard-sounds') ? { items: [] } : [];
    throw new Error(`Unexpected settings request: ${path}`);
  });
});
afterEach(async () => {
  if (component) await unmount(component);
  component = undefined;
  chatEntities.clearSession();
  document.body.replaceChildren();
});

describe('live settings permission surfaces', () => {
  it('saves guild edits together and retries only the change that failed', async () => {
    guild.permissions = (
      Permission.VIEW_CHANNEL |
      Permission.MANAGE_GUILD |
      Permission.MANAGE_ROLES
    ).toString();
    await render();
    expect(document.querySelector('[data-unsaved-bar]')).toBeNull();
    const name = document.querySelector<HTMLInputElement>('#overview input[maxlength="100"]')!;
    const setName = (value: string) =>
      flushSync(() => {
        name.value = value;
        name.dispatchEvent(new Event('input', { bubbles: true }));
      });
    setName('A');
    expect(button('Save changes').disabled).toBe(true);
    setName(guild.name);
    expect(document.querySelector('[data-unsaved-bar]')).toBeNull();
    setName('Maple Club');
    document
      .querySelector<HTMLInputElement>('input[name="guild-notification-level"][value="mentions"]')!
      .click();
    await tick();
    expect(document.querySelectorAll('[data-unsaved-bar]')).toHaveLength(1);

    network.api
      .mockClear()
      .mockResolvedValueOnce({ level: 'mentions' })
      .mockRejectedValueOnce(new Error('Could not update guild'))
      .mockResolvedValueOnce({ ...guild, name: 'Maple Club' });
    button('Save changes').click();
    await vi.waitFor(() => expect(document.querySelector('.unsaved-error')).not.toBeNull());
    expect(name.value).toBe('Maple Club');
    button('Save changes').click();
    await vi.waitFor(() => expect(document.querySelector('[data-unsaved-bar]')).toBeNull());
    expect(network.api.mock.calls.map(([path, init]) => [path, init.method])).toEqual([
      [`${root}/notification-settings`, 'PUT'],
      [root, 'PATCH'],
      [root, 'PATCH']
    ]);
  });

  it('clears guild settings data after a live guild projection is revoked', async () => {
    guild.permissions = (Permission.VIEW_CHANNEL | Permission.MANAGE_GUILD).toString();
    await render();
    expect(document.body.textContent).toContain('Private Guild');
    expect(
      document.querySelector<HTMLInputElement>('input[value="Private Guild"]')?.value ??
        Array.from(document.querySelectorAll('input')).find(
          (item) => item.value === 'Private Guild'
        )?.value
    ).toBe('Private Guild');
    const signal = network.api.mock.calls.find(([path]) => path === root)![1].signal;
    chatEntities.removeGuild(guild);
    await tick();
    expect(signal.aborted).toBe(true);
    expect(document.body.textContent).toContain(
      'This guild is unavailable or you no longer have access.'
    );
    expect(document.body.textContent).not.toContain('Private Guild');
    expect(Array.from(document.querySelectorAll('input')).map((item) => item.value)).not.toContain(
      'Private Guild'
    );
    expect(document.querySelector('#members')).toBeNull();
  });

  it('does not show guild-scoped channel creation for a channel-only grant', async () => {
    guild.channels![0].permissions = (
      Permission.VIEW_CHANNEL | Permission.MANAGE_CHANNELS
    ).toString();
    await render('2@chat.example');
    expect(document.querySelector('#channels')).not.toBeNull();
    expect(document.querySelector('#channels .quick-create')).toBeNull();
    chatEntities.guilds.update('1@chat.example', (current) => ({
      ...current,
      permissions: (Permission.VIEW_CHANNEL | Permission.MANAGE_CHANNELS).toString()
    }));
    await tick();
    expect(document.querySelector('#channels .quick-create')).not.toBeNull();
  });

  it('filters full-guild invite destinations by channel-effective permission', async () => {
    guild.permissions = (Permission.VIEW_CHANNEL | Permission.CREATE_INVITE).toString();
    guild.channels = [
      channel('2', 'allowed', Permission.VIEW_CHANNEL | Permission.CREATE_INVITE),
      channel('3', 'denied', Permission.VIEW_CHANNEL),
      channel('4', 'category', Permission.CREATE_INVITE, 4)
    ];
    await render();
    expect(values(select('Destination', document.querySelector('#invites')!))).toEqual([
      '',
      '2@chat.example'
    ]);
    chatEntities.guilds.update('1@chat.example', (current) => ({
      ...current,
      channels: current.channels!.map((item) => ({
        ...item,
        permissions: Permission.VIEW_CHANNEL.toString()
      }))
    }));
    await tick();
    expect(values(select('Destination', document.querySelector('#invites')!))).toEqual(['']);
  });

  it('uses channel-effective permissions for category moves without gating creation parents', async () => {
    guild.permissions = (Permission.VIEW_CHANNEL | Permission.MANAGE_CHANNELS).toString();
    const manage = Permission.VIEW_CHANNEL | Permission.MANAGE_CHANNELS | Permission.MANAGE_ROLES;
    guild.channels = [
      channel('2', 'general', manage),
      channel('3', 'allowed category', manage, 4),
      channel('4', 'denied category', Permission.VIEW_CHANNEL, 4)
    ];
    await render('2@chat.example');
    const creation = document.querySelector('#channels .quick-create')!;
    expect(values(select('Category', creation))).toEqual(['', '3@chat.example', '4@chat.example']);
    const categories = Array.from(document.querySelectorAll('label'))
      .filter((item) => item.querySelector('span')?.textContent?.trim() === 'Category')
      .map((item) => item.querySelector('select')!)
      .filter(Boolean);
    expect(categories.map(values)).toContainEqual(['', '3@chat.example']);
  });
});

describe('settings hierarchy and announcement access', () => {
  it('keeps pending permission changes when saving the channel overview', async () => {
    guild.channels![0].permissions = (
      Permission.VIEW_CHANNEL |
      Permission.MANAGE_CHANNELS |
      Permission.MANAGE_ROLES |
      Permission.SEND_MESSAGES
    ).toString();
    await render('2@chat.example');
    const name = document.querySelector<HTMLInputElement>(
      '.channel-details input[maxlength="100"]'
    )!;
    name.value = 'announcements';
    name.dispatchEvent(new Event('input', { bubbles: true }));
    button('Permissions').click();
    await tick();
    button('Helper', document.querySelector('[aria-label="Permission targets"]')!).click();
    await tick();
    document
      .querySelector<HTMLButtonElement>('[aria-label="Send messages channel override"] .deny')!
      .click();
    await tick();

    const overwrite = {
      target_type: 'role',
      target_id: '5',
      target_domain: 'chat.example',
      deny: Permission.SEND_MESSAGES.toString(),
      allow: '0'
    };
    network.api
      .mockClear()
      .mockResolvedValueOnce({ ...guild.channels![0], name: 'announcements' })
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce([overwrite]);
    button('Save changes').click();
    await vi.waitFor(() => expect(document.querySelector('[data-unsaved-bar]')).toBeNull());
    const path = `${root}/channels/2%40chat.example`;
    expect(network.api).toHaveBeenCalledWith(path, expect.objectContaining({ method: 'PATCH' }));
    expect(network.api).toHaveBeenCalledWith(
      `${path}/overwrites`,
      expect.objectContaining({
        method: 'PUT',
        body: expect.stringContaining(`"deny":"${overwrite.deny}"`)
      })
    );
  });

  it('uses selected-channel permissions for overwrite changes and target management', async () => {
    guild.permissions = (Permission.VIEW_CHANNEL | Permission.SEND_MESSAGES).toString();
    guild.channels![0].permissions = (Permission.VIEW_CHANNEL | Permission.MANAGE_ROLES).toString();
    await render('2@chat.example', 'permissions');
    const targets = document.querySelector('[aria-label="Permission targets"]')!;
    expect(button('Moderator', targets).disabled).toBe(true);
    expect(button('Helper', targets).disabled).toBe(false);
    button('Helper', targets).click();
    await tick();
    const row = Array.from(document.querySelectorAll('.overwrite-permission-row')).find(
      (item) => item.querySelector('strong')?.textContent === 'Send messages'
    )!;
    expect(row).toBeDefined();
    expect(Array.from(row.querySelectorAll('button')).map((item) => item.disabled)).toEqual([
      true,
      true,
      true
    ]);
    chatEntities.guilds.update('1@chat.example', (current) => ({
      ...current,
      channels: current.channels!.map((item) => ({
        ...item,
        permissions: (
          Permission.VIEW_CHANNEL |
          Permission.MANAGE_ROLES |
          Permission.SEND_MESSAGES
        ).toString()
      }))
    }));
    await tick();
    expect(Array.from(row.querySelectorAll('button')).map((item) => item.disabled)).toEqual([
      false,
      false,
      false
    ]);
    chatEntities.guilds.update('1@chat.example', (current) => ({
      ...current,
      channels: current.channels!.map((item) => ({
        ...item,
        permissions: Permission.VIEW_CHANNEL.toString()
      }))
    }));
    await tick();
    expect(document.querySelector('[aria-label="Permission targets"]')).toBeNull();
    expect(
      network.api.mock.calls.every(([, options]) => !options?.method || options.method === 'GET')
    ).toBe(true);
  });

  it('fails role assignment controls closed on incomplete target hierarchy', async () => {
    guild.permissions = (Permission.VIEW_CHANNEL | Permission.MANAGE_ROLES).toString();
    members[1].role_ids = ['missing'];
    await render();
    button('Manage members', document.querySelector('#roles')!).click();
    await tick();
    const target = () =>
      Array.from(document.querySelectorAll('.role-member-row'))
        .find((item) => item.querySelector('strong')?.textContent === 'Target')!
        .querySelector('input')!;
    expect(target().disabled).toBe(true);
    chatEntities.members.upsertMany([{ ...members[1], role_ids: ['5'] }]);
    await tick();
    expect(target().disabled).toBe(false);
    chatEntities.members.remove('1@chat.example:8@chat.example');
    await tick();
    expect(
      Array.from(document.querySelectorAll('.role-member-row')).some((item) =>
        item.textContent?.includes('Target')
      )
    ).toBe(false);
  });

  it('keeps settings hierarchy controls on live role and member projections', async () => {
    guild.permissions = (Permission.VIEW_CHANNEL | Permission.MANAGE_ROLES).toString();
    await render();
    button('Manage members', document.querySelector('#roles')!).click();
    await tick();
    const target = () =>
      Array.from(document.querySelectorAll('.role-member-row'))
        .find((item) => item.querySelector('strong')?.textContent === 'Target')!
        .querySelector('input')!;
    expect(target().disabled).toBe(false);
    chatEntities.guilds.update('1@chat.example', (current) => ({
      ...current,
      roles: current.roles!.map((item) => (item.id === '6' ? { ...item, position: 0 } : item))
    }));
    await tick();
    expect(target().disabled).toBe(true);
    chatEntities.guilds.update('1@chat.example', (current) => ({ ...current, roles: guild.roles }));
    await tick();
    expect(target().disabled).toBe(false);
    chatEntities.members.upsertMany([{ ...members[1], role_ids: ['6'] }]);
    await tick();
    expect(target().disabled).toBe(true);
  });

  it('does not over-gate announcement follows on retained message history', async () => {
    guild.channels = [channel('2', 'announcements', Permission.VIEW_CHANNEL, 5)];
    await render('2@chat.example', 'integrations');
    expect(button('Integrations')).toBeDefined();
    expect(document.body.textContent).toContain('Follow');
    expect(network.api.mock.calls.some(([path]) => path.includes('/followers'))).toBe(true);
    chatEntities.guilds.update('1@chat.example', (current) => ({
      ...current,
      channels: current.channels!.map((item) => ({ ...item, permissions: '0' }))
    }));
    await tick();
    expect(button('Integrations')).toBeUndefined();
    expect(document.querySelector('#channels')).toBeNull();
  });
});

describe('guild emoji and sticker creation', () => {
  const pngHeader = new Uint8Array([
    0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00, 0x00, 0x0d, 0x49, 0x48, 0x44, 0x52
  ]);

  function selectFile(input: HTMLInputElement, file: File) {
    Object.defineProperty(input, 'files', { value: [file], configurable: true });
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function setInputValue(input: HTMLInputElement, value: string) {
    input.value = value;
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }

  it('loads expressions with CREATE_GUILD_EXPRESSIONS and creates emoji and stickers with empty MIME type', async () => {
    guild.permissions = (Permission.VIEW_CHANNEL | Permission.CREATE_GUILD_EXPRESSIONS).toString();
    guild.emoji_max_bytes = 262144;
    guild.sticker_max_bytes = 524288;
    const baseApi = network.api.getMockImplementation()!;
    network.api.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === `${root}/emojis/tickets` && options?.method === 'POST') {
        return {
          id: '101',
          origin_domain: 'chat.example',
          filename: 'party.png',
          content_type: 'image/png',
          size: pngHeader.length,
          upload_url: 'https://media.example/upload/emoji',
          upload_method: 'PUT',
          expires_at: '2030-01-01T00:00:00Z'
        };
      }
      if (path === `${root}/emojis` && options?.method === 'POST') {
        return {
          id: '201',
          origin_domain: 'chat.example',
          guild_id: '1',
          guild_domain: 'chat.example',
          name: 'party_blob',
          animated: false,
          available: true,
          media_hash: 'a'.repeat(64),
          roles: []
        };
      }
      if (path === `${root}/stickers/tickets` && options?.method === 'POST') {
        return {
          id: '102',
          origin_domain: 'chat.example',
          filename: 'wave.png',
          content_type: 'image/png',
          size: pngHeader.length,
          upload_url: 'https://media.example/upload/sticker',
          upload_method: 'PUT',
          expires_at: '2030-01-01T00:00:00Z'
        };
      }
      if (path === `${root}/stickers` && options?.method === 'POST') {
        return {
          id: '301',
          origin_domain: 'chat.example',
          guild_id: '1',
          guild_domain: 'chat.example',
          name: 'Friendly wave',
          description: null,
          animated: false,
          available: true,
          media_hash: 'b'.repeat(64),
          tags: ['friendly wave']
        };
      }
      return baseApi(path, options);
    });

    await render();
    expect(network.api.mock.calls.some(([path]) => path === `${root}/emojis`)).toBe(true);
    expect(network.api.mock.calls.some(([path]) => path === `${root}/stickers`)).toBe(true);

    const emojiSection = document.querySelector('#emoji')!;
    const stickerSection = document.querySelector('#stickers')!;
    const emojiInput = emojiSection.querySelector<HTMLInputElement>('#emoji-image')!;
    const stickerInput = stickerSection.querySelector<HTMLInputElement>('#sticker-image')!;
    expect(emojiInput.closest('label')).toBeNull();
    expect(stickerInput.closest('label')).toBeNull();
    expect(emojiInput.required).toBe(false);
    expect(stickerInput.required).toBe(false);

    const uploadEmojiButton = button('Upload emoji', emojiSection);
    const createStickerButton = button('Create sticker', stickerSection);
    expect(uploadEmojiButton.disabled).toBe(true);
    expect(createStickerButton.disabled).toBe(true);

    setInputValue(
      emojiSection.querySelector<HTMLInputElement>('input[placeholder="party_blob"]')!,
      'party blob'
    );
    await tick();
    expect(
      emojiSection.querySelector<HTMLInputElement>('input[placeholder="party_blob"]')!.value
    ).toBe('party_blob');
    selectFile(emojiInput, new File([pngHeader], 'party.png', { type: '' }));
    await vi.waitFor(() => expect(uploadEmojiButton.disabled).toBe(false));
    expect(button('Crop image', emojiSection).disabled).toBe(false);
    uploadEmojiButton.click();
    await vi.waitFor(() =>
      expect(emojiSection.querySelector('.emoji-management-item')?.textContent).toContain(
        ':party_blob:'
      )
    );
    expect(chatEntities.guilds.get('1@chat.example')?.emojis?.[0].name).toBe('party_blob');
    await vi.waitFor(() =>
      expect(
        network.api.mock.calls.some(
          ([path, options]) => path === `${root}/emojis` && options?.method === 'POST'
        )
      ).toBe(true)
    );
    expect(network.uploadObject).toHaveBeenCalledTimes(1);

    setInputValue(
      stickerSection.querySelector<HTMLInputElement>('input[placeholder="Friendly wave"]')!,
      'Friendly wave'
    );
    selectFile(stickerInput, new File([pngHeader], 'wave.png', { type: '' }));
    await vi.waitFor(() => expect(createStickerButton.disabled).toBe(false));
    expect(button('Square crop', stickerSection).disabled).toBe(false);
    createStickerButton.click();
    await vi.waitFor(() =>
      expect(
        stickerSection.querySelector<HTMLImageElement>('.sticker-management-item img')?.alt
      ).toBe('Friendly wave')
    );
    expect(chatEntities.guilds.get('1@chat.example')?.stickers?.[0].name).toBe('Friendly wave');
    await vi.waitFor(() =>
      expect(
        network.api.mock.calls.some(
          ([path, options]) => path === `${root}/stickers` && options?.method === 'POST'
        )
      ).toBe(true)
    );
    const stickerTicketCall = network.api.mock.calls.find(
      ([path, options]) => path === `${root}/stickers/tickets` && options?.method === 'POST'
    )!;
    expect(JSON.parse(stickerTicketCall[1].body as string).content_type).toBe('image/png');
  });

  it('shows inline errors inside emoji and sticker sections for oversized files, >30s GIFs, and API failures', async () => {
    guild.permissions = (Permission.VIEW_CHANNEL | Permission.CREATE_GUILD_EXPRESSIONS).toString();
    guild.emoji_max_bytes = 5 * 1024 * 1024;
    guild.sticker_max_bytes = 5 * 1024 * 1024;
    const baseApi = network.api.getMockImplementation()!;
    network.api.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === `${root}/emojis/tickets` && options?.method === 'POST') {
        throw new Error('Emoji upload rejected');
      }
      return baseApi(path, options);
    });

    await render();
    const emojiSection = document.querySelector('#emoji')!;
    const stickerSection = document.querySelector('#stickers')!;

    const oversized = new Uint8Array(6 * 1024 * 1024);
    oversized.set(pngHeader);
    selectFile(
      stickerSection.querySelector<HTMLInputElement>('#sticker-image')!,
      new File([oversized], 'huge.png', { type: 'image/png' })
    );
    await vi.waitFor(() =>
      expect(stickerSection.querySelector('[role="alert"]')?.textContent).toContain('5 MiB')
    );
    expect(button('Create sticker', stickerSection).disabled).toBe(true);

    const longGif = new Uint8Array([
      0x47, 0x49, 0x46, 0x38, 0x39, 0x61, 0x01, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x21, 0xf9,
      0x04, 0x00, 0x40, 0x06, 0x00, 0x00, 0x2c, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x01, 0x00,
      0x00, 0x02, 0x01, 0x00, 0x00, 0x21, 0xf9, 0x04, 0x00, 0x40, 0x06, 0x00, 0x00, 0x2c, 0x00,
      0x00, 0x00, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0x02, 0x01, 0x00, 0x00, 0x3b
    ]);
    selectFile(
      emojiSection.querySelector<HTMLInputElement>('#emoji-image')!,
      new File([longGif], 'too-long.gif', { type: 'image/gif' })
    );
    await vi.waitFor(() =>
      expect(emojiSection.querySelector('[role="alert"]')?.textContent).toContain('30 seconds')
    );
    expect(button('Upload emoji', emojiSection).disabled).toBe(true);

    setInputValue(
      emojiSection.querySelector<HTMLInputElement>('input[placeholder="party_blob"]')!,
      'party_blob'
    );
    selectFile(
      emojiSection.querySelector<HTMLInputElement>('#emoji-image')!,
      new File([pngHeader], 'party.png', { type: 'image/png' })
    );
    const uploadEmojiButton = button('Upload emoji', emojiSection);
    await vi.waitFor(() => expect(uploadEmojiButton.disabled).toBe(false));
    uploadEmojiButton.click();
    await vi.waitFor(() =>
      expect(emojiSection.querySelector('[role="alert"]')?.textContent).toContain(
        'Emoji upload rejected'
      )
    );
  });
});
