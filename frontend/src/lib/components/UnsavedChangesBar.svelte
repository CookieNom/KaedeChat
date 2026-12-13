<script lang="ts">
  import { tick } from 'svelte';

  let {
    visible = false,
    attention = false,
    attentionNonce = 0,
    saving = false,
    disabled = false,
    canSave = true,
    invalidReason = '',
    error = '',
    message = 'You have unsaved changes.',
    attentionMessage = 'Save or discard your changes before leaving.',
    saveLabel = 'Save changes',
    savingLabel = 'Saving…',
    discardLabel = 'Discard',
    placement = 'floating',
    onSave,
    onDiscard
  }: {
    visible?: boolean;
    attention?: boolean;
    attentionNonce?: number;
    saving?: boolean;
    disabled?: boolean;
    canSave?: boolean;
    invalidReason?: string;
    error?: string;
    message?: string;
    attentionMessage?: string;
    saveLabel?: string;
    savingLabel?: string;
    discardLabel?: string;
    placement?: 'floating' | 'sticky' | 'corner';
    onSave: () => Promise<void> | void;
    onDiscard: () => void;
  } = $props();

  let barElement = $state<HTMLElement | null>(null);
  let discardButton = $state<HTMLButtonElement | null>(null);
  let shaking = $state(false);
  let lastAttentionNonce = 0;

  $effect(() => {
    const bar = barElement;
    if (!bar || placement !== 'corner') return;
    const content = bar.parentElement;
    const scroller = bar.closest('dialog') ?? window;
    const revealFocusedControl = () => {
      const control = document.activeElement;
      if (!control || !content?.contains(control) || bar.contains(control)) return;
      const field = control.getBoundingClientRect();
      const panel = bar.getBoundingClientRect();
      if (field.right > panel.left && field.bottom > panel.top && field.top < panel.bottom) {
        scroller.scrollBy({ top: field.bottom - panel.top + 12, behavior: 'instant' });
      }
    };
    const observer = new ResizeObserver(revealFocusedControl);
    observer.observe(bar);
    content?.addEventListener('focusin', revealFocusedControl);
    return () => {
      observer.disconnect();
      content?.removeEventListener('focusin', revealFocusedControl);
    };
  });

  $effect(() => {
    const nonce = attentionNonce;
    if (!visible || !attention || nonce <= lastAttentionNonce) return;
    lastAttentionNonce = nonce;
    shaking = false;
    void tick().then(() => {
      shaking = true;
      if (placement !== 'corner') {
        barElement?.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' });
      }
      discardButton?.focus({ preventScroll: true });
    });
    const timer = setTimeout(() => {
      shaking = false;
    }, 450);
    return () => clearTimeout(timer);
  });

  function handleDiscard() {
    if (saving || disabled) return;
    onDiscard();
  }

  function handleSave() {
    if (saving || disabled || !canSave) return;
    void onSave();
  }
</script>

