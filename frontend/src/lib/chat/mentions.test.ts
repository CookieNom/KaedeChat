import { describe, expect, it } from 'vitest';

import {
  classifyMessageMention,
  expandedEncryptedGuildMentionRecipients,
  isEffectiveMention,
  mentionsUser
} from './mentions';
import type { Message } from './types';

const ann = {
  id: '75512661369970688',
  origin_domain: 'chat.example',
  username: 'ann',
  handle: 'ann@chat.example'
};

const guildUser = (id: string) => ({
  id,
  origin_domain: 'guild.example',
  username: `u${id}`,
  display_name: null,
  avatar_hash: null,
  handle: `u${id}@guild.example`
});

describe('message mention matching', () => {
  it('matches complete usernames and federated handles case-insensitively', () => {
    expect(mentionsUser('Hello @ANN!', ann)).toBe(true);
    expect(mentionsUser('Hello @ann.', ann)).toBe(true);
    expect(mentionsUser('Hello @ann@chat.example.', ann)).toBe(true);
    expect(mentionsUser('Hello <@75512661369970688@chat.example>', ann)).toBe(true);
    expect(mentionsUser('Hello <@75512661369970688>', ann, 'chat.example')).toBe(true);
  });

  it('does not notify prefix matches, email fragments, or other handles', () => {
    expect(mentionsUser('Hello @anna', ann)).toBe(false);
    expect(mentionsUser('Email me at friend@ann.test', ann)).toBe(false);
    expect(mentionsUser('Hello @ann@other.example', ann)).toBe(false);
    expect(mentionsUser('Hello <@75512661369970689@chat.example>', ann)).toBe(false);
    expect(mentionsUser('Hello <@75512661369970688>', ann, 'other.example')).toBe(false);
  });

  it('expands encrypted role/everyone intent to exact qualified member refs', () => {
    const members = [
      {
        guild_id: '1',
        guild_domain: 'guild.example',
        user: guildUser('10'),
        nickname: null,
        role_ids: ['2']
      },
      {
        guild_id: '1',
        guild_domain: 'guild.example',
        user: guildUser('11'),
        nickname: null,
        role_ids: []
      }
    ];
    const roles = [
      {
        id: '2',
        origin_domain: 'guild.example',
        guild_id: '1',
        guild_domain: 'guild.example',
        name: 'notify',
        color: 0,
        permissions: '0',
        position: 1,
        hoist: false,
        mentionable: true
      }
    ];
    expect(
      expandedEncryptedGuildMentionRecipients(
        {
          userRefs: ['20@remote.example'],
          roleRefs: ['2@guild.example'],
          everyone: false
        },
        members,
        roles,
        '11@guild.example',
        true
      )
    ).toEqual(['10@guild.example', '11@guild.example', '20@remote.example']);
    expect(
      expandedEncryptedGuildMentionRecipients(
        { userRefs: [], roleRefs: [], everyone: true },
        members,
        roles,
        undefined,
        true
      )
    ).toEqual(['10@guild.example', '11@guild.example']);
  });
  it('does not expand broad or unmentionable roles without permission', () => {
    const members = [
      {
        guild_id: '1',
        guild_domain: 'guild.example',
        user: guildUser('10'),
        nickname: null,
        role_ids: ['2']
      }
    ];
    const roles = [
      {
        id: '2',
        origin_domain: 'guild.example',
        guild_id: '1',
        guild_domain: 'guild.example',
        name: 'quiet',
        color: 0,
        permissions: '0',
        position: 1,
        hoist: false,
        mentionable: false
      }
    ];

    expect(
      expandedEncryptedGuildMentionRecipients(
        {
          userRefs: [],
          roleRefs: ['2@guild.example'],
          everyone: true
        },
        members,
        roles
      )
    ).toEqual([]);
    for (const intent of [
      { userRefs: [], roleRefs: [], everyone: true },
      { userRefs: [], roleRefs: ['2@guild.example'], everyone: false }
    ]) {
      expect(
        expandedEncryptedGuildMentionRecipients(intent, members, roles, undefined, true)
      ).toEqual(['10@guild.example']);
      expect(
        expandedEncryptedGuildMentionRecipients(intent, members, roles, undefined, false)
      ).toEqual([]);
    }
  });

  it('classifies effective_mention across direct, role, @everyone, and E2EE expanded messages', () => {
    const viewer = { id: '10', origin_domain: 'guild.example' };
    const baseMessage = (overrides: Partial<Message>): Message =>
      ({
        id: '100',
        origin_domain: 'guild.example',
        channel_id: '5',
        channel_domain: 'guild.example',
        author_id: '99',
        author_domain: 'guild.example',
        author: null,
        content: 'hello',
        message_type: 0,
        flags: 0,
        client_nonce: null,
        referenced_message_id: null,
        referenced_message_domain: null,
        mention_user_refs: [viewer],
        edited_at: null,
        deleted_at: null,
        created_at: '2026-12-19T00:00:00Z',
        ...overrides
      }) as Message;

    // @everyone only: suppressed when suppressEveryone is true, allowed when false
    const massMsg = baseMessage({
      content: 'hi @everyone',
      mention_everyone: true,
      direct_mention_user_refs: [],
      mention_role_refs: []
    });
    expect(isEffectiveMention(massMsg, viewer)).toBe(true);
    expect(isEffectiveMention(massMsg, viewer, { suppressEveryone: true })).toBe(false);

    // @role only: suppressed when suppressRoles is true, allowed when false
    const roleMsg = baseMessage({
      content: 'hi <@&2>',
      mention_everyone: false,
      direct_mention_user_refs: [],
      mention_role_refs: [{ id: '2', origin_domain: 'guild.example' }]
    });
    expect(isEffectiveMention(roleMsg, viewer, { memberRoleIds: ['2'] })).toBe(true);
    expect(isEffectiveMention(roleMsg, viewer, { memberRoleIds: ['2'], suppressRoles: true })).toBe(
      false
    );

    // @everyone + @role held by viewer: if only @everyone is suppressed, @role still triggers
    const massAndRole = baseMessage({
      mention_everyone: true,
      direct_mention_user_refs: [],
      mention_role_refs: [{ id: '2', origin_domain: 'guild.example' }]
    });
    expect(
      isEffectiveMention(massAndRole, viewer, {
        memberRoleIds: ['2'],
        suppressEveryone: true,
        suppressRoles: false
      })
    ).toBe(true);
    expect(
      isEffectiveMention(massAndRole, viewer, {
        memberRoleIds: ['2'],
        suppressEveryone: true,
        suppressRoles: true
      })
    ).toBe(false);

    // Direct @user overrides both suppressEveryone and suppressRoles (supports domain or origin_domain)
    const directMsg = baseMessage({
      mention_everyone: true,
      direct_mention_user_refs: [{ id: '10', domain: 'guild.example' }],
      mention_role_refs: [{ id: '2', origin_domain: 'guild.example' }]
    });
    expect(
      isEffectiveMention(directMsg, viewer, {
        suppressEveryone: true,
        suppressRoles: true
      })
    ).toBe(true);

    // E2EE @everyone where mention_user_refs was client-expanded does NOT misclassify as direct
    const encryptedEveryone = baseMessage({
      content: null,
      e2ee: {
        message_mention_everyone: true,
        message_mention_role_refs: [],
        message_mention_user_refs: [],
        message_replied_user_ref: null
      }
    });
    expect(classifyMessageMention(encryptedEveryone, viewer, { suppressEveryone: true })).toEqual({
      isRecipient: true,
      isDirect: false,
      isEveryone: true,
      isRole: false,
      effective: false
    });

    // E2EE @role where mention_user_refs was client-expanded does NOT misclassify as direct
    const encryptedRole = baseMessage({
      content: null,
      e2ee: {
        message_mention_everyone: false,
        message_mention_role_refs: ['2@guild.example'],
        message_mention_user_refs: [],
        message_replied_user_ref: null
      }
    });
    expect(
      classifyMessageMention(encryptedRole, viewer, {
        memberRoleIds: ['2'],
        suppressRoles: true
      })
    ).toEqual({
      isRecipient: true,
      isDirect: false,
      isEveryone: false,
      isRole: true,
      effective: false
    });
  });
});
