import { describe, expect, it } from 'vitest';

import type { Channel, Message, ReadStateStatus, UserSummary } from '$lib/chat/types';
import { directMessageUnreadCount } from './counts';
import { buildTimeline } from '$lib/chat/timeline';
import { applyIncomingMessage, applyReadStateDispatch } from './read-state';

const currentUser = {
  id: '1',
  origin_domain: 'home.test'
} as UserSummary;

const initial: ReadStateStatus = {
  channel_id: '10',
  channel_domain: 'home.test',
  guild_id: '5',
  guild_domain: 'home.test',
  last_message_id: '19',
  last_message_domain: 'home.test',
  read_message_id: '19',
  read_message_domain: 'home.test',
  mention_count: 0,
  unread: false
};

const guildChannel = {
  id: '10',
  origin_domain: 'home.test',
  guild_id: '5',
  guild_domain: 'home.test'
} as Channel;

const directMessageChannel = {
  ...guildChannel,
  guild_id: null,
  guild_domain: null
} as Channel;

function message(overrides: Partial<Message> = {}): Message {
  return {
    id: '20',
    origin_domain: 'home.test',
    channel_id: '10',
    channel_domain: 'home.test',
    author_id: '2',
    author_domain: 'remote.test',
    author: null,
    content: 'hello',
    message_type: 0,
    flags: 0,
    client_nonce: null,
    referenced_message_id: null,
    referenced_message_domain: null,
    mention_user_refs: [],
    edited_at: null,
    deleted_at: null,
    created_at: '2026-08-07T00:00:00Z',
    ...overrides
  };
}

describe('realtime read-state reduction', () => {
  it('marks messages from another user unread and increments direct mentions', () => {
    const [updated] = applyIncomingMessage(
      [initial],
      message({
        author_id: '1',
        author_domain: 'remote.test',
        mention_user_refs: [{ id: '1', origin_domain: 'home.test' }]
      }),
      currentUser,
      guildChannel
    );

    expect(updated).toMatchObject({
      last_message_id: '20',
      mention_count: 1,
      unread: true
    });
    const [foreignMention] = applyIncomingMessage(
      [initial],
      message({
        author_id: '1',
        author_domain: 'remote.test',
        mention_user_refs: [{ id: '1', origin_domain: 'remote.test' }]
      }),
      currentUser,
      guildChannel
    );
    expect(foreignMention).toMatchObject({ unread: true, mention_count: 0 });
  });
  it('does not turn the sender’s own message into an unread notification', () => {
    const [unchanged] = applyIncomingMessage(
      [initial],
      message({ author_id: '1', author_domain: 'home.test' }),
      currentUser,
      guildChannel
    );

    expect(unchanged).toEqual(initial);
  });

  it('treats server mention totals as authoritative without replacing the latest message', () => {
    const unread = { ...initial, last_message_id: '20', mention_count: 1, unread: true };
    const [updated] = applyReadStateDispatch([unread], {
      channel_id: '10',
      channel_domain: 'home.test',
      last_message_id: '20',
      last_message_domain: 'home.test',
      mention_count: 0
    });

    expect(updated).toMatchObject({
      last_message_id: '20',
      read_message_id: '20',
      mention_count: 0,
      unread: false
    });
  });

  it('does not let a late acknowledgement erase a newer unread message', () => {
    const unread = { ...initial, last_message_id: '21', mention_count: 0, unread: true };
    const [updated] = applyReadStateDispatch([unread], {
      channel_id: '10',
      channel_domain: 'home.test',
      last_message_id: '20',
      last_message_domain: 'home.test',
      mention_count: 0
    });

    expect(updated).toMatchObject({
      last_message_id: '21',
      read_message_id: '20',
      unread: true
    });
  });

  it('does not double-count a replayed message dispatch', () => {
    const once = applyIncomingMessage(
      [initial],
      message({ mention_user_refs: [{ id: '1', origin_domain: 'home.test' }] }),
      currentUser,
      guildChannel
    );
    const twice = applyIncomingMessage(
      once,
      message({ mention_user_refs: [{ id: '1', origin_domain: 'home.test' }] }),
      currentUser,
      guildChannel
    );

    expect(twice[0].mention_count).toBe(1);
  });

  it('creates a realtime unread state when a direct message has no loaded read state yet', () => {
    const [created] = applyIncomingMessage([], message(), currentUser, directMessageChannel);

    expect(created).toEqual({
      channel_id: '10',
      channel_domain: 'home.test',
      guild_id: null,
      guild_domain: null,
      last_message_id: '20',
      last_message_domain: 'home.test',
      read_message_id: null,
      read_message_domain: null,
      mention_count: 0,
      unread: true
    });
    expect(directMessageUnreadCount([created])).toBe(1);
  });

  it('handles legacy gateway events that encoded empty mentions as an object', () => {
    const directState = { ...initial, guild_id: null, guild_domain: null };
    const [updated] = applyIncomingMessage(
      [directState],
      message({ id: '21', mention_user_refs: {} as never }),
      currentUser,
      directMessageChannel
    );

    expect(updated.unread).toBe(true);
    expect(updated.last_message_id).toBe('21');
    expect(directMessageUnreadCount([updated])).toBe(1);
  });

  it('absent channel metadata', () => {
    expect(applyIncomingMessage([], message(), currentUser, null)).toEqual([]);
  });

  it('increments mention_count only for effective mentions and respects @everyone/@role suppressions', () => {
    const massMention = message({
      mention_user_refs: [{ id: '1', origin_domain: 'home.test' }],
      direct_mention_user_refs: [],
      mention_everyone: true
    });
    expect(
      applyIncomingMessage([initial], massMention, currentUser, guildChannel, {
        suppressEveryone: true
      })[0]
    ).toMatchObject({ unread: true, mention_count: 0 });
    expect(
      applyIncomingMessage([initial], massMention, currentUser, guildChannel, {
        suppressEveryone: false
      })[0]
    ).toMatchObject({ unread: true, mention_count: 1 });

    const roleMention = message({
      mention_user_refs: [{ id: '1', origin_domain: 'home.test' }],
      direct_mention_user_refs: [],
      mention_role_refs: [{ id: '9', origin_domain: 'home.test' }]
    });
    expect(
      applyIncomingMessage([initial], roleMention, currentUser, guildChannel, {
        suppressRoles: true,
        memberRoleIds: ['9']
      })[0]
    ).toMatchObject({ unread: true, mention_count: 0 });

    const directWithSuppressedEveryone = message({
      mention_user_refs: [{ id: '1', origin_domain: 'home.test' }],
      direct_mention_user_refs: [{ id: '1', origin_domain: 'home.test' }],
      mention_everyone: true
    });
    expect(
      applyIncomingMessage([initial], directWithSuppressedEveryone, currentUser, guildChannel, {
        suppressEveryone: true,
        suppressRoles: true
      })[0]
    ).toMatchObject({ unread: true, mention_count: 1 });
  });
});

