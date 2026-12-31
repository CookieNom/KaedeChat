<script lang="ts">
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import { t } from '$lib/ui/locale';
  import { portal } from '$lib/ui/portal';
  import { onMount } from 'svelte';

  export type ActionDialogResult =
    | { confirmed: false }
    | { confirmed: true; value: string; checked: boolean };

  let {
    kind = 'confirm',
    title,
    message = '',
    confirmLabel,
    cancelLabel,
    danger = false,
    wide = false,
    inputLabel = '',
    inputPlaceholder = '',
    inputDefault = '',
    inputMaxLength,
    inputRequired = false,
    inputTrim = true,
    disableIfUnchanged = false,
    validate,
    checkboxLabel = '',
    checkboxDefault = false,
    onSubmit,
    onResolve
  }: {
    kind?: 'confirm' | 'alert' | 'prompt';
    title: string;
    message?: string;
    confirmLabel?: string;
    cancelLabel?: string;
    danger?: boolean;
    wide?: boolean;
    inputLabel?: string;
    inputPlaceholder?: string;
    inputDefault?: string;
    inputMaxLength?: number;
    inputRequired?: boolean;
    inputTrim?: boolean;
    disableIfUnchanged?: boolean;
    validate?: (value: string) => string | null;
    checkboxLabel?: string;
    checkboxDefault?: boolean;
    onSubmit?: (value: string, checked: boolean) => Promise<void> | void;
    onResolve: (result: ActionDialogResult) => void;
  } = $props();

  const uid = $props.id();
  const titleId = `${uid}-title`;
  const descriptionId = `${uid}-description`;
  const inputId = `${uid}-input`;
  const inputErrorId = `${uid}-input-error`;
  const checkboxId = `${uid}-checkbox`;

  const getInitialInput = () => inputDefault;
  const getInitialChecked = () => checkboxDefault;

  let dialog: HTMLDialogElement;
  let inputEl = $state<HTMLInputElement>();
  let confirmBtn = $state<HTMLButtonElement>();
  let cancelBtn = $state<HTMLButtonElement>();

  let value = $state(getInitialInput());
  let checked = $state(getInitialChecked());
  let busy = $state(false);
  let error = $state('');
  let settled = false;

  const trimmed = $derived(inputTrim ? value.trim() : value);
  const initialNormalized = $derived(inputTrim ? inputDefault.trim() : inputDefault);
  const paragraphs = $derived(
    message
      .split(/\n{2,}/)
      .map((part) => part.trim())
      .filter(Boolean)
  );
  const isWide = $derived(wide || message.length > 280);
  const hasInput = $derived(kind === 'prompt' || Boolean(inputLabel));
  const validationMessage = $derived.by(() => {
    if (!hasInput) return null;
    if (inputRequired && !trimmed) return null;
    if (inputMaxLength !== undefined && trimmed.length > inputMaxLength) {
      return `Must be at most ${inputMaxLength} characters.`;
    }
    return validate ? validate(trimmed) : null;
  });
  const submitDisabled = $derived(
    busy ||
      (hasInput && inputRequired && !trimmed) ||
      (hasInput && disableIfUnchanged && trimmed === initialNormalized) ||
      Boolean(validationMessage)
  );
  const resolvedConfirmLabel = $derived(confirmLabel ?? (kind === 'alert' ? 'OK' : 'Confirm'));
  const resolvedCancelLabel = $derived(cancelLabel ?? $t('ui_cancel_19766ed6'));

  function settle(result: ActionDialogResult) {
    if (settled) return;
    settled = true;
    if (dialog?.open) dialog.close();
    onResolve(result);
  }

  function closeWithCancel() {
    if (busy || settled) return;
    settle({ confirmed: false });
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy || settled) return;
    if (kind === 'alert') {
      settle({ confirmed: true, value: '', checked: false });
      return;
    }
    if (submitDisabled) return;
    const finalValue = hasInput ? trimmed : '';
    if (onSubmit) {
      busy = true;
      error = '';
      try {
        await onSubmit(finalValue, checked);
        settle({ confirmed: true, value: finalValue, checked });
      } catch (caught) {
        busy = false;
        error =
          caught instanceof Error && caught.message
            ? caught.message
            : 'Action failed. Please try again.';
      }
      return;
    }
    // Disable before closing so rapid clicks cannot submit twice.
    busy = true;
    settle({ confirmed: true, value: finalValue, checked });
  }

  onMount(() => {
    const previous = document.activeElement;
    dialog.showModal();
    if (hasInput && inputEl) {
      inputEl.focus();
      inputEl.select();
    } else if (kind === 'confirm' && danger && cancelBtn) {
      cancelBtn.focus();
    } else if (confirmBtn) {
      confirmBtn.focus();
    }
    return () => {
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus();
    };
  });
</script>

<dialog
  use:portal
  {@attach dismissOnBackdrop}
  bind:this={dialog}
  class="action-dialog kaede-action-dialog"
  class:wide={isWide}
  aria-labelledby={titleId}
  aria-describedby={paragraphs.length ? descriptionId : undefined}
  aria-busy={busy}
  onkeydown={(event) => event.stopPropagation()}
  oncancel={(event) => {
    if (event.target === dialog && busy) {
      event.preventDefault();
      return;
    }
    if (event.target === dialog) {
      event.preventDefault();
      closeWithCancel();
    }
  }}
  onclose={() => {
    if (!settled) settle({ confirmed: false });
  }}
