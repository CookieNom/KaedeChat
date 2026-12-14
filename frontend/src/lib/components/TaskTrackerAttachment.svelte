<script lang="ts">
  import { api } from '$lib/api/client';
  import type { TrackerAttachment } from '$lib/task-tracker/types';
  import Icon from './Icon.svelte';

  let {
    attachment,
    channelRef,
    disabled,
    previewLink = false,
    draggable = false,
    dragging = false,
    onRemove,
    onDragStart,
    onDragEnd
  }: {
    attachment: TrackerAttachment;
    channelRef: string;
    disabled: boolean;
    previewLink?: boolean;
    draggable?: boolean;
    dragging?: boolean;
    onRemove: () => void;
    onDragStart?: (event: DragEvent) => void;
    onDragEnd?: (event: DragEvent) => void;
  } = $props();

  let url = $state('');
  let busy = $state(false);
  let error = $state('');
  let loadAttempt = $state(0);
  const linkedUrl = $derived(attachment.id ? '' : safeUrl(attachment.url ?? ''));
  // Never contact a third-party host just because someone opens a shared task.
  const automaticPreview = $derived(
    attachment.type === 'image' && Boolean(attachment.id || previewLink)
  );
  let preview = $derived(automaticPreview);

  function open(showPreview: boolean) {
    if (busy) return;
    preview = showPreview;
    if (!url || error) loadAttempt += 1;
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
    const attempt = loadAttempt;
    error = '';
    url = linkedUrl;
    busy = false;
    if (!id) {
      if (!linkedUrl) error = 'The attachment link is unavailable.';
      return;
    }
    if (!attempt && !automaticPreview) return;
    const controller = new AbortController();
    busy = true;
    void api<{ url: string }>(
      `/channels/${encodeURIComponent(channelRef)}/tracker/attachments/read`,
      {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({ attachment_id: id })
      }
    )
      .then((response) => {
        if (controller.signal.aborted) return;
        const resolved = safeUrl(response.url);
        if (!resolved) throw new Error('The attachment link is unavailable.');
        url = resolved;
      })
      .catch((caught) => {
        if (controller.signal.aborted) return;
        error = caught instanceof Error ? caught.message : 'Could not load the attachment.';
      })
      .finally(() => {
        if (!controller.signal.aborted) busy = false;
      });
    return () => controller.abort();
  });
</script>

<!-- eslint-disable svelte/no-navigation-without-resolve -- attachments use external URLs, not application routes -->
<div
  class="attachment"
  class:is-image={attachment.type === 'image'}
  class:draggable
  class:dragging
  role="group"
  aria-label={attachment.name}
  {draggable}
  ondragstart={onDragStart}
  ondragend={onDragEnd}
>
  {#if preview && attachment.type === 'image'}
    {#if url && !error}
      <a
        class="image-link"
        href={url}
        target="_blank"
        rel="noopener noreferrer"
        draggable="false"
        title={`Open ${attachment.name}`}
      >
        <img
          src={url}
          alt={attachment.name}
          referrerpolicy="no-referrer"
          draggable="false"
          onerror={() => (error = 'Could not load the image.')}
        />
      </a>
    {:else if busy}
      <div class="image-placeholder" role="status">Loading image…</div>
    {/if}
  {/if}
  <div class="heading">
    {#if draggable}<span class="drag-handle" aria-hidden="true" title="Drag to move">⠿</span>{/if}
    <strong title={attachment.name}
      >{attachment.name}
      {#if linkedUrl}<small>{new URL(linkedUrl).host}</small>{/if}
    </strong>
    <div class="actions">
      {#if attachment.type !== 'file' && !(attachment.type === 'image' && preview && !error)}
        <button
          type="button"
          disabled={busy || (!attachment.id && !linkedUrl)}
          onclick={() => open(Boolean(error) || !preview)}
          >{error ? 'Retry preview' : preview ? 'Hide preview' : 'Preview'}</button
        >
      {/if}
      {#if url}
        <a href={url} target="_blank" rel="noopener noreferrer" draggable="false">Open</a>
      {:else if attachment.id && !(attachment.type === 'image' && preview)}
        <button type="button" disabled={busy} onclick={() => open(false)}
          >{busy ? 'Loading…' : 'Load file'}</button
        >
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
  {#if preview && url}
    {#if attachment.type === 'video'}
      <video src={url} controls playsinline preload="metadata" aria-label={attachment.name}>
        <track kind="captions" />
      </video>
    {:else if attachment.type === 'audio'}
      <audio src={url} controls preload="metadata" aria-label={attachment.name}></audio>
    {/if}
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
</div>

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
  .attachment.is-image {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0.5rem;
  }
  .image-link {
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
  .image-placeholder {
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
  button,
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
    margin-top: 0.5rem;
  }
  audio {
    display: block;
    width: 100%;
    margin-top: 0.5rem;
  }
  p {
    margin: 0;
    color: var(--danger);
    font-size: 0.75rem;
  }
</style>
