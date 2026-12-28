<script lang="ts">
  import { userErrorMessage } from '$lib/api/client';
  import {
    fetchPublicPages,
    isStalePublicPages,
    publicReason,
    savePublicForum,
    type PublicForumSettings,
    type PublicPages
  } from '$lib/chat/public-pages';
  import { t } from '$lib/ui/locale';
  import ConfirmDialog from './ConfirmDialog.svelte';
  import Icon from './Icon.svelte';

  let {
    guildRef,
    pages,
    forum,
    disabled = false,
    showName = true,
    onUpdate
  }: {
    guildRef: string;
    pages: PublicPages;
    forum: PublicForumSettings;
    disabled?: boolean;
    showName?: boolean;
    onUpdate: (pages: PublicPages) => void;
  } = $props();

  let busy = $state(false);
  let error = $state('');
  let asking = $state<'publish' | 'unpublish' | 'older' | null>(null);
  let includeOlder = $state(false);
  let listed = $state(false);
  let indexable = $state(false);

  const blocked = $derived(
    !pages.available
      ? publicReason(pages.unavailable_reason) || $t('public_reason_other')
      : pages.suspended
        ? $t('public_guild_suspended_short')
        : !pages.published || pages.needs_owner_confirmation
          ? $t('public_forum_needs_guild')
          : !forum.eligible
            ? publicReason(forum.ineligible_reason) || $t('public_reason_other')
            : ''
  );
  // Search engines are only allowed on pages people can also find by browsing.
  const canIndex = $derived(pages.indexable && pages.listed);
  const locked = $derived(busy || disabled);

  function ask(action: 'publish' | 'unpublish' | 'older') {
    includeOlder = false;
    listed = forum.listed;
    indexable = forum.indexable && canIndex;
    error = '';
    asking = action;
  }

  async function save(change: Partial<PublicForumSettings>, older = false) {
    if (locked) return;
    busy = true;
    error = '';
    try {
      onUpdate(await savePublicForum(guildRef, { ...forum, ...change }, older));
      asking = null;
    } catch (caught) {
      error = isStalePublicPages(caught)
        ? $t('public_settings_stale')
        : userErrorMessage(caught, $t('public_settings_save_failed'));
      // The current settings must be visible before another attempt.
      if (isStalePublicPages(caught)) {
        asking = null;
        await fetchPublicPages(guildRef).then(onUpdate, () => undefined);
      }
    } finally {
      busy = false;
    }
  }
</script>

