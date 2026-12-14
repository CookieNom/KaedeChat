import { api } from '$lib/api/client';
import { chatEntities } from '$lib/stores/entities.svelte';
import { entityRef } from './refs';
import type { Channel } from './types';

export async function leaveGroupDm(channel: Channel) {
  await api(`/users/@me/channels/${encodeURIComponent(entityRef(channel))}/group/leave`, {
    method: 'POST'
  });
  chatEntities.removeChannel(channel);
}
