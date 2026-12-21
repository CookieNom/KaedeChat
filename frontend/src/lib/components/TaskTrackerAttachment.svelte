<script lang="ts">
  import ReportMenu from './ReportMenu.svelte';
  let reportMenu = $state<ReportMenu>();
  import { isNativeDesktop, nativeInvoke } from '$lib/platform/native';
  import { api } from '$lib/api/client';
  import type { TrackerAttachment } from '$lib/task-tracker/types';
  import ImageContextMenu from './ImageContextMenu.svelte';
  import MediaViewer from './MediaViewer.svelte';
  import ContentReportDialog from './ContentReportDialog.svelte';
  import { t } from '$lib/ui/locale';
  import Icon from './Icon.svelte';

  let {
    attachment,
    channelRef,
    reportTarget,
    disabled,
    draggable = false,
    dragging = false,
    onRemove,
    onDragStart,
    onDragEnd
  }: {
    attachment: TrackerAttachment;
    channelRef: string;
    reportTarget?: { type: 'task'; ref: string; context: string };
    disabled: boolean;
    draggable?: boolean;
    dragging?: boolean;
    onRemove: () => void;
    onDragStart?: (event: DragEvent) => void;
    onDragEnd?: (event: DragEvent) => void;
  } = $props();

  let image = $state<HTMLImageElement>();
  let menu = $state<ImageContextMenu>();
  let previewUrl = $state('');
  let reporting = $state(false);
  let reported = $state(false);
  let url = $state('');
  let openUrl = $state('');
  let busy = $state(false);
  let error = $state('');
  let previewError = $state('');
  let refresh: (() => void) | undefined;
  let retriedPreview = false;
  let retryCount = $state(0);
  const linkedUrl = $derived(attachment.id ? '' : safeUrl(attachment.url ?? ''));
  const isMedia = $derived(
    attachment.type === 'image' || attachment.type === 'video' || attachment.type === 'audio'
  );

  const loadImage = $derived.by(() => {
    const attachmentId = attachment.id;
    if (!attachmentId || !isNativeDesktop()) return undefined;
    return async () => {
      const bytes = await nativeInvoke<ArrayBuffer | number[]>('native_tracker_image', {
        channelRef,
        attachmentId
      });
      return new Blob([new Uint8Array(bytes)]);
    };
  });

  function loadFile() {
    if (busy) return;
    if (url && refresh) {
      refresh();
      return;
    }
    retriedPreview = false;
    retryCount += 1;
  }

  function mediaFailed() {
    if (attachment.id && !retriedPreview) {
      retriedPreview = true;
      retryCount += 1;
      return;
    }
    url = '';
    previewError = `Could not load the ${attachment.type}.`;
  }

  function safeUrl(value: string): string {
    try {
      const parsed = new URL(value);
      return ['http:', 'https:'].includes(parsed.protocol) && !parsed.username && !parsed.password
        ? parsed.href
        : '';
    } catch {
      return '';
    }
  }

  $effect(() => {
    const id = attachment.id;
    // Re-run the request when the user retries a failed attachment.
    void retryCount;
    error = '';
    previewError = '';
    refresh = undefined;
    url = openUrl = linkedUrl;
    busy = false;
    if (!id) {
      if (!linkedUrl) error = 'The attachment link is unavailable.';
      return;
    }
    const controller = new AbortController();
    const path = `/channels/${encodeURIComponent(channelRef)}/tracker/attachments/read`;
    let timer: ReturnType<typeof setTimeout>;
    let renewAt = 0;
    function checkExpiry() {
      if (busy || !renewAt || Date.now() < renewAt) return;
      openUrl = '';
      if (!document.hidden) void renew();
    }
    // Private links last 60 seconds. Renew Open without restarting an active player.
    async function renew() {
      clearTimeout(timer);
      renewAt = 0;
      error = '';
      busy = true;
      try {
        const response = await api<{ url: string }>(path, {
          method: 'POST',
          signal: controller.signal,
          body: JSON.stringify({ attachment_id: id })
        });
        if (controller.signal.aborted) return;
        const resolved = safeUrl(response.url);
        if (!resolved) throw new Error('The attachment link is unavailable.');
        openUrl = resolved;
        if (!url && !previewError) url = resolved;
        renewAt = Date.now() + 50_000;
        timer = setTimeout(checkExpiry, 50_000);
      } catch (caught) {
        if (!controller.signal.aborted)
          error = caught instanceof Error ? caught.message : 'Could not load the attachment.';
      } finally {
        if (!controller.signal.aborted) busy = false;
      }
    }
    refresh = renew;
    document.addEventListener('visibilitychange', checkExpiry);
    void renew();
    return () => {
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', checkExpiry);
      controller.abort();
    };
  });
</script>

<!-- eslint-disable svelte/no-navigation-without-resolve -- attachments use external URLs, not application routes -->
<div
  class="attachment"
  oncontextmenu={(event) => reportMenu?.open(event)}
  class:is-media={isMedia}
  class:draggable
  class:dragging
  role="group"
  aria-label={attachment.name}
  {draggable}
  ondragstart={onDragStart}
  ondragend={onDragEnd}