{#if visible}
  <div
    bind:this={barElement}
    class="unsaved-bar"
    class:corner={placement === 'corner'}
    class:floating={placement === 'floating'}
    class:sticky={placement === 'sticky'}
    class:attention
    class:shaking
    role={attention || error ? 'alert' : 'status'}
    aria-live={attention || error ? 'assertive' : 'polite'}
    data-unsaved-bar
  >
    <div
      class="unsaved-copy"
      class:visually-hidden={placement === 'corner' &&
        !attention &&
        !error &&
        (canSave || !invalidReason)}
    >
      <strong>{attention ? attentionMessage : message}</strong>
      {#if !canSave && invalidReason}
        <p class="unsaved-hint">{invalidReason}</p>
      {:else if error}
        <p class="unsaved-error">{error}</p>
      {/if}
    </div>
    <div class="unsaved-actions">
      <button
        bind:this={discardButton}
        type="button"
        class="unsaved-discard"
        class:attention-discard={attention}
        disabled={saving || disabled}
        onclick={handleDiscard}
      >
        {discardLabel}
      </button>
      <button
        type="button"
        class="unsaved-save"
        disabled={saving || disabled || !canSave}
        title={!canSave && invalidReason ? invalidReason : undefined}
        onclick={handleSave}
      >
        {saving ? savingLabel : saveLabel}
      </button>
    </div>
  </div>
{/if}

<style>
  .unsaved-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.9rem;
    border: 1px solid var(--line);
    background: color-mix(in srgb, var(--surface-raised) 96%, transparent);
    backdrop-filter: blur(14px);
    color: var(--text);
  }

  .unsaved-bar.floating {
    position: sticky;
    z-index: 40;
    bottom: 1rem;
    margin-top: 1rem;
    border-radius: 14px;
    padding: 0.8rem 1rem;
    box-shadow: var(--shadow-lg);
  }

  .unsaved-bar.sticky {
    position: sticky;
    z-index: 4;
    bottom: 0;
    border-width: 1px 0 0;
    border-radius: 0;
    padding: 0.85rem 1.1rem;
    box-shadow: 0 -10px 28px rgb(0 0 0 / 16%);
  }

  .unsaved-bar.corner {
    position: fixed;
    z-index: 40;
    right: max(clamp(12px, 2vw, 24px), env(safe-area-inset-right));
    bottom: max(clamp(12px, 2vw, 24px), env(safe-area-inset-bottom));
    width: fit-content;
    max-width: min(23rem, calc(100vw - 24px));
    flex-direction: column;
    align-items: flex-end;
    gap: 0;
    border-radius: 14px;
    padding: 5px;
    box-shadow: 0 4px 20px rgb(0 0 0 / 16%);
  }

  .corner .unsaved-copy:not(.visually-hidden) {
    align-self: stretch;
    padding: 0.45rem 0.65rem 0.7rem;
    overflow-wrap: anywhere;
  }

  .corner .unsaved-actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 4px;
  }

  .corner .unsaved-actions button {
    width: auto;
    padding-inline: 0.8rem;
  }

  .corner .unsaved-discard:not(.attention-discard) {
    border-color: transparent;
    background: transparent;
    color: var(--text-soft);
  }

  .corner .unsaved-discard:not(.attention-discard):hover:not(:disabled) {
    background: var(--surface-hover);
    color: var(--text);
  }

  .unsaved-bar.attention {
    border-color: color-mix(in srgb, var(--danger) 65%, var(--line));
    background: color-mix(in srgb, var(--danger-soft) 24%, var(--surface-raised));
  }

  .unsaved-bar.shaking {
    animation: unsaved-shake 0.36s cubic-bezier(0.36, 0.07, 0.19, 0.97) both;
  }

  .unsaved-copy {
    display: grid;
    min-width: 0;
    gap: 0.2rem;
  }

  .unsaved-copy strong {
    font-size: 0.84rem;
    font-weight: 700;
    line-height: 1.35;
  }

  .unsaved-bar.attention .unsaved-copy strong {
    color: var(--danger);
  }

  .unsaved-error,
  .unsaved-hint {
    margin: 0;
    font-size: 0.74rem;
    line-height: 1.35;
  }

  .unsaved-error {
    color: var(--danger);
  }

  .unsaved-hint {
    color: var(--text-muted);
  }

  .unsaved-actions {
    display: flex;
    flex: 0 0 auto;
    align-items: center;
    gap: 0.55rem;
  }

  .unsaved-discard,
  .unsaved-save {
    display: inline-flex;
    min-height: 38px;
    align-items: center;
    justify-content: center;
    border-radius: 9px;
    padding: 0.48rem 0.95rem;
    font: inherit;
    font-size: 0.8rem;
    font-weight: 700;
    cursor: pointer;
    white-space: nowrap;
    transition:
      background-color 0.14s ease,
      border-color 0.14s ease,
      color 0.14s ease,
      opacity 0.14s ease;
  }

  .unsaved-discard {
    border: 1px solid var(--line);
    color: var(--text);
    background: var(--surface-subtle);
  }

  .unsaved-discard:hover:not(:disabled) {
    background: var(--surface-hover);
  }

  .unsaved-discard.attention-discard {
    border-color: color-mix(in srgb, var(--danger) 55%, var(--line));
    color: var(--danger);
    background: color-mix(in srgb, var(--danger-soft) 55%, var(--surface-raised));
  }

  .unsaved-discard.attention-discard:hover:not(:disabled) {
    border-color: var(--danger);
    color: var(--on-danger);
    background: var(--danger);
  }

  .unsaved-save {
    border: 1px solid transparent;
    color: var(--on-accent);
    background: var(--accent);
  }

  .unsaved-save:hover:not(:disabled) {
    background: var(--accent-hover);
  }

  .unsaved-discard:disabled,
  .unsaved-save:disabled {
    cursor: not-allowed;
    opacity: 0.55;
  }

  @keyframes unsaved-shake {
    15%,
    85% {
      transform: translateX(-3px);
    }

    30%,
    70% {
      transform: translateX(4px);
    }

    45%,
    60% {
      transform: translateX(-4px);
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .unsaved-bar.shaking {
      animation: none;
    }
  }

  @media (max-width: 640px) {
    .unsaved-bar {
      flex-direction: column;
      align-items: stretch;
      gap: 0.7rem;
    }

    .unsaved-bar.floating {
      bottom: 0.65rem;
      padding: 0.75rem 0.85rem;
    }

    .unsaved-actions {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }

    .unsaved-discard,
    .unsaved-save {
      min-height: 42px;
      width: 100%;
    }
  }
</style>
