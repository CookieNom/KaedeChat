<script lang="ts">
  import { onDestroy } from 'svelte';
  import { t } from '$lib/ui/locale';
  import type { Attachment } from '$lib/chat/types';
  import { decryptEncryptedAttachment, type EncryptedFileManifest } from '$lib/e2ee/media';
  import { onMediaRevoked, assertMediaBlobAvailable } from '$lib/media/content-revocation';
  import MediaViewer from './MediaViewer.svelte';

  let {
    attachment,
    manifest,
    onError
  }: {
    attachment: Attachment;
    manifest: EncryptedFileManifest;
    onError: (error: unknown) => void;
  } = $props();
  let file = $state.raw<File>();
  let loading = $state(false);
  let generation = 0;
  function close() {
    generation++;
    file = undefined;
    loading = false;
  }
  const unsubscribe = onMediaRevoked((refs) => {
    if (refs.has(attachment.id + '@' + attachment.origin_domain)) close();
  });
  onDestroy(() => {
    unsubscribe();
    close();
  });
  async function open() {
    if (loading || file) return;
    const current = ++generation;
    loading = true;
    try {
      const blob = await decryptEncryptedAttachment(
        manifest,
        attachment.history_media_url,
        attachment.private_media_url
      );
      if (current !== generation) return;
      assertMediaBlobAvailable(blob);
      file = new File([blob], manifest.filename, { type: blob.type });
    } catch (error) {
      if (current === generation) onError(error);
    } finally {
      if (current === generation) loading = false;
    }
  }
</script>

<button
  class="attachment-file"
  type="button"
  disabled={loading || !!file}
  onclick={open}
  aria-label={$t('ui_preview_attachment', { name: manifest.filename })}
>
  {loading ? $t('ui_loading_ba3bbbe1') : $t('ui_open_viewer_59afcc39')}
</button>
{#if file}<MediaViewer {file} onClose={close} />{/if}
