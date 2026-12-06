import { api } from '$lib/api/client';
import { initializeE2EE } from '$lib/e2ee/client';
import { translate } from '$lib/ui/locale';
import { friendsWithoutVisibleDm } from './dm-picker';
import { entityRef, sameEntity } from './refs';
import type { Channel, Message, Relationship, UserSummary } from './types';
import { isApplicationUser, isSystemUser, userPublicHandle } from './users';

export interface InviteRecipient {
  user: UserSummary;
  channel: Channel | null;
}

function isDirectMessage(channel: Channel): channel is Channel & { recipients: [UserSummary] } {
  return (
    channel.guild_id === null &&
    channel.type === 1 &&
    channel.conversation_type !== 'group' &&
    !channel.dm_successor_id &&
    channel.recipients?.length === 1
  );
}

function canSend(channel: Channel): boolean {
  if (channel.encryption_mode === 'e2ee') return channel.encryption_state === 'active';
  return (
    channel.encryption_mode === 'plaintext' ||
    (channel.encryption_mode === undefined && !channel.encryption_state)
  );
}

function isPerson(user: UserSummary): boolean {
  return !isApplicationUser(user) && !isSystemUser(user) && Boolean(userPublicHandle(user));
}

export function inviteRecipients(
  channels: Channel[],
  relationships: Relationship[]
): InviteRecipient[] {
  const directMessages = channels.filter(isDirectMessage);
  const blocked = new Set(
    relationships.filter((item) => item.type === 'blocked').map((item) => entityRef(item.user))
  );
  const recipients = new Map<string, InviteRecipient>();
  for (const channel of directMessages) {
    const user = channel.recipients[0];
    if (isPerson(user) && !blocked.has(entityRef(user)) && canSend(channel)) {
      recipients.set(entityRef(user), { user, channel });
    }
  }
  for (const user of friendsWithoutVisibleDm(relationships, directMessages)) {
    if (isPerson(user)) recipients.set(entityRef(user), { user, channel: null });
  }
  return [...recipients.values()];
}

export async function sendInviteToRecipient(
  recipient: InviteRecipient,
  link: string,
  sender: UserSummary,
  nonce: string
): Promise<'sent' | 'queued' | 'failed'> {
  if (!isPerson(recipient.user) || sameEntity(recipient.user, sender)) {
    throw new Error(translate('ui_could_not_open_that_conversation_try_again_89297a41'));
  }
  const channel =
    recipient.channel ??
    (await api<Channel | { status: 'queued' }>('/users/@me/channels', {
      method: 'POST',
      body: JSON.stringify({ handle: recipient.user.handle })
    }));
  if ('status' in channel) {
    throw new Error(translate('ui_that_person_s_instance_is_temporarily_unavail_84cbe6e4'));
  }
  if (
    !isDirectMessage(channel) ||
    !sameEntity(channel.recipients[0], recipient.user) ||
    !isPerson(channel.recipients[0]) ||
    !canSend(channel)
  ) {
    throw new Error(translate('ui_could_not_open_that_conversation_try_again_89297a41'));
  }
  let body;
  if (channel.encryption_mode === 'e2ee') {
    const client = await initializeE2EE(sender);
    body = { e2ee: await client.encryptMessage(channel, link, { rich: {} }) };
  } else {
    body = { content: link };
  }
  const saved = await api<Message | { status: 'queued' }>(
    `/channels/${encodeURIComponent(entityRef(channel))}/messages`,
    { method: 'POST', body: JSON.stringify({ ...body, client_nonce: nonce }) }
  );
  if (!('status' in saved) && saved.delivery_status === 'failed') return 'failed';
  return 'status' in saved ||
    saved.delivery_status === 'pending' ||
    saved.delivery_status === 'retrying'
    ? 'queued'
    : 'sent';
}