>
  <form onsubmit={(event) => void submit(event)}>
    <h2 id={titleId}>{title}</h2>

    <div class="dialog-body">
      {#if paragraphs.length}
        <div id={descriptionId} class="dialog-copy">
          {#each paragraphs as paragraph, index (index)}
            <p>
              {#each paragraph.split('\n') as line, lineIndex (lineIndex)}{#if lineIndex > 0}<br
                  />{/if}{line}{/each}
            </p>
          {/each}
        </div>
      {/if}

      {#if hasInput}
        <div class="dialog-field">
          <div class="dialog-field-label">
            <label for={inputId}>{inputLabel}</label>
            {#if inputMaxLength !== undefined}
              <span class="dialog-counter" class:over={trimmed.length > inputMaxLength}>
                {trimmed.length}/{inputMaxLength}
              </span>
            {/if}
          </div>
          <input
            bind:this={inputEl}
            id={inputId}
            type="text"
            bind:value
            placeholder={inputPlaceholder}
            maxlength={inputMaxLength}
            disabled={busy}
            aria-invalid={Boolean(validationMessage)}
            aria-describedby={validationMessage ? inputErrorId : undefined}
          />
          {#if validationMessage}
            <p id={inputErrorId} class="dialog-validation" role="alert">{validationMessage}</p>
          {/if}
        </div>
      {/if}

      {#if checkboxLabel}
        <label class="dialog-checkbox" for={checkboxId}>
          <input id={checkboxId} type="checkbox" bind:checked disabled={busy} />
          <span>{checkboxLabel}</span>
        </label>
      {/if}

      {#if error}
        <p class="form-error dialog-error" role="alert">{error}</p>
      {/if}
    </div>

    <footer>
      {#if kind !== 'alert'}
        <button
          bind:this={cancelBtn}
          class="secondary-button dialog-button"
          type="button"
          disabled={busy}
          onclick={closeWithCancel}
        >
          {resolvedCancelLabel}
        </button>
      {/if}
      <button
        bind:this={confirmBtn}
        class={danger ? 'danger-button dialog-button' : 'primary-button dialog-button'}
        type="submit"
        disabled={submitDisabled}
      >
        {busy && onSubmit ? $t('public_working') : resolvedConfirmLabel}
      </button>
    </footer>
  </form>
</dialog>

<style>
  dialog.kaede-action-dialog {
    max-height: calc(100dvh - 32px);
    overflow: hidden;
  }

  dialog.kaede-action-dialog.wide {
    width: min(540px, calc(100vw - 32px));
  }

  form {
    display: grid;
    grid-template-rows: auto minmax(0, 1fr) auto;
    gap: 16px;
    max-height: calc(100dvh - 34px);
    padding: 24px;
  }

  h2 {
    margin: 0;
    font-size: 1.2rem;
    line-height: 1.3;
    color: var(--text);
  }

  .dialog-body {
    display: grid;
    gap: 14px;
    min-height: 0;
    overflow-y: auto;
    padding-right: 2px;
  }

  .dialog-copy {
    display: grid;
    gap: 12px;
  }

  .dialog-copy p {
    margin: 0;
    color: var(--text-soft);
    font-size: 0.94rem;
    line-height: 1.55;
    overflow-wrap: anywhere;
  }

  .dialog-field {
    display: grid;
    gap: 8px;
  }

  .dialog-field-label {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }

  .dialog-field-label label {
    color: var(--text);
    font-size: 0.9rem;
    font-weight: 600;
  }

  .dialog-counter {
    color: var(--text-muted);
    font-size: 0.8rem;
    font-variant-numeric: tabular-nums;
  }

  .dialog-counter.over {
    color: var(--danger);
  }

  .dialog-field input[type='text'] {
    width: 100%;
    min-height: 44px;
    padding: 10px 12px;
    border: 1px solid var(--line);
    border-radius: 10px;
    background: var(--surface);
    color: var(--text);
    font: inherit;
    box-sizing: border-box;
  }

  .dialog-field input[type='text']:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }

  .dialog-field input[type='text']:disabled {
    opacity: 0.6;
  }

  .dialog-checkbox {
    display: flex;
    align-items: flex-start;
    gap: 10px;
    padding: 10px 12px;
    border: 1px solid var(--line);
    border-radius: 10px;
    background: var(--surface);
    color: var(--text-soft);
    font-size: 0.9rem;
    line-height: 1.45;
    cursor: pointer;
  }

  .dialog-checkbox input[type='checkbox'] {
    width: 18px;
    height: 18px;
    margin: 2px 0 0;
    flex-shrink: 0;
    accent-color: var(--accent);
  }

  .dialog-validation,
  .dialog-error {
    margin: 0;
    color: var(--danger);
    font-size: 0.875rem;
    line-height: 1.4;
  }

  footer {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 10px;
    padding-top: 4px;
  }

  .dialog-button {
    min-height: 42px;
    padding-inline: 16px;
  }

  @media (max-width: 480px) {
    dialog.kaede-action-dialog,
    dialog.kaede-action-dialog.wide {
      width: calc(100vw - 24px);
      max-height: calc(100dvh - 24px);
      border-radius: 16px;
    }

    form {
      gap: 14px;
      max-height: calc(100dvh - 26px);
      padding: 18px;
    }

    .dialog-button {
      flex: 1 1 0;
      min-height: 44px;
      padding-inline: 12px;
    }
  }
</style>