<div class="public-forum" aria-busy={busy}>
  <div class="heading">
    <div>
      {#if showName}<strong>{forum.name}</strong>{/if}
      <span class="state" class:on={forum.public && !forum.suspended}>
        <Icon name={forum.public ? 'globe' : 'lock'} size={15} />
        {forum.suspended
          ? $t('public_state_suspended')
          : forum.public
            ? $t('public_state_public')
            : $t('public_forum_members_only')}
      </span>
    </div>
    <div class="actions">
      {#if forum.public}
        {#if forum.url && !forum.suspended}
          <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- Public pages are served outside this app. -->
          <a
            class="secondary-button small-button"
            href={forum.url}
            target="_blank"
            rel="noopener"
            data-sveltekit-reload>{$t('public_view_page')}</a
          >
        {/if}
        <button
          class="secondary-button small-button"
          type="button"
          disabled={locked}
          onclick={() => ask('unpublish')}>{$t('public_forum_make_private')}</button
        >
      {:else}
        <button
          class="primary-button small-button"
          type="button"
          disabled={locked || forum.suspended || Boolean(blocked)}
          onclick={() => ask('publish')}>{$t('public_forum_make_public')}</button
        >
      {/if}
    </div>
  </div>
  {#if forum.suspended}
    <p class="field-hint">
      {$t('public_suspended_reason', {
        reason: forum.suspend_reason || $t('public_no_reason')
      })}
    </p>
  {:else if !forum.public && blocked}
    <p class="field-hint">{blocked}</p>
  {/if}
  {#if forum.public}
    <div class="toggle-list">
      <label class="toggle-row">
        <span>
          <strong>{$t('public_forum_listed')}</strong>
          <small>{$t('public_forum_listed_help')}</small>
        </span>
        <input
          type="checkbox"
          checked={forum.listed}
          disabled={locked}
          onchange={(event) => {
            const next = event.currentTarget.checked;
            // Show the saved value until the server accepts the change.
            event.currentTarget.checked = forum.listed;
            void save({ listed: next });
          }}
        />
      </label>
      <label class="toggle-row">
        <span>
          <strong>{$t('public_indexable')}</strong>
          <small
            >{!canIndex
              ? $t('public_forum_indexable_blocked')
              : forum.listed
                ? $t('public_forum_indexable_help')
                : $t('public_forum_indexable_needs_listing')}</small
          >
        </span>
        <input
          type="checkbox"
          checked={forum.indexable}
          disabled={locked || (!(canIndex && forum.listed) && !forum.indexable)}
          onchange={(event) => {
            const next = event.currentTarget.checked;
            event.currentTarget.checked = forum.indexable;
            void save({ indexable: next });
          }}
        />
      </label>
    </div>
    {#if forum.older_posts > 0}
      <div class="older">
        <p class="field-hint">{$t('public_older_count', { count: forum.older_posts })}</p>
        <button
          class="secondary-button small-button"
          type="button"
          disabled={locked || forum.suspended}
          onclick={() => ask('older')}>{$t('public_older_publish')}</button
        >
      </div>
    {/if}
  {/if}
  {#if error && !asking}<p class="form-error" role="alert">{error}</p>{/if}
</div>

{#if asking === 'publish'}
  <ConfirmDialog
    title={$t('public_forum_publish_title', { name: forum.name })}
    confirmLabel={$t('public_forum_make_public')}
    {busy}
    {error}
    onConfirm={() =>
      void save({ public: true, listed, indexable: indexable && listed }, includeOlder)}
    onClose={() => (asking = null)}
  >
    <ul>
      <li>{$t('public_forum_publish_new')}</li>
      <li>{$t(includeOlder ? 'public_older_included' : 'public_forum_publish_old')}</li>
      <li>{$t('public_forum_publish_authors')}</li>
    </ul>
    <div class="toggle-list">
      <label class="toggle-row">
        <span
          ><strong>{$t('public_forum_listed')}</strong><small
            >{$t('public_forum_listed_help')}</small
          ></span
        >
        <input type="checkbox" bind:checked={listed} disabled={busy} />
      </label>
      <label class="toggle-row">
        <span
          ><strong>{$t('public_older_include')}</strong><small>{$t('public_older_members')}</small
          ></span
        >
        <input type="checkbox" bind:checked={includeOlder} disabled={busy} />
      </label>
      {#if canIndex && listed}
        <label class="toggle-row">
          <span
            ><strong>{$t('public_indexable')}</strong><small
              >{$t('public_forum_indexable_help')}</small
            ></span
          >
          <input type="checkbox" bind:checked={indexable} disabled={busy} />
        </label>
      {/if}
    </div>
  </ConfirmDialog>
{:else if asking === 'older'}
  <ConfirmDialog
    title={$t('public_older_title', { name: forum.name })}
    confirmLabel={$t('public_older_publish')}
    {busy}
    {error}
    onConfirm={() => void save({}, true)}
    onClose={() => (asking = null)}
  >
    <ul>
      <li>{$t('public_older_included')}</li>
      <li>{$t('public_older_members')}</li>
      <li>{$t('public_older_search')}</li>
      <li>{$t('public_older_undo')}</li>
    </ul>
  </ConfirmDialog>
{:else if asking === 'unpublish'}
  <ConfirmDialog
    title={$t('public_forum_unpublish_title', { name: forum.name })}
    confirmLabel={$t('public_forum_make_private')}
    danger
    {busy}
    {error}
    onConfirm={() => void save({ public: false })}
    onClose={() => (asking = null)}
  >
    <p>{$t('public_forum_unpublish_body')}</p>
  </ConfirmDialog>
{/if}

<style>
  .public-forum {
    display: grid;
    gap: 0.6rem;
    min-width: 0;
  }
  .heading,
  .heading > div {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem 0.7rem;
    min-width: 0;
  }
  .heading,
  .older {
    justify-content: space-between;
  }
  .older {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem 0.7rem;
  }
  strong {
    overflow-wrap: anywhere;
  }
  .state {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    color: var(--text-muted);
    font-size: 0.8rem;
    font-weight: var(--weight-semibold);
  }
  .state.on {
    color: var(--pine);
  }
  p {
    margin: 0;
  }
  @media (max-width: 480px) {
    .actions,
    .actions > :global(*) {
      flex: 1 1 auto;
    }
  }
</style>
