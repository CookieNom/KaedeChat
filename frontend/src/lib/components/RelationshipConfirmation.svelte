<script lang="ts">
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import type { UserSummary } from '$lib/chat/types';
  import { userDisplayName, userPublicHandle } from '$lib/chat/users';
  import { t } from '$lib/ui/locale';
  import { onMount } from 'svelte';

  let {
    user,
    action,
    onClose
  }: {
    user: UserSummary;
    action: 'block' | 'remove';
    onClose: (confirmed: boolean) => void;
  } = $props();

  let dialog: HTMLDialogElement;
  const name = $derived(userDisplayName(user));
  const handle = $derived(userPublicHandle(user));
  onMount(() => dialog.showModal());
</script>

<dialog
  {@attach dismissOnBackdrop}
  bind:this={dialog}
  class="action-dialog"
  aria-labelledby="relationship-question"
  aria-describedby={action === 'block' ? 'block-help' : undefined}
  onkeydown={(event) => event.stopPropagation()}
  onclose={() => onClose(dialog.returnValue === 'confirm')}
>
  <form method="dialog">
    <div>
      <h2 id="relationship-question">
        {action === 'block'
          ? $t('profile_confirm_block', { name })
          : $t('profile_confirm_remove_friend', { name })}
      </h2>
      {#if handle}<p class="handle">@{handle.replace(/^@/, '')}</p>{/if}
    </div>
    {#if action === 'block'}
      <p id="block-help">{$t('profile_block_help')}</p>
    {/if}
    <footer>
      <button class="secondary-button" value="cancel">{$t('ui_cancel_19766ed6')}</button>
      <button class="danger-button" value="confirm">
        {action === 'block' ? $t('profile_block') : $t('profile_remove_friend')}
      </button>
    </footer>
  </form>
</dialog>

<style>
  dialog.action-dialog {
    overflow: auto;
  }
  h2 {
    font-size: 1.25rem;
    line-height: 1.3;
  }
  .handle {
    margin-top: 0.35rem;
    color: var(--text-muted);
    font-size: 0.9rem;
  }
  @media (max-width: 420px) {
    .action-dialog form {
      padding: 18px;
      gap: 16px;
    }
    footer button {
      flex: 1 0 auto;
      padding-inline: 0.75rem;
    }
  }
</style>
