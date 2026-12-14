<script lang="ts">
  import { t } from '$lib/ui/locale';

  import { userErrorMessage } from '$lib/api/client';
  import type { Attachment } from '$lib/chat/types';
  import {
    attachmentMediaPath,
    authenticatedMedia,
    downloadAuthenticatedMedia
  } from '$lib/media/authenticated';
  import { portal } from '$lib/ui/portal';
  import { onDestroy, onMount, tick } from 'svelte';
  import Icon from './Icon.svelte';
  import VideoPlayer from './VideoPlayer.svelte';

  const ZOOM_LEVELS = [1, 1.25, 1.5, 2, 3, 4];

  let {
    attachment,
    onClose,
    onReport
  }: { attachment: Attachment; onClose: () => void; onReport?: () => void } = $props();
  const originalUrl = $derived(
    attachmentMediaPath(
      attachment.origin_domain,
      attachment.id,
      'original',
      attachment.history_media_url,
      attachment.private_media_url
    )
  );
  const isVideo = $derived(attachment.content_type.startsWith('video/'));
  let loadError = $state('');
  let downloadError = $state('');
  let downloading = $state(false);
  let mediaAttempt = $state(0);
  let zoomIndex = $state(0);
  let stage: HTMLDivElement;

  function mediaFailed(event: Event) {
    const target = event.currentTarget as HTMLImageElement | HTMLVideoElement;
    loadError =
      target.dataset.mediaErrorMessage ??
      `Could not load ${attachment.filename}. Check your connection and try again.`;
  }

  function retryMedia() {
    loadError = '';
    mediaAttempt += 1;
  }

  async function download() {
    if (downloading) return;
    downloading = true;
    downloadError = '';
    try {
      await downloadAuthenticatedMedia(
        { path: originalUrl, contentType: attachment.content_type },
        attachment.filename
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
    window.addEventListener('keydown', keydown);
    document.body.classList.add('media-viewer-open');
  });

  onDestroy(() => {
    window.removeEventListener('keydown', keydown);
    document.body.classList.remove('media-viewer-open');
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
    aria-label={attachment.filename}
  >
    <header>
      <div>
        <strong title={attachment.filename}>{attachment.filename}</strong>
        <small>{attachment.content_type}</small>
      </div>
      {#if onReport}
        <button
          type="button"
          class="report-media"
          onclick={onReport}
          aria-label={$t('ui_report_message_0a1e3c52')}
          title={$t('ui_report_message_0a1e3c52')}
        >
          <span>{$t('ui_report_message_0a1e3c52')}</span>
          <svg
            aria-hidden="true"
            viewBox="0 0 24 24"
            width="18"
            height="18"
            fill="none"
            stroke="currentColor"
            stroke-width="1.8"
            stroke-linejoin="round"
          >
            <path d="M5 22V4c5-5 9 4 15 0v11c-6 4-10-5-15 0" />
          </svg>
        </button>
      {/if}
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
      <button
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
          <button type="button" onclick={retryMedia}>{$t('ui_try_again_d8b8392e')}</button>
        </div>
      {:else}
        {#key mediaAttempt}
          {#if isVideo}
            <VideoPlayer
              variant="viewer"
              authenticated={{ path: originalUrl, contentType: attachment.content_type }}
              label={attachment.filename}
              onerror={mediaFailed}
            />
          {:else}
            <div
              class="media-viewer-image-canvas"
              style:width={`${ZOOM_LEVELS[zoomIndex] * 100}%`}
              style:height={`${ZOOM_LEVELS[zoomIndex] * 100}%`}
            >
              <img
                use:authenticatedMedia={{ path: originalUrl, contentType: attachment.content_type }}
                onerror={mediaFailed}
                alt={attachment.filename}
              />
            </div>
          {/if}
        {/key}
      {/if}
    </div>
    {#if !isVideo && !loadError}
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
  .media-viewer {
    padding: 0;
  }
  .media-viewer small {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .report-media svg {
    display: none;
  }
  @media (max-width: 480px) {
    .report-media span {
      display: none;
    }
    .report-media svg {
      display: block;
    }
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
