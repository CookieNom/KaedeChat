<script lang="ts">
  import { tick } from 'svelte';
  import { resolve } from '$app/paths';
  import { api, userErrorMessage } from '$lib/api/client';
  import { assetUrl } from '$lib/media/assets';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { mediaUploads, userAssetKey } from '$lib/stores/media-uploads.svelte';
  import type { UserSummary } from '$lib/chat/types';
  import {
    userDisplayName,
    isSystemUser,
    SYSTEM_AVATAR_URL,
    isApplicationUser
  } from '$lib/chat/users';
  import { statusClock, statusText } from '$lib/chat/status';
  import { t } from '$lib/ui/locale';
  import BioField from './BioField.svelte';
  import BioText from './BioText.svelte';
  import StatusField from './StatusField.svelte';
  import Icon from './Icon.svelte';
  let {
    user,
    presence,
    editable = false,
    disabled = false,
    onCopyUsername,
    copyingUsername = false,
    onSaved,
    onEditAvatar
  }: {
    user: UserSummary;
    presence?: string;
    editable?: boolean;
    disabled?: boolean;
    onCopyUsername?: () => void;
    copyingUsername?: boolean;
    onSaved?: (user: UserSummary) => void;
    onEditAvatar?: () => void;
  } = $props();
  type Field = 'custom_status' | 'display_name' | 'bio';
  let field = $state<Field | null>(null);
  let draft = $state('');
  let minutes = $state<number | null>(null);
  let durationError = $state('');
  let busy = $state(false);
  let error = $state('');
  let form = $state<HTMLFormElement>();
  let brokenAvatarSrc = $state<string | null>(null);
  const optimisticAvatarSrc = $derived(
    isSystemUser(user) ? '' : mediaUploads.previewFor(userAssetKey(user, 'avatar'))
  );
  const avatarSrc = $derived(
    optimisticAvatarSrc
      ? optimisticAvatarSrc
      : isSystemUser(user)
        ? SYSTEM_AVATAR_URL
        : user.avatar_hash
          ? assetUrl(user.avatar_hash, 'thumbnail_128', user)
          : ''
  );
  const status = $derived(statusText(user, $statusClock));
  const bubble = $derived(
    field === 'custom_status' ? draft.trim() : statusText(user, $statusClock, presence)
  );
  const expiry = $derived(status ? user.custom_status_expires_at : null);
  const original = $derived(field === 'custom_status' ? status : field ? (user[field] ?? '') : '');
  const changed = $derived(
    draft.trim() !== original || (field === 'custom_status' && minutes !== (expiry ? -1 : null))
  );
  const invalid = $derived(
    !changed ||
      (field === 'custom_status' && (draft.length > 128 || Boolean(durationError) || minutes === 0))
  );
  async function edit(key: Field) {
    if (disabled || busy) return;
    error = '';
    durationError = '';
    draft = key === 'custom_status' ? status : (user[key] ?? '');
    minutes = expiry ? -1 : null;
    field = key;
    await tick();
    form?.querySelector<HTMLElement>('textarea,input')?.focus();
  }
  async function save() {
    if (!field || busy || disabled || invalid) return;
    busy = true;
    error = '';
    try {
      const updated = await api<UserSummary>('/users/@me', {
        method: 'PATCH',
        body: JSON.stringify({
          [field]: draft.trim() || null,
          ...(field === 'custom_status' && minutes !== -1
            ? { custom_status_duration_minutes: minutes }
            : {})
        })
      });
      const next: UserSummary = {
        id: user.id,
        origin_domain: user.origin_domain,
        username: user.username,
        handle: user.handle,
        avatar_hash: updated.avatar_hash,
        banner_hash: updated.banner_hash,
        display_name: updated.display_name,
        bio: updated.bio,
        custom_status: updated.custom_status,
        custom_status_expires_at: updated.custom_status_expires_at,
        profile_version: updated.profile_version
      };
      chatEntities.applyUserProfile(next);
      onSaved?.(next);
      field = null;
    } catch (caught) {
      error = userErrorMessage(
        caught,
        field === 'custom_status' ? $t('profile_status_failed') : $t('profile_save_failed')
      );
    } finally {
      busy = false;
    }
  }
</script>

