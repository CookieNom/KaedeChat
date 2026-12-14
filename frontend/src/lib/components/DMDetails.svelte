<script lang="ts">
  import { activeLocale, t } from '$lib/ui/locale';
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import { isGroupDm, ownsGroupDm } from '$lib/chat/direct-messages';
  import { entityKey } from '$lib/chat/refs';
  import type { Channel, UserSummary } from '$lib/chat/types';
  import { accountCreatedAt, userDisplayName } from '$lib/chat/users';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { presenceControl } from '$lib/stores/presence.svelte';
  import { assetUrl } from '$lib/media/assets';
  import { createMemberMenu } from '$lib/chat/member-menu.svelte';
  import RosterMember from './RosterMember.svelte';
  import ProfileIntro from './ProfileIntro.svelte';
  import DirectMessageContextMenu from './DirectMessageContextMenu.svelte';
  import Toast from './Toast.svelte';
  import Icon from './Icon.svelte';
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
  const group = $derived(isGroupDm(channel));
  const label = $derived(group ? $t('ui_members_1044a4c0') : $t('ui_profile_d696a35b'));
  const members = $derived([currentUser, ...(channel.recipients ?? [])]);
  const peer = $derived(channel.recipients?.[0]);
  const selfPresence = $derived(presenceControl.state?.effective_status ?? 'online');
  const menu = createMemberMenu();
  let notice = $state('');
  function showProfile(user: UserSummary, event: MouseEvent) {
    const rect = (event.currentTarget as HTMLElement).getBoundingClientRect();
    onProfile(user, { x: event.clientX || rect.left, y: event.clientY || rect.top });
  }
  function showDrawer(dialog: HTMLDialogElement) {
    dialog.showModal();
    return () => dialog.close();
  }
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
    <Toast message={notice} onDismiss={() => (notice = '')} />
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
    </div>
    <div class="profile">
      <ProfileIntro user={peer} presence={chatEntities.presenceFor(peer)} />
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
  {/if}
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
    height: 106px;
    background: linear-gradient(
      135deg,
      color-mix(in srgb, var(--accent) 76%, #31221f),
      var(--pine)
    );
  }
  img {
    width: 100%;
    height: 100%;
    object-fit: cover;
  }
  .profile {
    padding: 0 1rem 1rem;
    overflow-wrap: anywhere;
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
