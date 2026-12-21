<script lang="ts">
  import ReportMenu from './ReportMenu.svelte';
  let reportMenu = $state<ReportMenu>();
  import { photoPreview, needsPhotoPreview } from '$lib/media/photo';
  import { t } from '$lib/ui/locale';

  import { userErrorMessage } from '$lib/api/client';
  import type { Attachment } from '$lib/chat/types';
  import {
    attachmentMediaPath,
    authenticatedMedia,
    downloadAuthenticatedMedia
  } from '$lib/media/authenticated';
  import {
    displayAttachmentFilename,
    formatAttachmentSize,
    previewableMediaKind
  } from '$lib/media/local-preview';
  import { portal } from '$lib/ui/portal';
  import { onDestroy, onMount, tick } from 'svelte';
  import ImageContextMenu from './ImageContextMenu.svelte';
  import Icon from './Icon.svelte';
  import { videoCopy, videoCopyName } from '$lib/media/video-copy';
  import VideoPlayer from './VideoPlayer.svelte';

  const ZOOM_LEVELS = [1, 1.25, 1.5, 2, 3, 4];

  type MediaViewerProps = { onClose: () => void } & (
    | { attachment: Attachment; file?: undefined; image?: undefined; onReport?: () => void }
    | { file: File; attachment?: undefined; image?: undefined; onReport?: undefined }
    | {
        image: { name: string; url: string; loadImage?: () => Promise<Blob> };
        attachment?: undefined;
        file?: undefined;
        onReport?: undefined;
      }
  );

  let { attachment, file, image, onClose, onReport }: MediaViewerProps = $props();

  const optimized = $derived(videoCopy(attachment));
  let quality = $state<'standard' | 'source'>('standard');
  const standard = $derived(optimized && quality === 'standard');

  const filename = $derived(
    attachment
      ? standard
        ? videoCopyName(attachment.filename)
        : attachment.filename
      : image
        ? image.name
        : displayAttachmentFilename(file!.name)
  );
  const subtitle = $derived.by(() => {
    if (standard) return 'video/mp4';
    if (attachment) return attachment.content_type;
    if (image) return $t('ui_image_1aa4cb0b');
    const normalizedType = file!.type.split(';', 1)[0].trim();
    const size = formatAttachmentSize(file!.size);
    return normalizedType ? `${normalizedType} · ${size}` : size;
  });
  const originalUrl = $derived(
    attachment
      ? attachmentMediaPath(
          attachment.origin_domain,
          attachment.id,
          'original',
          attachment.history_media_url,
          attachment.private_media_url
        )
      : ''
  );
  const isVideo = $derived(
    attachment
      ? attachment.content_type.startsWith('video/')
      : !!file && previewableMediaKind(file) === 'video'
  );
  let reduced = $state(false);
  let localUrl = $state('');
  let previousFile: File | undefined;
  let loadError = $state('');
  let downloadError = $state('');
  let downloading = $state(false);
  let mediaAttempt = $state(0);
  let zoomIndex = $state(0);
  let menu = $state<ImageContextMenu>();
  let stage: HTMLDivElement;
  let closeButton: HTMLButtonElement | undefined = $state();
  let previousFocus: HTMLElement | null = null;

  $effect(() => {
    if (file === previousFile) return;
    if (localUrl) URL.revokeObjectURL(localUrl);
    previousFile = file;
    loadError = '';
    if (!file || !needsPhotoPreview(file)) {
      localUrl = file ? URL.createObjectURL(file) : '';
      return;
    }
    localUrl = '';
    let disposed = false;
    void photoPreview(file)
      .then((blob) => {
        if (!disposed) localUrl = URL.createObjectURL(blob);
      })
      .catch(() => {
        if (!disposed) loadError = $t('image_preview_error');
      });
    return () => {
      disposed = true;
    };
  });

  $effect(() => {
    if (optimized) loadError = '';
  });

  function mediaFailed(event: Event) {
    const target = event.currentTarget as HTMLImageElement | HTMLVideoElement;
    if (
      attachment &&
      !reduced &&
      /^image\/(heic|heif|tiff|avif|bmp|jxl)$/.test(attachment.content_type) &&
      !target.dataset.mediaError
    ) {
      reduced = true;
      return;
    }
    loadError =
      target.dataset.mediaErrorMessage ??
      (file
        ? `Could not preview ${filename}.`
        : `Could not load ${filename}. Check your connection and try again.`);
  }

  function retryMedia() {
    loadError = '';
    reduced = false;
    mediaAttempt += 1;
  }

  async function download() {
    if (!attachment || downloading) return;
    downloading = true;
    downloadError = '';
    try {
      await downloadAuthenticatedMedia(
        standard && optimized
          ? optimized
          : { path: originalUrl, contentType: attachment.content_type },
        filename
      );
    } catch (caught) {
      downloadError = userErrorMessage(
        caught,
        `Could not download ${attachment.filename}. Try again.`
      );
    } finally {
      downloading = false;
    }
  }

  async function setZoom(nextIndex: number, point?: { x: number; y: number }) {
    const clampedIndex = Math.max(0, Math.min(ZOOM_LEVELS.length - 1, nextIndex));
    if (isVideo || clampedIndex === zoomIndex || !stage) return;

    const x = point?.x ?? stage.clientWidth / 2;
    const y = point?.y ?? stage.clientHeight / 2;
    const relativeX = (stage.scrollLeft + x) / stage.scrollWidth;
    const relativeY = (stage.scrollTop + y) / stage.scrollHeight;
    zoomIndex = clampedIndex;
    await tick();
    stage.scrollLeft = relativeX * stage.scrollWidth - x;
    stage.scrollTop = relativeY * stage.scrollHeight - y;
  }

  function zoomWheel(event: WheelEvent) {
    if ((!event.ctrlKey && !event.metaKey) || isVideo) return;
    event.preventDefault();
    const bounds = stage.getBoundingClientRect();
    void setZoom(zoomIndex + (event.deltaY < 0 ? 1 : -1), {
      x: event.clientX - bounds.left,
      y: event.clientY - bounds.top
    });
  }

  function keydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onClose();
    } else if (!isVideo && (event.key === '+' || event.key === '=')) {
      event.preventDefault();
      void setZoom(zoomIndex + 1);
    } else if (!isVideo && event.key === '-') {
      event.preventDefault();
      void setZoom(zoomIndex - 1);
    } else if (!isVideo && event.key === '0') {
      event.preventDefault();
      void setZoom(0);
    }
  }

  onMount(() => {
    previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    window.addEventListener('keydown', keydown);
    document.body.classList.add('media-viewer-open');
    closeButton?.focus();
  });

  onDestroy(() => {
    if (localUrl) URL.revokeObjectURL(localUrl);
    window.removeEventListener('keydown', keydown);
    document.body.classList.remove('media-viewer-open');
    if (previousFocus?.isConnected) {
      previousFocus.focus();
    }
  });
