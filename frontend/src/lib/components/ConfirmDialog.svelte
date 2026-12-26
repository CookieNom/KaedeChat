<script lang="ts">
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import { t } from '$lib/ui/locale';
  import { portal } from '$lib/ui/portal';
  import { onMount, type Snippet } from 'svelte';

  let {
    title,
    confirmLabel,
    danger = false,
    busy = false,
    disabled = false,
    error = '',
    onConfirm,
    onClose,
    children
  }: {
    title: string;
    confirmLabel: string;
    danger?: boolean;
    busy?: boolean;
    disabled?: boolean;
    error?: string;
    onConfirm: () => void;
    onClose: () => void;
    children: Snippet;
  } = $props();

  const id = $props.id();
  let dialog: HTMLDialogElement;
  onMount(() => {
    const previous = document.activeElement;
    dialog.showModal();
    return () => {
      // Removing an open dialog does not return focus on its own.
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus();
    };
  });
</script>

<!-- The portal keeps this form out of any settings form around it. -->
<dialog
  use:portal
  {@attach dismissOnBackdrop}
  bind:this={dialog}
  class="action-dialog"
  aria-labelledby={id}
  aria-busy={busy}
  onkeydown={(event) => event.stopPropagation()}
  oncancel={(event) => {
    if (event.target === dialog && busy) event.preventDefault();
  }}
  onclose={() => onClose()}
>
  <form
    onsubmit={(event) => {
      event.preventDefault();
      if (!busy && !disabled) onConfirm();
    }}
  >
    <h2 {id}>{title}</h2>
    {@render children()}
    {#if error}<p class="form-error" role="alert">{error}</p>{/if}
    <footer>
      <button class="secondary-button" type="button" disabled={busy} onclick={() => dialog.close()}
        >{$t('ui_cancel_19766ed6')}</button
      >
      <button class={danger ? 'danger-button' : 'primary-button'} disabled={busy || disabled}
        >{busy ? $t('public_working') : confirmLabel}</button
      >
    </footer>
  </form>
</dialog>

<style>
  dialog.action-dialog {
    max-height: calc(100dvh - 32px);
    overflow: auto;
  }
  h2 {
    font-size: 1.25rem;
    line-height: 1.3;
  }
  form > :global(p),
  form :global(li) {
    color: var(--text-soft);
    line-height: 1.5;
  }
  form :global(ul) {
    display: grid;
    gap: 0.4rem;
    margin: 0;
    padding-left: 1.2rem;
  }
  form > .form-error {
    color: var(--danger);
  }
  @media (max-width: 420px) {
    form {
      gap: 16px;
      padding: 18px;
    }
    footer button {
      flex: 1 0 auto;
      padding-inline: 0.75rem;
    }
  }
</style>