it('ignores an older cross-device read update without losing newer mentions', () => {
  const state = {
    ...initial,
    read_message_id: '20',
    last_message_id: '30',
    mention_count: 2,
    unread: true
  };
  expect(
    applyReadStateDispatch([state], {
      channel_id: state.channel_id,
      channel_domain: state.channel_domain,
      last_message_id: '15',
      last_message_domain: state.channel_domain,
      mention_count: 0
    })
  ).toEqual([state]);
});

it('accepts a versioned manual rewind and rejects acknowledgements from before it', () => {
  const reset = applyReadStateDispatch([initial], {
    channel_id: initial.channel_id,
    channel_domain: initial.channel_domain,
    last_message_id: null,
    last_message_domain: null,
    mention_count: 1,
    read_version: 1,
    manual_unread: true,
    first_unread_at: '2026-09-14T15:32:00Z'
  });
  expect(reset[0]).toMatchObject({
    read_version: 1,
    read_message_id: null,
    unread: true,
    first_unread_at: '2026-09-14T15:32:00Z'
  });
  expect(
    applyReadStateDispatch(reset, {
      channel_id: initial.channel_id,
      channel_domain: initial.channel_domain,
      last_message_id: '19',
      last_message_domain: 'home.test',
      mention_count: 0,
      read_version: 0
    })
  ).toEqual(reset);
  expect(
    applyReadStateDispatch(reset, {
      channel_id: initial.channel_id,
      channel_domain: initial.channel_domain,
      last_message_id: '19',
      last_message_domain: 'home.test',
      mention_count: 0,
      read_version: 1
    })[0].unread
  ).toBe(false);
});

it('places an inclusive unread boundary before the first retained message', () => {
  const first = message();
  const items = buildTimeline([first], first, true);
  expect(items.findIndex((item) => item.kind === 'new')).toBeLessThan(
    items.findIndex((item) => item.kind === 'message')
  );
  expect(items.some((item) => item.kind === 'new')).toBe(true);
  expect(buildTimeline([first], first).some((item) => item.kind === 'new')).toBe(false);
});