>
  {#if attachment.type === 'image'}
    {#if url}
      <button
        type="button"
        class="image-preview"
        onclick={() => (previewUrl = openUrl || url)}
        oncontextmenu={(event) => image && menu?.open(event, image)}
        aria-label={`Preview ${attachment.name}`}
        title={`Preview ${attachment.name}`}
      >
        <img
          bind:this={image}
          src={url}
          alt={attachment.name}
          referrerpolicy="no-referrer"
          draggable="false"
          onerror={mediaFailed}
        />
      </button>
      <ImageContextMenu
        bind:this={menu}
        {loadImage}
        onReport={reportTarget && !reported ? () => (reporting = true) : undefined}
      />
    {:else if busy}
      <div class="media-placeholder" role="status">Loading image…</div>
    {/if}
  {:else if attachment.type === 'video'}
    {#if url}
      <video
        src={url}
        controls
        playsinline
        preload="metadata"
        aria-label={attachment.name}
        onerror={mediaFailed}
      >
        <track kind="captions" />
      </video>
    {:else if busy}
      <div class="media-placeholder" role="status">Loading video…</div>
    {/if}
  {:else if attachment.type === 'audio'}
    {#if url}
      <audio
        src={url}
        controls
        preload="metadata"
        aria-label={attachment.name}
        onerror={mediaFailed}
      ></audio>
    {:else if busy}
      <div class="media-placeholder compact" role="status">Loading audio…</div>
    {/if}
  {/if}
  <div class="heading">
    {#if draggable}<span class="drag-handle" aria-hidden="true" title="Drag to move">⠿</span>{/if}
    <strong title={attachment.name}
      >{attachment.name}
      {#if linkedUrl}<small>{new URL(linkedUrl).host}</small>{/if}
    </strong>
    <div class="actions">
      {#if (previewError || error) && (attachment.id || linkedUrl)}
        <button type="button" disabled={busy} onclick={loadFile}>Retry</button>
      {/if}
      {#if url && attachment.type === 'image'}
        <button
          type="button"
          aria-haspopup="menu"
          aria-label={$t('image_actions')}
          title={$t('image_actions')}
          onclick={(event) => image && menu?.open(event, image)}
          ><Icon name="more" size={18} /></button
        >
      {/if}
      {#if reported}
        <span role="status">{$t('report_submitted')}</span>
      {:else if reportTarget && (!url || attachment.type !== 'image')}
        <ReportMenu
          bind:this={reportMenu}
          label={`${$t('profile_more_options')} · ${attachment.name}`}
          action={$t('report_attachment')}
          onReport={() => (reporting = true)}
        />
      {/if}
      {#if openUrl}
        <a href={openUrl} target="_blank" rel="noopener noreferrer" draggable="false">Open</a>
      {:else if busy && !isMedia}
        <span role="status">Loading…</span>
      {/if}
      {#if !disabled}<button
          class="remove"
          type="button"
          onclick={onRemove}
          title="Remove attachment"
          aria-label={`Remove ${attachment.name}`}><Icon name="trash" size={16} /></button
        >
      {/if}
    </div>
  </div>
  {#if previewError || error}<p role="alert">{previewError || error}</p>{/if}
</div>

{#if previewUrl}
  <MediaViewer
    image={{ name: attachment.name, url: previewUrl, loadImage }}
    onClose={() => (previewUrl = '')}
  />
{/if}

{#if reporting && reportTarget}
  <ContentReportDialog
    title={attachment.type === 'image' ? $t('report_image') : $t('report_attachment')}
    target={reportTarget}
    name={attachment.name}
    onClose={(submitted) => {
      reporting = false;
      reported = submitted;
    }}
  />
{/if}

<style>
  .attachment {
    min-width: 0;
    border: 1px solid var(--line-soft);
    border-radius: 10px;
    padding: 0.6rem;
    background: var(--surface-subtle);
    transition:
      border-color 120ms ease,
      opacity 120ms ease;
  }
  .attachment.draggable {
    cursor: grab;
  }
  .attachment.draggable:active {
    cursor: grabbing;
  }
  .attachment.dragging {
    opacity: 0.45;
    border-style: dashed;
  }
  .attachment.is-media {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0.5rem;
  }
  .image-preview {
    cursor: zoom-in;
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    border-radius: 7px;
    background: color-mix(in srgb, var(--surface-raised) 75%, transparent);
    border: 1px solid var(--line-soft);
    padding: 0;
    min-height: 0;
  }
  .media-placeholder {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 0.45rem;
    min-height: 110px;
    border: 1px dashed var(--line);
    border-radius: 7px;
    padding: 0.75rem;
    color: var(--text-muted);
    font-size: 0.76rem;
    text-align: center;
  }
  .media-placeholder.compact {
    min-height: 48px;
  }
  .heading,
  .actions {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.4rem;
  }
  .actions {
    margin-left: auto;
  }
  .drag-handle {
    color: var(--text-muted);
    font-size: 0.85rem;
    line-height: 1;
    user-select: none;
  }
  strong {
    flex: 1;
    min-width: 65px;
    overflow-wrap: anywhere;
    font-size: 0.78rem;
  }
  small {
    display: block;
    color: var(--text-muted);
    font-weight: 400;
  }
  button:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
  .remove {
    min-width: 34px;
    justify-content: center;
    padding: 0;
    color: var(--danger);
  }
  .remove:not(:disabled):hover {
    background: var(--danger-soft);
  }
  button:not(:disabled):hover,
  .heading a:hover {
    background: var(--surface-hover);
  }
  .heading button,
  .heading a {
    min-height: 36px;
    display: inline-flex;
    align-items: center;
    border: 1px solid var(--line);
    border-radius: 7px;
    padding: 0.3rem 0.45rem;
    background: var(--surface-raised);
    color: var(--text);
    cursor: pointer;
    font: inherit;
    font-size: 0.74rem;
    text-decoration: none;
  }
  img,
  video {
    display: block;
    width: auto;
    height: auto;
    max-width: 100%;
    max-height: 260px;
    border-radius: 6px;
  }
  video {
    width: 100%;
    background: #000;
  }
  audio {
    display: block;
    width: 100%;
  }
  p {
    margin: 0;
    color: var(--danger);
    font-size: 0.75rem;
  }
</style>
