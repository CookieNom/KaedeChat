<script lang="ts">
  import { activeLocale, t } from '$lib/ui/locale';
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import { userErrorMessage } from '$lib/api/client';
  import { isGroupDm, ownsGroupDm } from '$lib/chat/direct-messages';
  import {
    changeRelationship,
    isRelationshipMutating,
    type RelationshipAction
  } from '$lib/chat/relationship-actions.svelte';
  import { entityKey, entityRef, sameEntity } from '$lib/chat/refs';
  import type { Channel, UserSummary } from '$lib/chat/types';
  import {
    accountCreatedAt,
    isApplicationUser,
    isSystemUser,
    userDisplayName,
    userPublicHandle
  } from '$lib/chat/users';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { presenceControl } from '$lib/stores/presence.svelte';
  import { assetUrl } from '$lib/media/assets';
  import { createMemberMenu } from '$lib/chat/member-menu.svelte';
  import RosterMember from './RosterMember.svelte';
  import ProfileIntro from './ProfileIntro.svelte';
  import DirectMessageContextMenu from './DirectMessageContextMenu.svelte';
  import ContextMenu, { type ContextMenuItem } from './ContextMenu.svelte';
  import Toast from './Toast.svelte';
  import Icon, { type IconName } from './Icon.svelte';
  let {
    channel,
    currentUser,
    drawer,
    onClose,
    onProfile,
    onMessage,
    onSettings
  }: {
    channel: Channel;
    currentUser: UserSummary;
    drawer: boolean;
    onClose: () => void;
    onProfile: (user: UserSummary, position: { x: number; y: number }) => void;
    onMessage: (user: UserSummary) => void;
    onSettings: (invite: boolean) => void;
  } = $props();
  type BannerMenuKind = 'friend' | 'more';
  const group = $derived(isGroupDm(channel));
  const label = $derived(group ? $t('ui_members_1044a4c0') : $t('ui_profile_d696a35b'));
  const members = $derived([currentUser, ...(channel.recipients ?? [])]);
  const peer = $derived(channel.recipients?.[0]);
  const selfPresence = $derived(presenceControl.state?.effective_status ?? 'online');
  const menu = createMemberMenu();
  let notice = $state('');
  let actionError = $state('');
  let bannerActions = $state<HTMLElement | null>(null);
  let friendButton = $state<HTMLButtonElement | null>(null);
  let moreButton = $state<HTMLButtonElement | null>(null);
  let openBannerMenu = $state<{ kind: BannerMenuKind; x: number; y: number } | null>(null);

  const peerRef = $derived(peer ? entityRef(peer) : '');
  const peerIsSelf = $derived(Boolean(peer && sameEntity(currentUser, peer)));
  const peerPublicHandle = $derived(peer ? userPublicHandle(peer) : null);
  const canBlockPeer = $derived(
    Boolean(peer && !peerIsSelf && !isSystemUser(peer) && peer.profile_resolved !== false)
  );
  const supportsRelationships = $derived(Boolean(peer && canBlockPeer && !isApplicationUser(peer)));
  const relationship = $derived(peer ? chatEntities.relationships.get(peerRef) : undefined);
  const relationshipType = $derived(relationship?.type ?? 'none');
  const relationshipBusy = $derived(isRelationshipMutating(peer));
  const friendMenuAvailable = $derived(
    supportsRelationships && ['friend', 'pending_in', 'pending_out'].includes(relationshipType)
  );

  function friendButtonIcon(): IconName {
    if (relationshipType === 'friend') return 'user-check';
    if (relationshipType === 'pending_out') return 'user-clock';
    return 'user-plus';
  }

  function friendButtonLabel(): string {
    if (relationshipBusy) return $t('ui_updating_dfe40efe');
    switch (relationshipType) {
      case 'friend':
        return $t('profile_friends_status');
      case 'pending_in':
        return $t('profile_respond_request');
      case 'pending_out':
        return $t('profile_request_sent');
      case 'blocked':
        return $t('profile_friend_blocked_hint');
      default:
        return $t('profile_add_friend');
    }
  }

  function showProfile(user: UserSummary, event: MouseEvent) {
    const rect = (event.currentTarget as HTMLElement).getBoundingClientRect();
    onProfile(user, { x: event.clientX || rect.left, y: event.clientY || rect.top });
  }
  function showDrawer(dialog: HTMLDialogElement) {
    dialog.showModal();
    return () => dialog.close();
  }
  function closeBannerMenu(restoreFocus = false) {
    const previous = openBannerMenu?.kind;
    openBannerMenu = null;
    if (restoreFocus && previous) {
      const trigger = previous === 'friend' ? friendButton : moreButton;
      trigger?.focus({ preventScroll: true });
    }
  }
  function toggleBannerMenu(kind: BannerMenuKind, event: MouseEvent) {
    event.stopPropagation();
    if (openBannerMenu?.kind === kind) {
      closeBannerMenu(false);
      return;
    }
    const trigger = event.currentTarget as HTMLElement;
    const rect = trigger.getBoundingClientRect();
    openBannerMenu = { kind, x: Math.round(rect.right), y: Math.round(rect.bottom) };
  }
  function ignoreBannerMenuDismiss(target: EventTarget): boolean {
    return Boolean(target instanceof Node && bannerActions?.contains(target));
  }
  async function applyRelationship(action: RelationshipAction) {
    if (!peer || !canBlockPeer || relationshipBusy) return;
    actionError = '';
    try {
      const updated = await changeRelationship(peer, action);
      if (!updated) return;
      if (action === 'add') notice = $t('ui_friend_request_sent_e05e1bac');
      else if (action === 'accept') notice = $t('friend_request_accepted');
      else if (action === 'remove') notice = $t('dm_friend_removed');
      else if (action === 'block') notice = $t('dm_user_blocked');
      else if (action === 'unblock') notice = $t('dm_user_unblocked');
    } catch (caught) {
      actionError = userErrorMessage(
        caught,
        action === 'block' || action === 'unblock'
          ? $t('profile_block_failed')
          : $t('ui_could_not_update_friendship_try_again_dd703ce2')
      );
    }
  }
  function handleFriendButtonClick(event: MouseEvent) {
    event.stopPropagation();
    if (!peer || relationshipBusy) return;
    if (relationshipType === 'none') {
      closeBannerMenu(false);
      void applyRelationship('add');
      return;
    }
    if (friendMenuAvailable) {
      toggleBannerMenu('friend', event);
    }
  }
  async function copyValue(value: string, successMessage: string) {
    actionError = '';
    try {
      if (!navigator.clipboard?.writeText) throw new Error('Clipboard unavailable');
      await navigator.clipboard.writeText(value);
      notice = successMessage;
    } catch {
      actionError = $t('dm_clipboard_denied');
    }
  }

  const bannerMenuItems = $derived.by((): ContextMenuItem[] => {
    if (!peer || !openBannerMenu) return [];
    if (openBannerMenu.kind === 'friend') {
      if (relationshipType === 'friend') {
        return [
          {
            id: 'remove-friend',
            label: $t('profile_remove_friend'),
            icon: 'user-minus',
            danger: true,
            disabled: relationshipBusy,
            subtitle: relationshipBusy ? $t('ui_updating_dfe40efe') : undefined,
            onSelect: () => applyRelationship('remove')
          }
        ];
      }
      if (relationshipType === 'pending_out') {
        return [
          {
            id: 'cancel-request',
            label: $t('profile_cancel_request'),
            icon: 'user-minus',
            danger: true,
            disabled: relationshipBusy,
            subtitle: relationshipBusy ? $t('ui_updating_dfe40efe') : undefined,
            onSelect: () => applyRelationship('dismiss-request')
          }
        ];
      }
      if (relationshipType === 'pending_in') {
        return [
          {
            id: 'accept-request',
            label: $t('profile_accept_request'),
            icon: 'user-check',
            disabled: relationshipBusy,
            subtitle: relationshipBusy ? $t('ui_updating_dfe40efe') : undefined,
            onSelect: () => applyRelationship('accept')
          },
          {
            id: 'decline-request',
            label: $t('profile_decline_request'),
            icon: 'x',
            danger: true,
            disabled: relationshipBusy,
            onSelect: () => applyRelationship('dismiss-request')
          }
        ];
      }
      return [];
    }

    const entries: ContextMenuItem[] = [];
    if (!peerIsSelf && !isSystemUser(peer)) {
      if (peer.profile_resolved === false) {
        entries.push({
          id: 'block-user',
          label: $t('profile_block'),
          icon: 'shield',
          danger: true,
          disabled: true,
          subtitle: $t('ui_profile_unavailable_158e5a22'),
          onSelect: () => undefined
        });
      } else {
        const blocked = relationshipType === 'blocked';
        entries.push({
          id: blocked ? 'unblock-user' : 'block-user',
          label: blocked ? $t('ui_unblock_712da631') : $t('profile_block'),
          icon: 'shield',
          danger: !blocked,
          disabled: relationshipBusy,
          subtitle: relationshipBusy
            ? $t('ui_updating_dfe40efe')
            : !blocked
              ? $t('profile_block_help')
              : undefined,
          onSelect: () => applyRelationship(blocked ? 'unblock' : 'block')
        });
      }
      entries.push({ kind: 'separator', id: 'sep-copy' });
    }
    if (peerPublicHandle) {
      const handle = `@${peerPublicHandle.replace(/^@/, '')}`;
      entries.push({
        id: 'copy-username',
        label: $t('ui_copy_username_7ba3cdab'),
        icon: 'copy',
        onSelect: () => copyValue(handle, $t('dm_username_copied'))
      });
    }
    const ref = peerRef;
    entries.push({
      id: 'copy-user-id',
      label: $t('profile_copy_user_id'),
      icon: 'hash',
      onSelect: () => copyValue(ref, $t('profile_user_id_copied'))
    });
    return entries;
  });
