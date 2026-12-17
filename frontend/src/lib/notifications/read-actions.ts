import { api } from '$lib/api/client';
import { entityRef, type FederatedIdentity } from '$lib/chat/refs';
import type { ReadStateStatus } from '$lib/chat/types';
import { chatEntities } from '$lib/stores/entities.svelte';

export async function markConversationsRead(filter: { guild?: string; channel?: string } = {}) {
  const user = chatEntities.currentUser;
  const snapshot = await api<ReadStateStatus[]>('/users/@me/read-states');
  // A fixed snapshot ensures messages arriving during the operation remain unread.
  for (const state of snapshot) {
    if (chatEntities.currentUser !== user) return;
    const channel = `${state.channel_id}@${state.channel_domain}`;
    if (filter.channel && filter.channel !== channel) continue;
    if (filter.guild && filter.guild !== `${state.guild_id}@${state.guild_domain}`) continue;
    if (state.can_read_history === false) continue;
    if (!state.last_message_id || !state.last_message_domain) continue;
    await api(`/channels/${encodeURIComponent(channel)}/ack`, {
      method: 'POST',
      body: JSON.stringify({
        message_id: `${state.last_message_id}@${state.last_message_domain}`,
        read_version: state.read_version ?? 0
      })
    });
  }
  if (chatEntities.currentUser !== user) return;
  const refreshed = await api<ReadStateStatus[]>('/users/@me/read-states');
  if (chatEntities.currentUser === user) chatEntities.readStates.replace(refreshed);
}

export function canMarkUnread(state?: ReadStateStatus) {
  return Boolean(
    state &&
    !state.unread &&
    state.can_read_history !== false &&
    state.last_message_id &&
    state.last_message_domain
  );
}

export async function markConversationUnread(
  channel: FederatedIdentity,
  isCurrent: () => boolean,
  message?: FederatedIdentity
) {
  const user = chatEntities.currentUser;
  const valid = () => isCurrent() && chatEntities.currentUser === user;
  const matches = (state: ReadStateStatus) =>
    state.channel_id === channel.id && state.channel_domain === channel.origin_domain;
  let states = await api<ReadStateStatus[]>('/users/@me/read-states');
  if (!valid()) return;
  const current = states.find(matches);
  // A new message may already have made the conversation unread while the menu was open.
  if (message || canMarkUnread(current)) {
    const target = message
      ? entityRef(message)
      : `${current?.last_message_id}@${current?.last_message_domain}`;
    await api(`/channels/${encodeURIComponent(entityRef(channel))}/ack`, {
      method: 'POST',
      body: JSON.stringify({
        message_id: target,
        mark_unread: true,
        read_version: current?.read_version ?? 0
      })
    });
    if (!valid()) return;
    states = await api<ReadStateStatus[]>('/users/@me/read-states');
    if (!valid()) return;
  }
  chatEntities.readStates.replace(states);
  return states.find(matches);
}
