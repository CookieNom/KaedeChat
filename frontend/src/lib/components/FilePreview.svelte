<script lang="ts">
  import { needsPhotoPreview, photoPreview } from '$lib/media/photo';
  import { t } from '$lib/ui/locale';

  import { onDestroy } from 'svelte';
  import { displayAttachmentFilename, previewableMediaKind } from '$lib/media/local-preview';
  import Icon from './Icon.svelte';

  let { file }: { file: File } = $props();
  let objectUrl = $state('');
  let unavailable = $state(false);
  let previous: File | null = null;

  const cleanName = $derived(displayAttachmentFilename(file.name));
  const mediaKind = $derived(previewableMediaKind(file));
  const extensionLabel = $derived.by(() => {
    const dot = cleanName.lastIndexOf('.');
    if (dot > 0 && dot < cleanName.length - 1) {
      return cleanName.slice(dot + 1, dot + 6);
    }
    return '';
  });

  $effect(() => {
    if (file === previous) return;
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    previous = file;
    unavailable = false;
    if (needsPhotoPreview(file)) {
      objectUrl = '';
      let disposed = false;
      void photoPreview(file)
        .then((blob) => {
          if (!disposed) objectUrl = URL.createObjectURL(blob);
        })
        .catch(() => {
          if (!disposed) unavailable = true;
        });
      return () => {
        disposed = true;
      };
    }
    if (previewableMediaKind(file) !== null) {
      objectUrl = URL.createObjectURL(file);
    } else {
      objectUrl = '';
    }
  });

  onDestroy(() => {
    if (objectUrl) URL.revokeObjectURL(objectUrl);
  });
</script>

{#if mediaKind === 'image' && !unavailable}
  {#if objectUrl}
    <img src={objectUrl} alt={`Preview of ${cleanName}`} />
  {/if}
{:else if mediaKind === 'video'}
  {#if objectUrl}
    <video
      src={objectUrl}
      muted
      playsinline
      preload="metadata"
      aria-label={`Preview of ${cleanName}`}
    ></video>
  {/if}
{:else}
  <div class="file-tile" aria-hidden="true">
    <Icon name={file.type.startsWith('audio/') ? 'music' : 'file'} size={30} strokeWidth={1.65} />
    <span class="file-glyph">{extensionLabel || $t('ui_file_9ef2faff')}</span>
  </div>
{/if}

<style>
  img,
  video {
    display: block;
    min-width: 0;
    min-height: 0;
    max-width: 100%;
    max-height: 100%;
    width: auto;
    height: auto;
    border-radius: 6px;
    object-fit: contain;
  }

  .file-tile {
    display: grid;
    width: 100%;
    height: 100%;
    place-content: center;
    justify-items: center;
    gap: 0.35rem;
    color: var(--text-muted);
  }

  .file-glyph {
    border: 1px solid var(--line);
    border-radius: 5px;
    padding: 0.12rem 0.4rem;
    color: var(--text-soft);
    background: var(--surface-raised);
    font-family: var(--font-mono);
    font-size: 0.63rem;
    font-weight: 800;
    letter-spacing: 0.03em;
    text-transform: uppercase;
  }
</style>
