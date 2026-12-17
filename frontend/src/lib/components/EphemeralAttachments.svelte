<script lang="ts">
  import { photoPreview } from '$lib/media/photo';
  import { t } from '$lib/ui/locale';

  import AttachmentSpoiler from './AttachmentSpoiler.svelte';
  import { userErrorMessage } from '$lib/api/client';
  import type { Attachment } from '$lib/chat/types';
  import type { EncryptedFileManifest } from '$lib/e2ee/media';
  import { decryptEncryptedAttachment, downloadEncryptedFile } from '$lib/e2ee/media';
  import {
    attachmentMediaPath,
    authenticatedMedia,
    downloadAuthenticatedMedia
  } from '$lib/media/authenticated';
  import MediaViewer from './MediaViewer.svelte';
  import VideoPlayer from './VideoPlayer.svelte';
  import { onDestroy } from 'svelte';
  import { SvelteSet } from 'svelte/reactivity';
  import { createMediaObjectURL, revokeMediaObjectURL } from '$lib/media/content-revocation';

  let {
    attachments,
    encryptedManifests = {}
  }: { attachments: Attachment[]; encryptedManifests?: Record<string, EncryptedFileManifest> } =
    $props();

  let failures = $state<Record<string, string>>({});
  let attempts = $state<Record<string, number>>({});
  const downloading = new SvelteSet<string>();
  let downloadErrors = $state<Record<string, string>>({});
  let viewer = $state<Attachment | null>(null);
  let encryptedUrls = $state<Record<string, string>>({});
  let encryptedLoading = $state<Record<string, boolean>>({});
  let encryptedGeneration = 0;
  const allocatedEncryptedUrls = new SvelteSet<string>();

  function key(attachment: Attachment): string {
    return `${attachment.id}@${attachment.origin_domain}`;
  }

  function path(attachment: Attachment, variant: 'original' | 'thumbnail_512'): string {
    return attachmentMediaPath(
      attachment.origin_domain,
      attachment.id,
      variant,
      null,
      attachment.private_media_url
    );
  }

  function failed(attachment: Attachment, event: Event): void {
    const target = event.currentTarget as HTMLImageElement | HTMLMediaElement;
    failures = {
      ...failures,
      [key(attachment)]:
        target.dataset.mediaErrorMessage ?? $t('file_load_error', { name: attachment.filename })
    };
  }

  function retry(attachment: Attachment): void {
    const attachmentKey = key(attachment);
    const next = { ...failures };
    delete next[attachmentKey];
    failures = next;
    attempts = { ...attempts, [attachmentKey]: (attempts[attachmentKey] ?? 0) + 1 };
  }

  async function download(attachment: Attachment): Promise<void> {
    const id = key(attachment);
    if (downloading.has(id)) return;
    downloading.add(id);
    delete downloadErrors[id];
    try {
      const encrypted = encryptedManifests[key(attachment)];
      if (encrypted) {
        await downloadEncryptedFile(encrypted, null, attachment.private_media_url);
        return;
      }
      await downloadAuthenticatedMedia(
        { path: path(attachment, 'original'), contentType: attachment.content_type },
        attachment.filename
      );
    } catch (caught) {
      downloadErrors[id] = userErrorMessage(
        caught,
        $t('file_download_error', { name: attachment.filename })
      );
    } finally {
      downloading.delete(id);
    }
  }

  async function loadEncrypted(
    attachment: Attachment,
    manifest: EncryptedFileManifest,
    generation: number
  ): Promise<void> {
    const attachmentKey = key(attachment);
    encryptedLoading = { ...encryptedLoading, [attachmentKey]: true };
    try {
      const plaintext = await decryptEncryptedAttachment(
        manifest,
        null,
        attachment.private_media_url
      );
      if (generation !== encryptedGeneration) return;
      const preview = await photoPreview(plaintext, key(attachment));
      if (generation !== encryptedGeneration) return;
      const url = createMediaObjectURL(preview);
      allocatedEncryptedUrls.add(url);
      encryptedUrls = { ...encryptedUrls, [attachmentKey]: url };
      const nextFailures = { ...failures };
      delete nextFailures[attachmentKey];
      failures = nextFailures;
    } catch (caught) {
      if (generation !== encryptedGeneration) return;
      failures = {
        ...failures,
        [attachmentKey]: userErrorMessage(
          caught,
          $t('file_decrypt_error', { name: attachment.filename })
        )
      };
    } finally {
      if (generation === encryptedGeneration) {
        const nextLoading = { ...encryptedLoading };
        delete nextLoading[attachmentKey];
        encryptedLoading = nextLoading;
      }
    }
  }

  function revokeEncryptedUrls(): void {
    for (const url of allocatedEncryptedUrls) revokeMediaObjectURL(url);
    allocatedEncryptedUrls.clear();
    encryptedUrls = {};
  }

  $effect(() => {
    const candidates = attachments.flatMap((attachment) => {
      const manifest = encryptedManifests[key(attachment)];
      return manifest ? [{ attachment, manifest }] : [];
    });
    encryptedGeneration += 1;
    const generation = encryptedGeneration;
    revokeEncryptedUrls();
    encryptedLoading = {};
    for (const candidate of candidates) {
      void loadEncrypted(candidate.attachment, candidate.manifest, generation);
    }
  });

  onDestroy(() => {
    encryptedGeneration += 1;
    revokeEncryptedUrls();
  });

  function sizeLabel(size: number): string {
    if (size < 1024) return `${size} B`;
    if (size < 1024 * 1024) return `${Math.max(1, Math.round(size / 1024))} KB`;
    return `${(size / (1024 * 1024)).toFixed(size < 10 * 1024 * 1024 ? 1 : 0)} MB`;
  }
