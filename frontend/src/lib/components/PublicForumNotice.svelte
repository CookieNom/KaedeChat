<script lang="ts">
  import {
    postsPublicly,
    PublicPostCancelled,
    type PublicStatus
  } from '$lib/chat/public-forums.svelte';
  import { userErrorMessage } from '$lib/api/client';
  import { t } from '$lib/ui/locale';
  import Icon from './Icon.svelte';

  let {
    status,
    topic = false,
    onPublishOlder
  }: {
    status: PublicStatus | null;
    topic?: boolean;
    onPublishOlder?: () => Promise<void>;
  } = $props();
  let busy = $state(false);
  let error = $state('');

  async function publishOlder() {
    if (busy || !onPublishOlder) return;
    busy = true;
    error = '';
    try {
      await onPublishOlder();
    } catch (caught) {
      if (!(caught instanceof PublicPostCancelled))
        error = userErrorMessage(caught, $t('public_older_failed'));
    } finally {
      busy = false;
    }
  }
  const membersOnly = $derived(topic && status?.topic_public === false);
</script>

{#if status?.forum_public}
  <div class="public-notice" class:members-only={membersOnly} role="note">
    <Icon name={membersOnly ? 'lock' : 'globe'} size={17} />
    <p>
      {#if membersOnly}
        <strong>{$t('public_forum_members_only')}</strong>
        {$t('public_forum_members_only_detail')}
      {:else}
        <strong>{$t('public_forum_notice')}</strong>
        {#if !status.author_eligible}{$t('public_forum_ineligible')}{/if}
      {/if}
    </p>
    {#if !membersOnly && status.url}
      <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- Public pages are served outside this app. -->
      <a href={status.url} target="_blank" rel="noopener" data-sveltekit-reload
        >{$t('public_view_page')}</a
      >
    {/if}
    {#if onPublishOlder && postsPublicly(status, 'older')}
      <button
        class="secondary-button small-button"
        type="button"
        disabled={busy}
        onclick={() => void publishOlder()}
        >{busy ? $t('public_working') : $t('public_older_mine')}</button
      >
    {/if}
    {#if error}<p class="form-error" role="alert">{error}</p>{/if}
  </div>
{/if}

<style>
  .public-notice {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.3rem 0.55rem;
    margin-bottom: 0.5rem;
    border: 1px solid color-mix(in srgb, var(--accent) 40%, var(--line));
    border-radius: var(--radius-md);
    padding: 0.5rem 0.75rem;
    color: var(--text);
    background: color-mix(in srgb, var(--accent-soft) 70%, var(--surface));
    font-size: 0.8rem;
    line-height: 1.4;
  }
  .members-only {
    border-color: var(--line);
    background: var(--surface-subtle);
  }
  .public-notice > :global(svg) {
    flex: none;
    color: var(--accent-text);
  }
  .members-only > :global(svg) {
    color: var(--text-muted);
  }
  p {
    flex: 1 1 0;
    min-width: 12rem;
    margin: 0;
  }
  a {
    color: var(--accent-text);
    font-weight: var(--weight-semibold);
  }
</style>