<div class="intro">
  <div class="portrait">
    <div class="picture">
      <span class="face">
        {#if avatarSrc && brokenAvatarSrc !== avatarSrc}<img
            src={avatarSrc}
            alt=""
            referrerpolicy="no-referrer"
            onerror={() => (brokenAvatarSrc = avatarSrc)}
          />{:else}{user.profile_resolved === false
            ? '•'
            : user.username.slice(0, 1).toUpperCase()}{/if}
      </span>
      {#if onEditAvatar}
        <button
          type="button"
          class="avatar-trigger"
          {disabled}
          aria-label={$t('ui_change_avatar_732392ee')}
          title={$t('ui_change_avatar_732392ee')}
          onclick={() => {
            if (!disabled) onEditAvatar();
          }}
        >
          <span class="avatar-edit-overlay" aria-hidden="true">
            <Icon name="edit" size={20} />
          </span>
        </button>
      {:else if editable}<a
          href={resolve('settings#profile')}
          aria-label={$t('profile_change_picture')}
        ></a>{/if}
      {#if presence}<i
          class={presence}
          role="img"
          aria-label={presence === 'dnd' ? 'Do not disturb' : presence}
          title={presence === 'dnd' ? 'Do not disturb' : presence}
        ></i>{/if}
    </div>
    {#if editable && !field}
      <button
        class="status-bubble"
        aria-label={bubble ? $t('profile_edit_custom', { name: bubble }) : $t('profile_set_custom')}
        {disabled}
        onclick={() => edit('custom_status')}
        ><span>{bubble || $t('profile_set_custom')}</span><Icon name="edit" size={14} /></button
      >
    {:else if bubble}<div class="status-bubble">{bubble}</div>{/if}
  </div>
  <h2>
    {field === 'display_name' ? draft.trim() || user.username : userDisplayName(user)}
    {#if isSystemUser(user)}<small class="app-badge">SYSTEM</small
      >{:else if isApplicationUser(user)}<small class="app-badge">{$t('ui_bot_fb000ced')}</small
      >{/if}
    {#if editable && !field}<button
        class="pencil"
        aria-label={$t('profile_edit_display_name')}
        {disabled}
        onclick={() => edit('display_name')}><Icon name="edit" size={16} /></button
      >{/if}
  </h2>
  <div class="handle">
    {#if user.profile_resolved === false}
      {$t('ui_profile_unavailable_kaede_will_refresh_it_aut_98439c44')}
    {:else}
      <span>@{user.handle.replace(/^@/, '')}</span>
      {#if onCopyUsername}
        <button
          type="button"
          class="copy-username"
          aria-label={$t('ui_copy_username_7ba3cdab')}
          title={$t('ui_copy_username_7ba3cdab')}
          disabled={copyingUsername}
          onclick={onCopyUsername}
        >
          <Icon name="copy" size={14} />
        </button>
      {/if}
    {/if}
  </div>
  {#if field}
    <form
      bind:this={form}
      autocomplete="off"
      onsubmit={(event) => {
        event.preventDefault();
        void save();
      }}
    >
      {#if field === 'custom_status'}
        <StatusField
          bind:value={draft}
          bind:minutes
          bind:invalidReason={durationError}
          expires={expiry}
          disabled={busy}
        />
      {:else if field === 'display_name'}
        <label
          >{$t('ui_display_name_2b7f6a84')}<input
            autocomplete="off"
            bind:value={draft}
            placeholder={user.username}
            maxlength="100"
            disabled={busy}
          /></label
        >
      {:else}
        <BioField bind:value={draft} disabled={busy || disabled} rows={4} />
      {/if}
      {#if error}<p role="alert">{error}</p>{/if}
      <div class="buttons">
        {#if field === 'custom_status' && status}<button
            type="button"
            class="clear"
            disabled={busy}
            onclick={() => {
              draft = '';
              minutes = null;
              void save();
            }}>{$t('profile_clear_status')}</button
          >{/if}
        <button
          class="secondary-button"
          type="button"
          disabled={busy}
          onclick={() => (field = null)}>{$t('dm_privacy_cancel')}</button
        >
        <button class="primary-button" disabled={busy || disabled || invalid}
          >{busy ? $t('ui_saving_23e39291') : $t('ui_save_1509f561')}</button
        >
      </div>
    </form>
  {:else if user.bio?.trim() || editable}
    <div class="bio">
      <BioText value={user.bio?.trim() ?? ''} />{#if editable}<button
          class="pencil"
          aria-label={$t('profile_edit_bio')}
          {disabled}
          onclick={() => edit('bio')}
          >{#if !user.bio}{$t('profile_add_bio')}{/if}<Icon name="edit" size={15} /></button
        >{/if}
    </div>
  {/if}
</div>

<style>
  .intro {
    position: relative;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .portrait {
    display: flex;
    align-items: flex-start;
    gap: 14px;
    margin-top: -44px;
    margin-bottom: 10px;
  }
  .picture,
  .face {
    width: 88px;
    height: 88px;
    border-radius: 50%;
  }
  .picture {
    position: relative;
    z-index: 1;
    flex: none;
  }
  .face {
    display: grid;
    place-items: center;
    overflow: hidden;
    background: var(--pine);
    border: 5px solid var(--surface-raised);
    font-size: 1.6rem;
    color: white;
    font-weight: 800;
  }
  .face:has(> img) {
    background: var(--surface-raised);
  }
  .face img {
    width: 100%;
    height: 100%;
    object-fit: cover;
  }
  .picture a {
    position: absolute;
    inset: 0;
    border-radius: 50%;
  }
  .picture a:hover {
    background: #0003;
  }
  .avatar-trigger {
    position: absolute;
    inset: 5px;
    display: grid;
    place-items: center;
    padding: 0;
    border: 0;
    border-radius: 50%;
    background: transparent;
    color: #fff;
    cursor: pointer;
    overflow: hidden;
  }
  .avatar-trigger:disabled {
    cursor: not-allowed;
    filter: none;
    opacity: 1;
  }
  .avatar-trigger:focus-visible {
    outline: 3px solid var(--focus);
    outline-offset: 2px;
  }
  .avatar-edit-overlay {
    position: absolute;
    inset: 0;
    display: grid;
    place-items: center;
    background: rgb(0 0 0 / 50%);
    opacity: 0;
    transition: opacity 150ms ease;
  }
  .avatar-trigger:not(:disabled):hover .avatar-edit-overlay,
  .avatar-trigger:not(:disabled):focus-visible .avatar-edit-overlay {
    opacity: 1;
  }
  .picture i {
    position: absolute;
    right: 2px;
    bottom: 2px;
    width: 22px;
    height: 22px;
    border-radius: 50%;
    background: #808896;
    border: 4px solid var(--surface-raised);
    pointer-events: none;
  }
  .picture .online {
    background: #3ba55d;
  }
  .picture .idle {
    background: #f0a61b;
  }
  .picture .dnd {
    background: #ed4245;
  }
  .status-bubble {
    position: relative;
    min-width: 0;
    margin-top: 36px;
    border: 1px solid var(--line);
    border-radius: 18px;
    background: var(--surface-subtle);
    padding: 10px 13px;
    color: var(--text);
    font-size: 0.89rem;
    line-height: 1.4;
    text-align: left;
    white-space: pre-wrap;
    box-shadow: 0 3px 10px #0001;
  }
  .status-bubble::before,
  .status-bubble::after {
    content: '';
    position: absolute;
    background: inherit;
    border: 1px solid var(--line);
    border-radius: 50%;
    width: 10px;
    height: 10px;
    top: -9px;
    left: 9px;
  }
  .status-bubble::after {
    width: 5px;
    height: 5px;
    top: -16px;
    left: 1px;
  }
  button.status-bubble {
    display: flex;
    gap: 8px;
    align-items: center;
    cursor: pointer;
  }
  .status-bubble span {
    min-width: 0;
  }
  .status-bubble :global(svg) {
    flex: none;
    color: var(--text-muted);
  }
  @media (hover: hover) {
    .handle:not(:hover, :focus-within) .copy-username {
      opacity: 0;
    }
    button.status-bubble:not(:hover, :focus-visible) :global(svg),
    h2:not(:hover) .pencil:not(:focus-visible) :global(svg),
    .bio:not(:hover) .pencil:not(:focus-visible) :global(svg) {
      opacity: 0;
    }
  }
  h2 {
    margin: 0;
    font-size: 1.36rem;
    line-height: 1.25;
  }
  .handle {
    display: flex;
    width: fit-content;
    align-items: center;
    gap: 4px;
    overflow-wrap: anywhere;
    color: var(--text-muted);
    font-size: 0.82rem;
    margin-top: 3px;
  }
  .bio {
    margin-top: 12px;
    white-space: pre-wrap;
    color: var(--text-soft);
    line-height: 1.5;
    font-size: 0.9rem;
  }
  .pencil,
  .clear {
    min-width: 32px;
    min-height: 32px;
  }
  .copy-username {
    flex: none;
    width: 26px;
    height: 26px;
    padding: 0;
  }
  .copy-username:disabled {
    cursor: wait;
    opacity: 0.6;
  }
  .copy-username,
  .pencil,
  .clear {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    vertical-align: middle;
    border: 0;
    background: transparent;
    border-radius: 9px;
    color: var(--text-muted);
    cursor: pointer;
    font-size: 0.84rem;
  }
  button:not(.primary-button, .avatar-trigger):hover:not(:disabled) {
    background: var(--surface-hover);
    color: var(--text);
  }
  form {
    margin-top: 14px;
    display: grid;
    gap: 12px;
  }
  form label {
    display: grid;
    gap: 6px;
    font-size: 0.85rem;
  }
  form input {
    width: 100%;
    min-width: 0;
    padding: 10px;
    border-radius: 10px;
    border: 1px solid var(--line);
    background: var(--surface-subtle);
    color: var(--text);
  }
  .buttons {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 6px;
    flex-wrap: wrap;
  }
  .buttons button {
    min-height: 38px;
    padding: 6px 10px;
    font-size: 0.82rem;
  }
  .clear {
    margin-right: auto;
  }
</style>
