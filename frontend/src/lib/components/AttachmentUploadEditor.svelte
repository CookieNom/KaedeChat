<script lang="ts">
  import UploadProgress from './UploadProgress.svelte';
  import { t } from '$lib/ui/locale';

  import { onMount } from 'svelte';
  import { displayAttachmentFilename, formatAttachmentSize } from '$lib/media/local-preview';
  import { isAttachmentSpoiler } from '$lib/media/spoilers';
  import type { PendingUpload } from '$lib/media/uploads';
  import FilePreview from './FilePreview.svelte';
  import Icon from './Icon.svelte';

  let {
    upload,
    onSpoiler,
    onRemove,
    onClose,
    disabled = false
  }: {
    upload: PendingUpload;
    onSpoiler?: (key: string, spoiler: boolean) => void;
    onRemove?: () => void;
    onClose: () => void;
    disabled?: boolean;
  } = $props();

  let dialog: HTMLDialogElement;
  let closed = false;

  const spoiler = $derived(isAttachmentSpoiler(upload.file.name));
  const cleanName = $derived(displayAttachmentFilename(upload.file.name));

  function finishClose() {
    if (closed) return;
    closed = true;
    onClose();
  }

  function requestClose() {
    if (dialog?.open) {
      dialog.close();
    }
    finishClose();
  }

  onMount(() => {
    dialog.showModal();
  });
</script>

<svelte:window
  onkeydown={(event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      requestClose();
    }
  }}
/>

<dialog
  bind:this={dialog}
  class="attachment-editor-dialog"
  aria-labelledby="attachment-editor-title"
  onclose={finishClose}
  onclick={(event) => {
    event.stopPropagation();
    if (event.target === dialog) requestClose();
  }}
  onkeydown={(event) => {
    if (event.key !== 'Escape') event.stopPropagation();
  }}
