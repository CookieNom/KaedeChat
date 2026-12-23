<script lang="ts">
  import type { UserSummary } from '$lib/chat/types';
  import { userDisplayName } from '$lib/chat/users';
  import { assetUrl } from '$lib/media/assets';
  import AnimatedAssetImage from './AnimatedAssetImage.svelte';

  let { user, nickname }: { user: UserSummary; nickname?: string | null } = $props();
  const src = $derived(user.avatar_hash && assetUrl(user.avatar_hash, 'thumbnail_128', user));
  let hovered = $state(false);
</script>

<span
  class="avatar avatar-small"
  aria-hidden="true"
  onpointerenter={(event) => (hovered = event.pointerType !== 'touch')}
  onpointerleave={() => (hovered = false)}
>
  {#if src}
    <AnimatedAssetImage {src} kind="member-avatar" {hovered} />
  {:else if user.profile_resolved === false}
    •
  {:else}
    {Array.from(nickname?.trim() || userDisplayName(user))[0]?.toUpperCase()}
  {/if}
</span>
