import { beforeEach, expect, it, vi } from 'vitest';
import { inviteRecipients, sendInviteToRecipient } from './invite-recipients';
import type { Channel, Relationship, UserSummary } from './types';

const { api, encryptMessage, initializeE2EE } = vi.hoisted(() => {
  const encryptMessage = vi.fn();
  return {
    api: vi.fn(),
    encryptMessage,
    initializeE2EE: vi.fn(async () => ({ encryptMessage }))
  };
});
vi.mock('$lib/api/client', () => ({ api }));
vi.mock('$lib/e2ee/client', () => ({ initializeE2EE }));

function user(id: string, domain = 'chat.example'): UserSummary {
  const username = `person${id}`;
  return {
    id,
    origin_domain: domain,
    username,
    handle: `${username}@${domain}`,
    display_name: null,
    avatar_hash: null
  };
}

function relationship(user: UserSummary, type: Relationship['type'] = 'friend'): Relationship {
  return { user, type, created_at: '', updated_at: '' };
}

const sender = user('1');
const peer = user('2', 'remote.example');
const link = 'https://guild.example/invite/abcdefgh';
const dm: Channel = {
  id: '93',
  origin_domain: 'remote.example',
  guild_id: null,
  guild_domain: null,
  type: 1,
  recipients: [peer],
  name: null,
  topic: null,
  position: 0,
  parent_id: null,
  parent_domain: null,
  rate_limit_per_user: 0,
  last_message_id: null,
  last_message_domain: null,
  encryption_mode: 'plaintext'
};

beforeEach(() => {
  api.mockReset();
  encryptMessage.mockReset();
});

it('offers people in writable DMs and friends without a DM, once per federated identity', () => {
  const friend = user(peer.id);
  const blocked = user('3');
  const rekeying = user('4');
  const channels: Channel[] = [
    dm,
    { ...dm, type: 3, recipients: [peer, friend] },
    { ...dm, recipients: [blocked] },
    { ...dm, recipients: [{ ...user('5'), account_type: 'system' }] },
    { ...dm, recipients: [rekeying], encryption_mode: 'e2ee', encryption_state: 'rekeying' }
  ];
  const relationships = [
    relationship(friend),
    relationship(peer),
    relationship(blocked, 'blocked'),
    relationship(rekeying),
    relationship(user('6'), 'pending_out'),
    relationship({ ...user('7'), bot: true })
  ];
  expect(inviteRecipients(channels, relationships)).toEqual([
    { user: peer, channel: dm },
    { user: friend, channel: null }
  ]);
});

it('opens a friend’s own DM before posting the generated link with the caller’s retry nonce', async () => {
  api.mockResolvedValueOnce(dm).mockResolvedValueOnce({ delivery_status: 'pending' });
  const result = await sendInviteToRecipient({ user: peer, channel: null }, link, sender, 'nonce');
  expect(api.mock.calls).toEqual([
    ['/users/@me/channels', { method: 'POST', body: JSON.stringify({ handle: peer.handle }) }],
    [
      '/channels/93%40remote.example/messages',
      { method: 'POST', body: JSON.stringify({ content: link, client_nonce: 'nonce' }) }
    ]
  ]);
  expect(result).toBe('queued');
});

it('posts only the encrypted envelope for a secure DM and stops if encryption fails', async () => {
  const channel: Channel = { ...dm, encryption_mode: 'e2ee', encryption_state: 'active' };
  const recipient = { user: peer, channel };
  const e2ee = { ciphertext: 'sealed' };
  encryptMessage.mockRejectedValueOnce(new Error('Device unavailable')).mockResolvedValueOnce(e2ee);
  await expect(sendInviteToRecipient(recipient, link, sender, 'nonce')).rejects.toThrow(
    'Device unavailable'
  );
  expect(api).not.toHaveBeenCalled();
  api.mockResolvedValueOnce({ delivery_status: 'delivered' });
  await expect(sendInviteToRecipient(recipient, link, sender, 'nonce')).resolves.toBe('sent');
  expect(initializeE2EE).toHaveBeenCalledWith(sender);
  expect(encryptMessage).toHaveBeenCalledWith(channel, link, { rich: {} });
  expect(api).toHaveBeenCalledWith('/channels/93%40remote.example/messages', {
    method: 'POST',
    body: JSON.stringify({ e2ee, client_nonce: 'nonce' })
  });
});

it.each([
  { status: 'queued' },
  { ...dm, recipients: [user(peer.id, 'different.example')] },
  { ...dm, type: 3 },
  { ...dm, encryption_mode: 'e2ee', encryption_state: 'rekeying' }
])('stops before posting when the opened DM is unavailable for this person', async (opened) => {
  api.mockResolvedValueOnce(opened);
  await expect(
    sendInviteToRecipient({ user: peer, channel: null }, link, sender, 'nonce')
  ).rejects.toThrow();
  expect(api).toHaveBeenCalledTimes(1);
});