</script>

{#snippet details()}
  <header>
    <h2>
      {label}{#if group}
        <span>{members.length}</span>{/if}
    </h2>
    {#if group}
      <button
        type="button"
        class="icon-button"
        title={$t('ui_group_settings_ba4062f8')}
        aria-label={$t('ui_group_settings_ba4062f8')}
        onclick={() => onSettings(false)}><Icon name="settings" size={18} /></button
      >
    {/if}
    <button type="button" class="icon-button" aria-label={$t('ui_close_7d9eb7ac')} onclick={onClose}
      ><Icon name="x" size={18} /></button
    >
  </header>
  {#if group}
    <div class="members">
      {#each members as member (entityKey(member))}
        <RosterMember
          user={member}
          displayName={userDisplayName(member)}
          presence={member === currentUser
            ? selfPresence === 'invisible'
              ? 'offline'
              : selfPresence
            : chatEntities.presenceFor(member)}
          owner={ownsGroupDm(channel, member)}
          onProfile={showProfile}
          onMemberMenu={menu.open}
        />
      {/each}
      {#if members.length < 10}
        <button type="button" class="secondary-button" onclick={() => onSettings(true)}
          ><Icon name="user-plus" size={18} />{$t('dm_invite_group')}</button
        >
      {/if}
    </div>
    {#if menu.target}
      <DirectMessageContextMenu
        member={menu.target.user}
        x={menu.target.x}
        y={menu.target.y}
        {currentUser}
        onClose={menu.close}
        onViewProfile={onProfile}
        {onMessage}
        onNotice={(message) => (notice = message)}
        onError={(message) => (notice = message)}
      />
    {/if}
  {:else if peer}
    {@const created = accountCreatedAt(peer)}
    <div class="banner">
      {#if peer.banner_hash}<img
          src={assetUrl(peer.banner_hash, 'thumbnail_512', peer)}
          alt=""
        />{/if}
      <div bind:this={bannerActions} class="banner-actions">
        {#if supportsRelationships}
          <button
            bind:this={friendButton}
            type="button"
            class="banner-icon-btn"
            class:is-friend={relationshipType === 'friend'}
            class:is-pending-in={relationshipType === 'pending_in'}
            class:is-pending-out={relationshipType === 'pending_out'}
            class:is-active={openBannerMenu?.kind === 'friend'}
            disabled={relationshipBusy || relationshipType === 'blocked'}
            aria-label={friendButtonLabel()}
            title={friendButtonLabel()}
            aria-haspopup={friendMenuAvailable ? 'menu' : undefined}
            aria-expanded={friendMenuAvailable ? openBannerMenu?.kind === 'friend' : undefined}
            onclick={handleFriendButtonClick}
          >
            <Icon name={friendButtonIcon()} size={18} />
            {#if relationshipType === 'pending_in'}
              <span class="pending-badge" aria-hidden="true"></span>
            {/if}
          </button>
        {/if}
        <button
          bind:this={moreButton}
          type="button"
          class="banner-icon-btn"
          class:is-active={openBannerMenu?.kind === 'more'}
          aria-label={$t('profile_more_options')}
          title={$t('profile_more_options')}
          aria-haspopup="menu"
          aria-expanded={openBannerMenu?.kind === 'more'}
          onclick={(event) => toggleBannerMenu('more', event)}
        >
          <Icon name="more" size={18} />
        </button>
      </div>
    </div>
    <div class="profile">
      <ProfileIntro user={peer} presence={chatEntities.presenceFor(peer)} />
      {#if actionError}
        <p class="action-error" role="alert">{actionError}</p>
      {/if}
      {#if created}
        <section>
          <h3>{$t('profile_member_since')}</h3>
          <time datetime={created.toISOString()}
            >{created.toLocaleDateString($activeLocale, {
              month: 'short',
              day: 'numeric',
              year: 'numeric'
            })}</time
          >
        </section>
      {/if}
      <button type="button" class="secondary-button" onclick={(event) => showProfile(peer, event)}
        >{$t('ui_view_profile_d4788f25')}</button
      >
    </div>
    {#if openBannerMenu && bannerMenuItems.length}
      <ContextMenu
        x={openBannerMenu.x}
        y={openBannerMenu.y}
        label={openBannerMenu.kind === 'friend' ? friendButtonLabel() : $t('profile_more_options')}
        items={bannerMenuItems}
        onClose={closeBannerMenu}
        ignoreDismiss={ignoreBannerMenuDismiss}
      />
    {/if}
  {/if}
  <Toast message={notice} onDismiss={() => (notice = '')} />
{/snippet}

{#if drawer}
  <dialog {@attach dismissOnBackdrop} {@attach showDrawer} aria-label={label} oncancel={onClose}>
    {@render details()}
  </dialog>
{:else}
  <aside class="dm-details" aria-label={label}>{@render details()}</aside>
{/if}

<style>
  aside,
  dialog {
    min-height: 0;
    overflow: auto;
    overscroll-behavior: contain;
    border: 0;
    border-left: 1px solid var(--line-soft);
    padding: 0;
    color: var(--text);
    background: var(--sidebar);
  }
  aside {
    grid-column: 2;
    grid-row: 2/-1;
  }
  dialog {
    margin: 0 0 0 auto;
    width: min(320px, 94vw);
    max-width: none;
    height: 100dvh;
    max-height: none;
    box-shadow: var(--shadow-lg);
  }
  dialog::backdrop {
    background: rgb(12 10 9 / 55%);
  }
  header {
    display: flex;
    align-items: center;
    padding: 0.4rem 0.5rem 0.4rem 1rem;
  }
  h2 {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    font-size: 0.9rem;
    margin: 0 auto 0 0;
  }
  h2 span {
    border-radius: 1rem;
    background: var(--surface-hover);
    padding: 0.1rem 0.5rem;
    font-size: 0.78rem;
    color: var(--text-soft);
  }
  .members {
    padding: 0 0.6rem 1rem;
  }
  .secondary-button {
    width: 100%;
    gap: 0.5rem;
    margin-top: 1rem;
  }
  .banner {
    position: relative;
    height: 106px;
    overflow: hidden;
    background:
      radial-gradient(circle at 82% 12%, rgb(255 255 255 / 12%), transparent 34%),
      linear-gradient(135deg, color-mix(in srgb, var(--accent) 76%, #31221f), var(--pine));
  }
  .banner::after {
    position: absolute;
    inset: 0;
    background: linear-gradient(to bottom, transparent 45%, rgb(0 0 0 / 18%));
    content: '';
    pointer-events: none;
  }
  img {
    width: 100%;
    height: 100%;
    object-fit: cover;
  }
  .banner-actions {
    position: absolute;
    z-index: 2;
    top: 10px;
    right: 10px;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .banner-icon-btn {
    position: relative;
    display: grid;
    width: 32px;
    height: 32px;
    padding: 0;
    place-items: center;
    border: 1px solid rgb(255 255 255 / 18%);
    border-radius: 50%;
    color: white;
    background: rgb(14 13 12 / 64%);
    box-shadow: 0 1px 4px rgb(0 0 0 / 28%);
    cursor: pointer;
    backdrop-filter: blur(8px);
    transition:
      background-color 120ms ease,
      border-color 120ms ease,
      opacity 120ms ease;
  }
  .banner-icon-btn:hover:not(:disabled),
  .banner-icon-btn.is-active {
    border-color: rgb(255 255 255 / 32%);
    background: rgb(14 13 12 / 86%);
  }
  .banner-icon-btn:focus-visible {
    outline: 2px solid white;
    outline-offset: 2px;
  }
  .banner-icon-btn:disabled {
    cursor: not-allowed;
    opacity: 0.56;
  }
  .banner-icon-btn.is-pending-in {
    border-color: color-mix(in srgb, var(--accent) 70%, white);
    background: color-mix(in srgb, var(--accent) 68%, rgb(14 13 12 / 82%));
  }
  .pending-badge {
    position: absolute;
    top: -1px;
    right: -1px;
    width: 9px;
    height: 9px;
    border: 2px solid rgb(14 13 12 / 88%);
    border-radius: 50%;
    background: #3ba55d;
  }
  @media (pointer: coarse) {
    .banner-icon-btn {
      width: 36px;
      height: 36px;
    }
  }
  .profile {
    padding: 0 1rem 1rem;
    overflow-wrap: anywhere;
  }
  .action-error {
    margin: 0.75rem 0 0;
    color: var(--danger);
    font-size: 0.8rem;
  }
  section {
    margin-top: 1rem;
    border-top: 1px solid var(--line-soft);
    padding-top: 1rem;
    font-size: 0.85rem;
  }
  h3 {
    font-size: 0.75rem;
    margin: 0 0 0.4rem;
    color: var(--text-muted);
  }
</style>
