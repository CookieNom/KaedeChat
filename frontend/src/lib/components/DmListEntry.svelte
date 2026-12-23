<script lang="ts">
  import { isGroupDm } from '$lib/chat/direct-messages';
  import { statusClock, statusText } from '$lib/chat/status';
  import type { Channel } from '$lib/chat/types';
  import { isSystemUser, SYSTEM_AVATAR_URL } from '$lib/chat/users';
  import { assetUrl } from '$lib/media/assets';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { t } from '$lib/ui/locale';
  import Icon from './Icon.svelte';
  import PresenceIndicator from './PresenceIndicator.svelte';

  let { channel, title }: { channel: Channel; title: string } = $props();
  const group = $derived(isGroupDm(channel));
  const recipient = $derived(channel.recipients?.[0]);
  const status = $derived(
    group || !recipient
      ? ''
      : statusText(recipient, $statusClock, chatEntities.presenceFor(recipient))
  );
</script>

<span class="avatar avatar-small presence-avatar">
  {#if group}
    <Icon name="users" size={16} />
  {:else if isSystemUser(recipient)}
    <img src={SYSTEM_AVATAR_URL} alt="" />
  {:else if recipient?.avatar_hash}
    <img src={assetUrl(recipient.avatar_hash, 'thumbnail_128', recipient)} alt="" />
  {:else}
    {recipient?.profile_resolved === false
      ? '•'
      : (recipient?.username.slice(0, 1).toUpperCase() ?? '?')}
  {/if}
  {#if recipient && !group}
    <PresenceIndicator user={recipient} />
  {/if}
</span>
<span class="dm-list-label">
  <strong>{title}</strong>
  {#if channel.continuation_requester}
    <small>{$t('dm_privacy_asked', { name: channel.continuation_requester })}</small>
  {:else if status}
    <small title={status}>{status}</small>
  {/if}
</span>
