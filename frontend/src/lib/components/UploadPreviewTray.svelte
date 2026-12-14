<script lang="ts">
  import { t } from '$lib/ui/locale';

  import {
    displayAttachmentFilename,
    formatAttachmentSize,
    previewableMediaKind
  } from '$lib/media/local-preview';
  import { isAttachmentSpoiler } from '$lib/media/spoilers';
  import type { PendingUpload } from '$lib/media/uploads';
  import AttachmentUploadEditor from './AttachmentUploadEditor.svelte';
  import FilePreview from './FilePreview.svelte';
  import Icon from './Icon.svelte';
  import MediaViewer from './MediaViewer.svelte';

  let {
    uploads,
    onRemove,
    onSpoiler,
    disabled = false
  }: {
    uploads: PendingUpload[];
    onRemove: (key: string) => void;
    onSpoiler?: (key: string, spoiler: boolean) => void;
    disabled?: boolean;
  } = $props();

  let editing = $state<string | null>(null);
  let previewing = $state<string | null>(null);
  const selected = $derived(uploads.find((item) => item.key === editing));
  const previewUpload = $derived(uploads.find((item) => item.key === previewing));
</script>

<div class="upload-preview-tray" aria-label={$t('ui_message_attachments_724df319')}>
  {#each uploads as upload (upload.key)}
    {@const spoiler = isAttachmentSpoiler(upload.file.name)}
    {@const cleanName = displayAttachmentFilename(upload.file.name)}
    {@const previewable = previewableMediaKind(upload.file) !== null}
    <article
      class="upload-preview-card"
      class:failed={upload.status === 'failed'}
      class:uploading={upload.status === 'uploading'}
    >
      <div class="upload-preview-actions" role="group" aria-label={cleanName}>
        {#if onSpoiler}
          <button
            type="button"
            class="upload-preview-action"
            class:active={spoiler}
            disabled={disabled || Boolean(upload.updating)}
            aria-pressed={spoiler}
            aria-label={`${$t('ui_mark_as_spoiler_a954e083')}: ${cleanName}`}
            title={spoiler
              ? $t('ui_remove_value0_3028bf7d', { value0: $t('ui_spoiler_de665a83') })
              : $t('ui_mark_as_spoiler_a954e083')}
            onclick={() => {
              if (disabled || upload.updating) return;
              onSpoiler(upload.key, !spoiler);
            }}
          >
            <Icon name={spoiler ? 'eye-off' : 'eye'} size={16} />
          </button>
        {/if}
        <button
          type="button"
          class="upload-preview-action"
          disabled={disabled || Boolean(upload.updating)}
          aria-label={`Edit attachment ${upload.file.name}`}
          title={$t('ui_modify_attachment')}
          onclick={() => {
            if (disabled || upload.updating) return;
            previewing = null;
            editing = upload.key;
          }}
        >
          <Icon name="edit" size={15} />
        </button>
        <button
          type="button"
          class="upload-preview-action danger"
          {disabled}
          aria-label={$t('ui_remove_value0_3028bf7d', { value0: upload.file.name })}
          title={$t('ui_remove_attachment_595b066a')}
          onclick={() => {
            if (disabled) return;
            if (editing === upload.key) editing = null;
            if (previewing === upload.key) previewing = null;
            onRemove(upload.key);
          }}
        >
          <Icon name="trash" size={16} />
        </button>
      </div>

      {#if previewable}
        <button
          type="button"
          class="upload-preview-media previewable"
          aria-label={$t('ui_preview_attachment', { name: cleanName })}
          title={$t('ui_preview_attachment', { name: cleanName })}
          onclick={() => {
            editing = null;
            previewing = upload.key;
          }}
        >
          <span class="upload-preview-visual" class:spoiler>
            <FilePreview file={upload.file} />
          </span>
          {#if spoiler}
            <span class="upload-spoiler-badge">{$t('ui_spoiler_de665a83')}</span>
          {/if}
        </button>
      {:else}
        <div class="upload-preview-media">
          <div class="upload-preview-visual" class:spoiler>
            <FilePreview file={upload.file} />
          </div>
          {#if spoiler}
            <span class="upload-spoiler-badge">{$t('ui_spoiler_de665a83')}</span>
          {/if}
        </div>
      {/if}

      <div class="upload-preview-copy">
        <strong title={`${cleanName} (${formatAttachmentSize(upload.file.size)})`}
          >{cleanName}</strong
        >
        {#if upload.status === 'failed'}
          <small class="error" role="alert" title={upload.error}>{upload.error}</small>
        {:else if upload.status === 'uploading'}
          <small>
            {upload.updating
              ? formatAttachmentSize(upload.file.size)
              : `${formatAttachmentSize(upload.file.size)} · ${upload.progress}%`}
          </small>
          <progress
            max="100"
            value={upload.progress}
            aria-label={`${cleanName} upload: ${upload.progress}%`}
          ></progress>
        {/if}
      </div>
    </article>
  {/each}
</div>

{#if previewUpload}
  <MediaViewer file={previewUpload.file} onClose={() => (previewing = null)} />
{/if}

{#if selected}
  <AttachmentUploadEditor
    upload={selected}
    {disabled}
    {onSpoiler}
    onRemove={() => {
      const key = selected.key;
      editing = null;
      onRemove(key);
    }}
    onClose={() => (editing = null)}
  />
{/if}
