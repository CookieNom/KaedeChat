import { describe, expect, it } from 'vitest';
import {
  canonicalizeEmojiRoleRules,
  customEmojiToken,
  customEmojiUrl,
  emojiCategories,
  emojiRoleRulesEqual,
  groupCustomEmojis,
  isEmojiEveryoneAllowed,
  isEmojiRoleAllowed,
  loadUnicodeEmojis,
  setEmojiRoleAllowed,
  sortEmojiPermissionRoles,
  summarizeEmojiRoleAccess,
  type CustomEmojiOption
} from './emojis';
import type { Role } from './types';

describe('emoji catalog', () => {
  it('loads the complete catalog with variants and flags', async () => {
    const emojis = await loadUnicodeEmojis();
    const values = new Set(emojis.map((emoji) => emoji.value));

    expect(values.size).toBe(emojis.length);
    expect(values.has('😀')).toBe(true);
    expect(values.has('👍🏿')).toBe(true);
    expect(values.has('👩‍💻')).toBe(true);
    expect(values.has('🏳️‍⚧️')).toBe(true);
    expect(values.has('🇺🇸')).toBe(true);
  });

  it('category coverage and representative searchable annotation', async () => {
    const emojis = await loadUnicodeEmojis();
    const categories = new Set(emojis.map((emoji) => emoji.category));

    expect(categories).toEqual(new Set(emojiCategories.map((category) => category.id)));
    expect(
      emojis.some(
        (emoji) => emoji.value === '😀' && emoji.keywords.includes('happy') && emoji.name.length > 0
      )
    ).toBe(true);
  });
});

describe('custom emoji identity', () => {
  it('groups custom emoji by guild while preserving their display order', () => {
    const emoji = (
      id: string,
      guildId: string,
      guildName: string,
      name: string
    ): CustomEmojiOption => ({
      id,
      origin_domain: 'emoji.example',
      name,
      url: `/emoji/${id}`,
      value: `<:${name}:${id}@emoji.example>`,
      guild_id: guildId,
      guild_domain: 'chat.example',
      guild_name: guildName
    });
    const groups = groupCustomEmojis([
      emoji('1', '10', 'Kaede', 'wave'),
      { ...emoji('2', '10', 'Friends', 'party'), guild_domain: 'other.example' },
      emoji('3', '10', 'Kaede', 'cat')
    ]);

    expect(
      groups.map((group) => ({ name: group.name, emojis: group.emojis.map((item) => item.name) }))
    ).toEqual([
      { name: 'Kaede', emojis: ['wave', 'cat'] },
      { name: 'Friends', emojis: ['party'] }
    ]);
  });

  it('creates deterministic static and animated federation tokens', () => {
    expect(
      customEmojiToken({
        id: '75512661369970688',
        origin_domain: 'CHAT.Example.',
        name: 'party_blob'
      })
    ).toBe('<:party_blob:75512661369970688@chat.example>');
    expect(
      customEmojiToken({
        id: '75512661369970689',
        origin_domain: 'chat.example',
        name: 'dance',
        animated: true
      })
    ).toBe('<a:dance:75512661369970689@chat.example>');
  });

  it('rejects malformed identities before inserting them into a message', () => {
    expect(customEmojiToken({ id: '0', origin_domain: 'chat.example', name: 'party' })).toBe('');
    expect(customEmojiToken({ id: '123', origin_domain: 'bad/path', name: 'party' })).toBe('');
    expect(customEmojiUrl('123', 'bad/path')).toBe('');
  });

  it('uses the emoji origin for immutable federated media URLs', () => {
    expect(customEmojiUrl('75512661369970689', 'CHAT.Example.')).toBe(
      'https://chat.example/media/emojis/75512661369970689/thumbnail_128'
    );
  });
});

describe('emoji role allowance rules', () => {
  const makeRole = (id: string, name: string, position: number): Role => ({
    id,
    origin_domain: 'chat.example',
    guild_id: '10',
    guild_domain: 'chat.example',
    name,
    color: 0,
    hoist: false,
    position,
    permissions: '0',
    managed: false,
    mentionable: false
  });

  const singleRoleGuild = {
    id: '10',
    origin_domain: 'chat.example',
    roles: [makeRole('10', '@everyone', 0), makeRole('20', 'Biggest Booty', 1)]
  };

  const multiRoleGuild = {
    id: '10',
    origin_domain: 'chat.example',
    roles: [makeRole('10', '@everyone', 0), makeRole('20', 'Member', 1), makeRole('30', 'VIP', 2)]
  };

  it('defaults @everyone and every custom role to allowed and disables a single role cleanly', () => {
    expect(isEmojiEveryoneAllowed(singleRoleGuild, {})).toBe(true);
    expect(isEmojiRoleAllowed(singleRoleGuild, '10@chat.example', {})).toBe(true);
    expect(isEmojiRoleAllowed(singleRoleGuild, '20@chat.example', {})).toBe(true);
    expect(summarizeEmojiRoleAccess(singleRoleGuild, {})).toBe('Everyone can use');

    const disabled = setEmojiRoleAllowed(singleRoleGuild, {}, '20@chat.example', false);
    expect(disabled).toEqual({
      roles: [],
      denied_roles: ['20@chat.example']
    });
    expect(isEmojiRoleAllowed(singleRoleGuild, '10@chat.example', disabled)).toBe(true);
    expect(isEmojiRoleAllowed(singleRoleGuild, '20@chat.example', disabled)).toBe(false);
    expect(summarizeEmojiRoleAccess(singleRoleGuild, disabled)).toBe('@Biggest Booty disabled');

    const reenabled = setEmojiRoleAllowed(singleRoleGuild, disabled, '20@chat.example', true);
    expect(reenabled).toEqual({ roles: [], denied_roles: [] });
    expect(emojiRoleRulesEqual(singleRoleGuild, reenabled, {})).toBe(true);
  });

  it('supports disabling @everyone with allowed roles or disabling all roles', () => {
    const denyEveryone = setEmojiRoleAllowed(multiRoleGuild, {}, '10@chat.example', false);
    expect(denyEveryone).toEqual({
      roles: ['20@chat.example', '30@chat.example'],
      denied_roles: ['10@chat.example']
    });

    const vipOnly = setEmojiRoleAllowed(multiRoleGuild, denyEveryone, '20@chat.example', false);
    expect(vipOnly).toEqual({
      roles: ['30@chat.example'],
      denied_roles: ['10@chat.example']
    });
    expect(summarizeEmojiRoleAccess(multiRoleGuild, vipOnly)).toBe('Only @VIP');
    expect(
      emojiRoleRulesEqual(multiRoleGuild, vipOnly, { roles: ['30@chat.example'], denied_roles: [] })
    ).toBe(true);

    const nobody = setEmojiRoleAllowed(multiRoleGuild, vipOnly, '30@chat.example', false);
    expect(nobody).toEqual({
      roles: [],
      denied_roles: ['10@chat.example']
    });
    expect(isEmojiEveryoneAllowed(multiRoleGuild, nobody)).toBe(false);
    expect(isEmojiRoleAllowed(multiRoleGuild, '30@chat.example', nobody)).toBe(false);
    expect(summarizeEmojiRoleAccess(multiRoleGuild, nobody)).toBe('Disabled for all roles');
    expect(canonicalizeEmojiRoleRules(multiRoleGuild, nobody)).toEqual(nobody);
  });

  it('places @everyone first followed by custom roles in descending rank', () => {
    expect(sortEmojiPermissionRoles(multiRoleGuild).map((role) => role.id)).toEqual([
      '10',
      '30',
      '20'
    ]);
  });
});