</script>

<div
  use:portal
  class="media-viewer-backdrop"
  role="presentation"
  onclick={(event) => {
    if (event.target === event.currentTarget) onClose();
  }}
>
  <dialog
    open
    class="media-viewer"
    class:download-failed={Boolean(downloadError)}
    aria-label={filename}
  >
    <header role="group" oncontextmenu={(event) => reportMenu?.open(event)}>
      <div>
        <strong title={filename}>{filename}</strong>
        <small>{subtitle}</small>
      </div>
      {#if optimized}
        <select
          class="video-quality"
          aria-label={$t('video_quality')}
          disabled={downloading}
          value={quality}
          onchange={(e) => {
            quality = e.currentTarget.value === 'source' ? 'source' : 'standard';
            loadError = '';
            downloadError = '';
          }}
        >
          <option value="standard">{$t('video_standard')}</option>
          <option value="source">{$t('video_source')}</option>
        </select>
      {/if}
      {#if onReport}
        <ReportMenu
          bind:this={reportMenu}
          label={$t('profile_more_options')}
          action={$t('ui_report_message_0a1e3c52')}
          {onReport}
        />
      {/if}
      {#if attachment}
        <button
          type="button"
          class="media-viewer-icon-button"
          aria-label={$t('ui_download_d6eafe82')}
          title={$t('ui_download_d6eafe82')}
          disabled={downloading}
          aria-busy={downloading}
          onclick={() => void download()}
        >
          <Icon name="download" size={18} />
        </button>
      {/if}
      <button
        bind:this={closeButton}
        type="button"
        class="media-viewer-icon-button"
        aria-label={$t('ui_close_media_viewer_cc533a56')}
        title={$t('ui_close_media_viewer_cc533a56')}
        onclick={onClose}><Icon name="x" size={18} /></button
      >
    </header>
    {#if downloadError}<p class="form-error" role="alert">{downloadError}</p>{/if}
    <div
      bind:this={stage}
      class:image-stage={!isVideo}
      class="media-viewer-stage"
      onwheel={zoomWheel}
    >
      {#if loadError}
        <div class="attachment-load-error" role="alert">
          <span>{loadError}</span>
          {#if attachment}
            <button type="button" onclick={retryMedia}>{$t('ui_try_again_d8b8392e')}</button>
          {/if}
        </div>
      {:else if !file || localUrl}
        {#key mediaAttempt}
          {#if isVideo}
            {#if attachment}
              <VideoPlayer
                variant="viewer"
                {optimized}
                sourceQuality={quality === 'source'}
                onSourceFallback={() => (quality = 'source')}
                authenticated={{
                  path: originalUrl,
                  size: attachment.size,
                  contentType: attachment.content_type
                }}
                label={filename}
                onerror={mediaFailed}
              />
            {:else}
              <VideoPlayer variant="viewer" src={localUrl} label={filename} onerror={mediaFailed} />
            {/if}
          {:else}
            <div
              class="media-viewer-image-canvas"
              style:width={`${ZOOM_LEVELS[zoomIndex] * 100}%`}
              style:height={`${ZOOM_LEVELS[zoomIndex] * 100}%`}
            >
              {#if attachment}
                <img
                  oncontextmenu={(event) => menu?.open(event, event.currentTarget)}
                  use:authenticatedMedia={{
                    path: reduced
                      ? attachmentMediaPath(
                          attachment.origin_domain,
                          attachment.id,
                          'thumbnail_1024',
                          attachment.history_media_url,
                          attachment.private_media_url
                        )
                      : originalUrl,
                    fullPreview: !reduced,
                    size: attachment.size,
                    contentType: reduced ? 'image/webp' : attachment.content_type
                  }}
                  onerror={mediaFailed}
                  alt={filename}
                />
              {:else}
                <img
                  oncontextmenu={(event) => menu?.open(event, event.currentTarget)}
                  src={image?.url ?? localUrl}
                  referrerpolicy="no-referrer"
                  onerror={mediaFailed}
                  alt={filename}
                />
              {/if}
            </div>
          {/if}
        {/key}
      {/if}
    </div>
    {#if !isVideo && !loadError}
      <ImageContextMenu bind:this={menu} loadImage={image?.loadImage} {onReport} />
      <div class="media-viewer-zoom" aria-label={$t('ui_image_zoom_controls_a9eaa12f')}>
        <button
          type="button"
          aria-label={$t('ui_zoom_out_bc7b631a')}
          title={$t('ui_zoom_out_0b9aa910')}
          disabled={zoomIndex === 0}
          onclick={() => void setZoom(zoomIndex - 1)}>−</button
        >
        <button
          type="button"
          class="zoom-level"
          aria-label={$t('ui_fit_image_to_window_6de2ab95')}
          title={$t('ui_fit_image_to_window_0_d9f9f4da')}
          disabled={zoomIndex === 0}
          onclick={() => void setZoom(0)}
          >{zoomIndex === 0 ? $t('ui_fit_9f872ed4') : `${ZOOM_LEVELS[zoomIndex] * 100}%`}</button
        >
        <button
          type="button"
          aria-label={$t('ui_zoom_in_0e47f09a')}
          title={$t('ui_zoom_in_4949ad25')}
          disabled={zoomIndex === ZOOM_LEVELS.length - 1}
          onclick={() => void setZoom(zoomIndex + 1)}>+</button
        >
      </div>
    {/if}
  </dialog>
</div>

<style>
  .video-quality {
    width: auto;
    flex: none;
    min-height: 2.375rem;
    padding: 0.4rem 0.55rem;
    color: var(--text);
    background-color: var(--surface-subtle);
    border: 1px solid var(--line);
    border-radius: 9px;
    cursor: pointer;
  }
  @media (max-width: 480px) {
    .media-viewer > header:has(.video-quality) {
      flex-wrap: wrap;
    }
    .media-viewer > header:has(.video-quality) > div:first-child {
      flex-basis: 100%;
    }
    .video-quality {
      margin-right: auto;
    }
  }
  .media-viewer {
    padding: 0;
  }
  .media-viewer small {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .media-viewer.download-failed {
    grid-template-rows: auto auto minmax(0, 1fr);
  }
  .media-viewer .form-error {
    margin: 0;
    padding: 0.5rem 0.8rem;
    overflow-wrap: anywhere;
  }
</style>
