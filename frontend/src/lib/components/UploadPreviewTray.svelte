<script lang="ts">
  import { t } from '$lib/ui/locale';

  import { isAttachmentSpoiler } from '$lib/media/spoilers';
  import type { PendingUpload } from '$lib/media/uploads';
  import AttachmentUploadEditor from './AttachmentUploadEditor.svelte';
  import FilePreview from './FilePreview.svelte';
  import Icon from './Icon.svelte';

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
  const selected = $derived(uploads.find((item) => item.key === editing));

  function displayFilename(filename: string): string {
    return filename.replace(/^(SPOILER_)+/, '') || filename;
  }

  function formatSize(size: number): string {
    if (size < 1024) return `${size} B`;
    if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
    return `${(size / 1024 / 1024).toFixed(1)} MB`;
  }
</script>

<div class="upload-preview-tray" aria-label={$t('ui_message_attachments_724df319')}>
  {#each uploads as upload (upload.key)}
    {@const spoiler = isAttachmentSpoiler(upload.file.name)}
    {@const cleanName = displayFilename(upload.file.name)}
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
            onRemove(upload.key);
          }}
        >
          <Icon name="trash" size={16} />
        </button>
      </div>

      <div class="upload-preview-media">
        <div class="upload-preview-visual" class:spoiler>
          <FilePreview file={upload.file} />
        </div>
        {#if spoiler}
          <span class="upload-spoiler-badge">{$t('ui_spoiler_de665a83')}</span>
        {/if}
      </div>

      <div class="upload-preview-copy">
        <strong title={`${cleanName} (${formatSize(upload.file.size)})`}>{cleanName}</strong>
        {#if upload.status === 'failed'}
          <small class="error" role="alert" title={upload.error}>{upload.error}</small>
        {:else if upload.status === 'uploading'}
          <small>
            {upload.updating
              ? formatSize(upload.file.size)
              : `${formatSize(upload.file.size)} · ${upload.progress}%`}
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