</script>

{#snippet fileButton(attachment: Attachment)}
  {@const busy = downloading.has(key(attachment))}
  <button
    class="file-download"
    type="button"
    disabled={busy}
    aria-busy={busy}
    onclick={() => void download(attachment)}
  >
    <span aria-hidden="true">📎</span>
    <span
      ><strong>{attachment.filename}</strong><small
        >{$t(busy ? 'file_downloading' : 'ui_download_d6eafe82')} · {sizeLabel(
          attachment.size
        )}</small
      ></span
    >
  </button>
{/snippet}

{#snippet mediaFooter(attachment: Attachment)}
  {@const busy = downloading.has(key(attachment))}
  <footer>
    <span>{attachment.filename} · {sizeLabel(attachment.size)}</span>
    <button type="button" disabled={busy} aria-busy={busy} onclick={() => void download(attachment)}
      >{$t(busy ? 'file_downloading' : 'ui_download_d6eafe82')}</button
    >
  </footer>
{/snippet}

<div class="private-attachments" aria-label={$t('ui_private_response_attachments_88d3aad4')}>
  {#each attachments as attachment (key(attachment))}
    <section class="private-attachment" aria-label={$t('ui_attachment_040d2b36')}>
      <AttachmentSpoiler
        filename={encryptedManifests[key(attachment)]?.filename ?? attachment.filename}
        identity={key(attachment)}
      >
        {#if attachment.encryption_mode === 'e2ee' && !encryptedManifests[key(attachment)]}
          <p class="attachment-state" role="alert">
            <span aria-hidden="true">⚠</span>
            {$t('ui_this_encrypted_private_attachment_is_unavaila_e475c579')}
          </p>
        {:else if attachment.encryption_mode === 'e2ee' && encryptedLoading[key(attachment)]}
          <p class="attachment-state" role="status">
            <span class="spinner" aria-hidden="true"></span>
            {$t('ui_decrypting_value0_4c6ce589', { value0: String(attachment.filename) })}
          </p>
        {:else if attachment.encryption_mode === 'e2ee' && failures[key(attachment)]}
          <div class="attachment-state rejected" role="alert">
            <span>{failures[key(attachment)]}</span>
            <button
              type="button"
              onclick={() =>
                void loadEncrypted(
                  attachment,
                  encryptedManifests[key(attachment)],
                  encryptedGeneration
                )}>{$t('ui_try_again_d8b8392e')}</button
            >
          </div>
        {:else if attachment.encryption_mode === 'e2ee' && encryptedUrls[key(attachment)]}
          {@const encryptedUrl = encryptedUrls[key(attachment)]}
          {#if attachment.content_type.startsWith('image/')}
            <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- this is a local blob URL, not an application route -->
            <a class="image-preview" href={encryptedUrl} target="_blank" rel="noopener">
              <img
                src={encryptedUrl}
                alt={attachment.filename}
                width={attachment.width && attachment.height ? attachment.width : undefined}
                height={attachment.width && attachment.height ? attachment.height : undefined}
              />
            </a>
          {:else if attachment.content_type.startsWith('video/')}
            <VideoPlayer
              src={encryptedUrl}
              width={attachment.width ?? attachment.variants?.poster?.width ?? null}
              height={attachment.height ?? attachment.variants?.poster?.height ?? null}
              maxWidth={480}
              maxHeight={360}
              label={attachment.filename}
            />
          {:else if attachment.content_type.startsWith('audio/')}
            <audio src={encryptedUrl} controls preload="metadata" aria-label={attachment.filename}>
              <track kind="captions" />
            </audio>
          {:else}
            {@render fileButton(attachment)}
          {/if}
          {#if /^(image|video|audio)\//.test(attachment.content_type)}
            {@render mediaFooter(attachment)}
          {/if}
        {:else if attachment.scan_status === 'pending'}
          <p class="attachment-state" role="status">
            <span class="spinner" aria-hidden="true"></span>
            {$t('ui_preparing_value0_17b89445', { value0: String(attachment.filename) })}
          </p>
        {:else if attachment.scan_status === 'rejected' || attachment.scan_status === 'infected'}
          <p class="attachment-state rejected" role="alert">
            <span aria-hidden="true">⚠</span>
            {$t('ui_value0_was_rejected_during_server_processing_05e3a7f4', {
              value0: String(attachment.filename)
            })}
          </p>
        {:else if attachment.scan_status === 'failed' || attachment.scan_status === 'encrypted'}
          <p class="attachment-state rejected" role="alert">
            <span aria-hidden="true">⚠</span>
            {$t('ui_value0_could_not_be_processed_by_the_server_bebb4e1d', {
              value0: String(attachment.filename)
            })}
          </p>
        {:else if failures[key(attachment)]}
          <div class="attachment-state rejected" role="alert">
            <span>{failures[key(attachment)]}</span>
            <button type="button" onclick={() => retry(attachment)}
              >{$t('ui_try_again_d8b8392e')}</button
            >
          </div>
        {:else}
          {#key `${key(attachment)}:${attempts[key(attachment)] ?? 0}`}
            {#if attachment.content_type.startsWith('image/')}
              <button
                type="button"
                class="image-preview"
                aria-label={$t('file_open', { name: attachment.filename })}
                onclick={() => (viewer = attachment)}
              >
                <img
                  use:authenticatedMedia={{
                    path: path(attachment, 'thumbnail_512'),
                    contentType: attachment.content_type
                  }}
                  onerror={(event) => failed(attachment, event)}
                  alt={attachment.filename}
                  width={attachment.width && attachment.height ? attachment.width : undefined}
                  height={attachment.width && attachment.height ? attachment.height : undefined}
                  loading="lazy"
                />
              </button>
            {:else if attachment.content_type.startsWith('video/')}
              <VideoPlayer
                authenticated={{
                  path: path(attachment, 'original'),
                  size: attachment.size,
                  contentType: attachment.content_type
                }}
                width={attachment.width ?? attachment.variants?.poster?.width ?? null}
                height={attachment.height ?? attachment.variants?.poster?.height ?? null}
                maxWidth={480}
                maxHeight={360}
                label={attachment.filename}
                onerror={(event) => failed(attachment, event)}
              />
            {:else if attachment.content_type.startsWith('audio/')}
              <audio
                use:authenticatedMedia={{
                  path: path(attachment, 'original'),
                  contentType: attachment.content_type
                }}
                onerror={(event) => failed(attachment, event)}
                controls
                preload="metadata"
                aria-label={attachment.filename}
              >
                <track kind="captions" />
              </audio>
            {:else}
              {@render fileButton(attachment)}
            {/if}
          {/key}
          {#if /^(image|video|audio)\//.test(attachment.content_type)}
            {@render mediaFooter(attachment)}
          {/if}
        {/if}
        {#if downloadErrors[key(attachment)]}<p class="download-error" role="alert">
            {downloadErrors[key(attachment)]}
          </p>{/if}
      </AttachmentSpoiler>
    </section>
  {/each}
</div>

{#if viewer}
  <MediaViewer attachment={viewer} onClose={() => (viewer = null)} />
{/if}

<style>
  .private-attachments {
    display: grid;
    gap: 8px;
    margin-top: 9px;
  }
  .private-attachment {
    min-width: 0;
  }
  .image-preview {
    display: block;
    width: fit-content;
    max-width: min(100%, 480px);
    overflow: hidden;
    border: 0;
    border-radius: var(--radius-md);
    padding: 0;
    background: transparent;
    cursor: zoom-in;
  }
  img {
    display: block;
    width: auto;
    height: auto;
    max-width: min(100%, 480px);
    max-height: 360px;
    border-radius: var(--radius-md);
  }
  .image-preview img {
    max-width: 100%;
  }
  audio {
    display: block;
    width: min(100%, 480px);
  }
  footer,
  .attachment-state,
  .file-download {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  footer {
    justify-content: space-between;
    width: min(100%, 480px);
    margin-top: 4px;
    color: var(--text-muted);
    font-size: 0.7rem;
  }
  footer button,
  .attachment-state button {
    border: 0;
    color: var(--accent);
    background: transparent;
    font: inherit;
    font-weight: 700;
    cursor: pointer;
  }
  .attachment-state,
  .file-download {
    width: min(100%, 480px);
    min-height: 52px;
    margin: 0;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 10px;
    color: var(--text-muted);
    background: var(--surface-raised);
    font-size: 0.78rem;
  }
  .attachment-state.rejected {
    border-color: color-mix(in srgb, var(--danger) 55%, var(--line));
    color: var(--danger);
  }
  .attachment-state.rejected span:first-child {
    flex: 1;
  }
  .file-download {
    color: var(--text);
    text-align: left;
    cursor: pointer;
  }
  footer button {
    min-height: 40px;
    padding-inline: 0.6rem;
  }
  footer button:disabled,
  .file-download:disabled {
    cursor: wait;
    opacity: 0.7;
  }
  .file-download > span:last-child {
    display: grid;
    min-width: 0;
  }
  .file-download strong {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .file-download small {
    color: var(--text-muted);
  }
  .spinner {
    width: 14px;
    height: 14px;
    flex: 0 0 auto;
    border: 2px solid var(--line);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
  }
  .download-error {
    margin: 0;
    color: var(--danger);
    font-size: 0.76rem;
  }
  @keyframes spin {
    to {
      transform: rotate(360deg);
    }
  }
</style>