>
  <div class="editor-panel">
    <header class="editor-header">
      <div class="attachment-editor-heading">
        <h2 id="attachment-editor-title">{$t('ui_modify_attachment')}</h2>
        <small>{formatAttachmentSize(upload.file.size)}</small>
      </div>
      <button
        type="button"
        class="editor-close"
        aria-label={$t('ui_close_7d9eb7ac')}
        title={$t('ui_close_7d9eb7ac')}
        onclick={requestClose}
      >
        <Icon name="x" size={18} />
      </button>
    </header>

    <div class="editor-preview">
      <div class="editor-preview-visual" class:spoiler>
        <FilePreview file={upload.file} />
      </div>
      {#if spoiler}
        <span class="editor-spoiler-badge">{$t('ui_spoiler_de665a83')}</span>
      {/if}
    </div>

    <div class="editor-filename" title={upload.file.name}>
      <strong>{cleanName}</strong>
    </div>

    {#if onSpoiler}
      <label class="editor-spoiler-toggle" class:disabled={disabled || Boolean(upload.updating)}>
        <input
          type="checkbox"
          checked={spoiler}
          disabled={disabled || Boolean(upload.updating)}
          onchange={(event) => {
            if (disabled || upload.updating) return;
            onSpoiler(upload.key, event.currentTarget.checked);
          }}
        />
        <span class="toggle-copy">
          <strong>{$t('ui_mark_as_spoiler_a954e083')}</strong>
          <small>{$t('ui_spoiler_attachment_hint')}</small>
        </span>
      </label>
    {/if}

    {#if upload.status === 'uploading'}
      <UploadProgress label={cleanName} progress={upload.progress} updating={upload.updating} />
    {/if}
    {#if upload.error}
      <p class="editor-error" role="alert">{upload.error}</p>
    {/if}

    <footer class="editor-footer">
      {#if onRemove}
        <button
          type="button"
          class="editor-remove"
          aria-label={$t('ui_remove_attachment_595b066a')}
          {disabled}
          onclick={() => {
            if (disabled) return;
            onRemove();
          }}
        >
          <Icon name="trash" size={15} />
          <span>{$t('ui_remove_c3812fc4')}</span>
        </button>
      {/if}
      <button type="button" class="editor-done" onclick={requestClose}>
        {$t('ui_done_11a6767d')}
      </button>
    </footer>
  </div>
</dialog>

<style>
  .attachment-editor-dialog {
    position: fixed;
    inset: 0;
    width: min(460px, calc(100vw - 24px));
    max-width: calc(100vw - 24px);
    max-height: calc(100dvh - 24px);
    overflow: auto;
    margin: auto;
    padding: 0;
    border: 1px solid var(--line-strong, var(--line));
    border-radius: 14px;
    background: var(--surface-raised);
    color: var(--text);
    box-shadow: 0 24px 56px rgb(0 0 0 / 48%);
  }

  .attachment-editor-dialog::backdrop {
    background: rgb(0 0 0 / 72%);
  }

  .editor-panel {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0.9rem;
    padding: 1.1rem 1.2rem;
  }

  .editor-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 0.75rem;
  }

  .attachment-editor-heading {
    display: grid;
    gap: 0.15rem;
    min-width: 0;
  }

  .attachment-editor-heading h2 {
    margin: 0;
    font-size: 1rem;
    font-weight: 750;
    line-height: 1.25;
  }

  .attachment-editor-heading small {
    color: var(--text-muted);
    font-size: 0.72rem;
  }

  .editor-close {
    display: grid;
    flex: 0 0 auto;
    width: 34px;
    height: 34px;
    place-items: center;
    padding: 0;
    border: 0;
    border-radius: 8px;
    color: var(--text-muted);
    background: transparent;
    cursor: pointer;
  }

  .editor-close:hover,
  .editor-close:focus-visible {
    color: var(--text);
    background: var(--surface-hover);
  }

  .editor-preview,
  .editor-preview-visual {
    grid-template: minmax(0, 1fr) / minmax(0, 1fr);
  }

  .editor-preview {
    position: relative;
    display: grid;
    height: min(230px, 42vh);
    place-items: center;
    overflow: hidden;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 0.6rem;
    background: color-mix(in srgb, var(--bg) 68%, var(--surface));
  }

  .editor-preview-visual {
    display: grid;
    width: 100%;
    height: 100%;
    place-items: center;
    min-width: 0;
    min-height: 0;
    transition: filter 120ms ease;
  }

  .editor-preview-visual.spoiler {
    filter: blur(18px) brightness(0.72);
    transform: scale(1.06);
  }

  .editor-spoiler-badge {
    position: absolute;
    border: 1px solid color-mix(in srgb, white 18%, transparent);
    border-radius: 999px;
    padding: 0.25rem 0.7rem;
    color: #fff;
    background: rgb(0 0 0 / 74%);
    font-size: 0.68rem;
    font-weight: 800;
    letter-spacing: 0.08em;
    pointer-events: none;
  }

  .editor-filename {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    border: 1px solid var(--line);
    border-radius: 9px;
    padding: 0.55rem 0.75rem;
    background: var(--surface-subtle);
  }

  .editor-filename strong {
    min-width: 0;
    overflow: hidden;
    font-size: 0.8rem;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .editor-spoiler-toggle {
    display: flex;
    align-items: flex-start;
    gap: 0.65rem;
    margin: 0;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 0.68rem 0.8rem;
    background: var(--surface-subtle);
    cursor: pointer;
  }

  .editor-spoiler-toggle.disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }

  .editor-spoiler-toggle input {
    width: 17px;
    height: 17px;
    margin: 0.12rem 0 0;
    flex: 0 0 auto;
    accent-color: var(--accent);
  }

  .toggle-copy {
    display: grid;
    gap: 0.14rem;
    min-width: 0;
  }

  .toggle-copy strong {
    font-size: 0.8rem;
    font-weight: 650;
  }

  .toggle-copy small {
    color: var(--text-muted);
    font-size: 0.71rem;
    line-height: 1.35;
  }

  .editor-error {
    overflow-wrap: anywhere;
    margin: 0;
    border: 1px solid color-mix(in srgb, var(--danger) 42%, var(--line));
    border-radius: 8px;
    padding: 0.55rem 0.7rem;
    color: var(--danger);
    background: var(--danger-soft);
    font-size: 0.76rem;
  }

  .editor-footer {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: flex-end;
    gap: 0.55rem;
    padding-top: 0.15rem;
  }

  .editor-remove {
    display: inline-flex;
    align-items: center;
    gap: 0.38rem;
    margin-right: auto;
    min-height: 36px;
    padding: 0.45rem 0.75rem;
    border: 1px solid color-mix(in srgb, var(--danger) 35%, var(--line));
    border-radius: 8px;
    color: var(--danger);
    background: transparent;
    font-size: 0.76rem;
    font-weight: 650;
    cursor: pointer;
  }

  .editor-remove:hover:not(:disabled),
  .editor-remove:focus-visible {
    background: var(--danger-soft);
  }

  .editor-remove:disabled {
    opacity: 0.45;
    cursor: not-allowed;
  }

  .editor-done {
    min-height: 36px;
    padding: 0.45rem 1.05rem;
    border: 0;
    border-radius: 8px;
    color: var(--on-accent);
    background: var(--accent);
    font-size: 0.78rem;
    font-weight: 700;
    cursor: pointer;
  }

  .editor-done:hover {
    background: var(--accent-hover);
  }
</style>
