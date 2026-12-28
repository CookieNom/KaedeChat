<script lang="ts">
  import { untrack } from 'svelte';
  import { ApiError, userErrorMessage } from '$lib/api/client';
  import {
    confirmPublicForum,
    postsPublicly,
    PUBLIC_ALIAS_MAX_LENGTH,
    type PublicPosting
  } from '$lib/chat/public-forums.svelte';
  import { t } from '$lib/ui/locale';
  import ConfirmDialog from './ConfirmDialog.svelte';

  let { posting }: { posting: PublicPosting } = $props();

  const request = untrack(() => posting.pending!);
  const older = request.kind === 'older';
  let status = $state.raw(request.status);
  let alias = $state(request.status.alias ?? '');
  let busy = $state(false);
  let error = $state('');

  async function confirm() {
    if (busy) return;
    busy = true;
    error = '';
    try {
      const saved = await confirmPublicForum(request.channelRef, status, alias);
      if (posting.pending === request) posting.settle(saved);
    } catch (caught) {
      if (posting.pending !== request) return;
      if (
        caught instanceof ApiError &&
        ['PUBLIC_FORUM_CHANGED', 'PUBLIC_FORUM_UNAVAILABLE'].includes(caught.code)
      ) {
        try {
          const latest = await posting.load(request.channelRef, true);
          if (posting.pending !== request) return;
          if (!postsPublicly(latest, request.kind)) {
            posting.settle(latest);
            return;
          }
          status = latest;
          error = $t('public_forum_changed');
          return;
        } catch {
          // The original message still explains that nothing was posted.
        }
      }
      error = userErrorMessage(caught, $t('public_forum_confirm_failed'));
    } finally {
      busy = false;
    }
  }
</script>

<ConfirmDialog
  title={$t(older ? 'public_older_mine_title' : 'public_forum_confirm_title')}
  confirmLabel={$t(older ? 'public_older_mine_confirm' : 'public_forum_confirm_action')}
  {busy}
  {error}
  onConfirm={() => void confirm()}
  onClose={() => {
    if (posting.pending === request) posting.settle(null);
  }}
>
  {#if older}
    <p>{$t('public_older_mine_body', { count: status.older_posts })}</p>
    <p>{$t('public_older_mine_new')}</p>
  {:else}
    <p>{$t('public_forum_confirm_body')}</p>
  {/if}
  <ul>
    <li>{status.indexable ? $t('public_forum_indexed') : $t('public_forum_not_indexed')}</li>
    <li>{status.shopping ? $t('public_forum_shopping') : $t('public_forum_no_shopping')}</li>
  </ul>
  <label class="form-field">
    <span>{$t('public_forum_name')}</span>
    <input
      bind:value={alias}
      maxlength={PUBLIC_ALIAS_MAX_LENGTH}
      autocomplete="off"
      placeholder={status.display_name}
      disabled={busy}
    />
    <small>{$t('public_forum_name_helper', { name: status.display_name })}</small>
  </label>
  <p>{$t('public_forum_confirm_withdraw')}</p>
</ConfirmDialog>
