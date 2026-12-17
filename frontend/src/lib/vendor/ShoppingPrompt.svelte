<script lang="ts">
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import type { ShoppingMode } from './links';
  import ShoppingOptions from './ShoppingOptions.svelte';
  import { shopping } from './shopping.svelte';

  let { domain }: { domain: string } = $props();
  let dialog: HTMLDialogElement;
  let mode = $state<ShoppingMode>('disabled');
  $effect(() => {
    if (shopping.state.prompt) {
      mode = 'disabled';
      dialog?.showModal();
    } else dialog?.close();
  });
</script>

<dialog
  {@attach dismissOnBackdrop}
  bind:this={dialog}
  aria-label="Support Kaede through shopping links"
  oncancel={(event) => {
    if (shopping.busy) event.preventDefault();
    else shopping.state.prompt = false;
  }}
>
  <ShoppingOptions {mode} disabled={shopping.busy} onchange={(value) => (mode = value)} />
  <a
    href={'https://' + domain + '/privacy#shopping-links'}
    target="_blank"
    rel="noopener noreferrer">Read the privacy policy</a
  >
  {#if shopping.error}<p role="alert">{shopping.error}</p>{/if}
  <div class="choices">
    <button
      type="button"
      class="secondary-button"
      disabled={shopping.busy}
      onclick={() => (shopping.state.prompt = false)}>Not now</button
    >
    <button
      type="button"
      class="primary-button"
      disabled={shopping.busy}
      onclick={() => shopping.choose(mode)}>{shopping.busy ? 'Saving…' : 'Save choice'}</button
    >
  </div>
</dialog>

<style>
  dialog {
    margin: auto;
    box-sizing: border-box;
    width: min(32rem, calc(100vw - 1.5rem));
    padding: clamp(1rem, 4vw, 1.5rem);
    border: 1px solid var(--line);
    border-radius: var(--radius-lg);
    background: var(--surface);
    color: var(--text);
    box-shadow: var(--shadow-lg);
  }
  dialog::backdrop {
    background: rgb(0 0 0 / 55%);
  }
  a {
    display: inline-block;
    margin-top: var(--space-sm);
    text-decoration: underline;
    font-size: var(--text-sm);
  }
  p {
    color: var(--danger);
  }
  .choices {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: var(--space-xs);
    margin-top: var(--space-md);
  }
  button {
    min-height: 44px;
  }
</style>
