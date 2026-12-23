<script lang="ts">
  import { statusText, statusClock } from '$lib/chat/status';
  import { t } from '$lib/ui/locale';
  import { assetUrl } from '$lib/media/assets';
  import type { PresenceStatus, UserSummary } from '$lib/chat/types';
  import { isApplicationUser, userPublicHandle } from '$lib/chat/users';
  import Icon from './Icon.svelte';
  import AnimatedAssetImage from './AnimatedAssetImage.svelte';

  let {
    user,
    presence,
    displayName,
    nameColor,
    offline = false,
    owner = false,
    onMemberMenu,
    onProfile
  }: {
    user: UserSummary;
    presence: PresenceStatus;
    displayName: string;
    nameColor?: string;
    offline?: boolean;
    owner?: boolean;
    onMemberMenu: (user: UserSummary, event: MouseEvent | KeyboardEvent) => void;
    onProfile: (user: UserSummary, event: MouseEvent) => void;
  } = $props();
  const status = $derived(statusText(user, $statusClock, presence));
  let hovered = $state(false);
</script>

<div class="roster-row">
  <button
    class:offline
    class="roster-member"
    type="button"
    title={userPublicHandle(user) ?? displayName}
    oncontextmenu={(event) => onMemberMenu(user, event)}
    onkeydown={(event) => onMemberMenu(user, event)}
    onclick={(event) => onProfile(user, event)}
    onpointerenter={(event) => {
      if (event.pointerType !== 'touch') hovered = true;
    }}
    onpointerleave={() => {
      hovered = false;
    }}
  >
    <span class="roster-avatar" aria-hidden="true">
      {#if user.avatar_hash}
        <AnimatedAssetImage
          src={assetUrl(user.avatar_hash, 'thumbnail_128', user)}
          kind="member-avatar"
          {hovered}
        />
      {:else}
        {displayName.slice(0, 1).toUpperCase()}
      {/if}
      <i class={`presence-dot presence-${presence}`}></i>
    </span>
    <span class="roster-member-copy">
      <span class="roster-name" style:color={nameColor}
        ><strong>{displayName}</strong>{#if owner}<small class="owner"
            >{$t('ui_owner_4b1b8aa3')}</small
          >{/if}{#if isApplicationUser(user)}<small class="app-badge">{$t('ui_app_b7179fe7')}</small
          >{/if}</span
      >
      {#if status}
        <small title={status}>{status}</small>
      {/if}
    </span>
  </button>
  <button
    class="member-actions"
    type="button"
    aria-haspopup="menu"
    aria-label={`${$t('ui_member_actions_54cf71ae')} · ${displayName}`}
    title={$t('ui_member_actions_54cf71ae')}
    onclick={(event) => onMemberMenu(user, event)}
    oncontextmenu={(event) => onMemberMenu(user, event)}
    onkeydown={(event) => onMemberMenu(user, event)}
  >
    <Icon name="more" size={18} />
  </button>
</div>

<style>
  .roster-row {
    display: flex;
    align-items: center;
    border-radius: 8px;
  }

  .roster-row:hover,
  .roster-row:focus-within {
    background: var(--surface-hover);
  }

  .member-actions {
    display: grid;
    place-items: center;
    flex: none;
    width: 34px;
    height: 34px;
    border: 0;
    border-radius: 8px;
    color: var(--text-muted);
    background: transparent;
    cursor: pointer;
  }

  .member-actions:hover,
  .member-actions:focus-visible {
    color: var(--text);
    background: var(--surface-raised);
  }

  @media (hover: hover) and (pointer: fine) {
    .roster-row:not(:hover):not(:has(:focus-visible)) .member-actions {
      opacity: 0;
      pointer-events: none;
    }
  }

  @media (pointer: coarse) {
    .member-actions {
      width: 44px;
      height: 44px;
    }
  }

  .roster-member {
    display: flex;
    flex: 1;
    min-width: 0;
    align-items: center;
    gap: 0.65rem;
    border: 0;
    border-radius: 8px;
    padding: 0.42rem 0.5rem;
    color: var(--text-soft);
    background: transparent;
    text-align: left;
    cursor: pointer;
  }

  .roster-member:hover,
  .roster-member:focus-visible {
    color: var(--text);
  }

  .roster-member.offline {
    opacity: 0.5;
  }

  .roster-member.offline:hover,
  .roster-member.offline:focus-visible {
    opacity: 0.82;
  }

  .roster-avatar {
    position: relative;
    display: grid;
    width: 34px;
    height: 34px;
    flex: 0 0 auto;
    place-items: center;
    border-radius: 50%;
    color: var(--on-pine);
    background: var(--pine);
    font-size: 0.72rem;
    font-weight: 800;
  }

  .roster-avatar:has(> :global(img), > :global(canvas)) {
    background: transparent;
  }

  .roster-avatar :global(img),
  .roster-avatar :global(canvas) {
    width: 100%;
    height: 100%;
    border-radius: inherit;
    clip-path: circle(50%);
    object-fit: cover;
  }

  .roster-avatar .presence-dot {
    position: absolute;
    right: -1px;
    bottom: -1px;
    border: 3px solid var(--sidebar);
  }

  .roster-member-copy {
    display: grid;
    min-width: 0;
    gap: 2px;
  }

  .roster-member-copy strong,
  .roster-member-copy small {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .roster-name {
    display: flex;
    min-width: 0;
    align-items: center;
    gap: 0.35rem;
  }

  .app-badge {
    border-radius: 4px;
    padding: 0.08rem 0.28rem;
    color: var(--on-accent, white);
    background: var(--accent);
    font-size: 0.52rem;
    font-weight: 800;
    letter-spacing: 0.04em;
  }

  .roster-member-copy strong {
    font-size: 0.79rem;
    font-weight: var(--weight-semibold);
  }

  .roster-member-copy small {
    color: var(--text-muted);
    font-size: 0.65rem;
  }

  .roster-name .owner {
    flex: none;
    color: var(--accent-text);
    font-weight: 700;
  }
</style>
