import { api } from '$lib/api/client';
import { chatEntities } from '$lib/stores/entities.svelte';
import { confirmDialog } from '$lib/ui/dialogs';
import { translate } from '$lib/ui/locale';
import { dmTitle } from './direct-messages';
import { entityRef } from './refs';
import type { Channel } from './types';

export async function leaveGroupDm(channel: Channel) {
  const message = translate('ui_confirm_leave_guild', { name: dmTitle(channel) });
  if (
    !(await confirmDialog({
      title: 'Leave group',
      message,
      confirmLabel: 'Leave group',
      danger: true
    }))
  )
    return false;
  await api(`/users/@me/channels/${encodeURIComponent(entityRef(channel))}/group/leave`, {
    method: 'POST'
  });
  chatEntities.removeChannel(channel);
  return true;
}
