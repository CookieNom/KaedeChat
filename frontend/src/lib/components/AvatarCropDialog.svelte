<script lang="ts">
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import { onMount } from 'svelte';
  import { moveCrop, type NormalizedCrop } from '$lib/media/crop';
  import { inspectImageAnimation } from '$lib/media/image-prepare';
  import { detectImageFileContentType } from '$lib/media/privacy-metadata';
  import { t } from '$lib/ui/locale';

  const MIN_ZOOM = 100;
  const MAX_ZOOM = 400;

  let {
    file,
    expression,
    initialCrop,
    initialZoom,
    onSave,
    onCancel
  }: {
    file: File;
    expression?: 'emoji' | 'sticker';
    initialCrop?: NormalizedCrop;
    initialZoom?: number;
    onSave: (crop?: NormalizedCrop, zoom?: number) => void;
    onCancel: () => void;
  } = $props();

  let dialog: HTMLDialogElement;
  let url = $state('');
  let failed = $state(false);
  let originalOnly = $state(false);
  let width = $state(0),
    height = $state(0);
  let zoom = $state(MIN_ZOOM);
  const zoomPercent = $derived(
    Math.min(100, Math.max(0, Math.round(((zoom - MIN_ZOOM) / (MAX_ZOOM - MIN_ZOOM)) * 100)))
  );
  let crop = $state<NormalizedCrop>({ x: 0, y: 0, width: 1, height: 1 });
  let drag: { id: number; x: number; y: number } | null = null;

  function clampZoom(value: number): number {
    if (!Number.isFinite(value)) return MIN_ZOOM;
    return Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, Math.round(value)));
  }

  function applySquareCrop(nextZoom: number, centerX?: number, centerY?: number) {
    if (!width || !height) return;
    const clampedZoom = clampZoom(nextZoom);
    const baseSide = Math.min(width, height);
    const size = Math.max(1, Math.min(baseSide, Math.round((baseSide * 100) / clampedZoom)));
    const nextWidth = size / width;
    const nextHeight = size / height;
    const targetCenterX = centerX ?? crop.x + crop.width / 2;
    const targetCenterY = centerY ?? crop.y + crop.height / 2;
    zoom = clampedZoom;
    crop = moveCrop(
      {
        x: targetCenterX - nextWidth / 2,
        y: targetCenterY - nextHeight / 2,
        width: nextWidth,
        height: nextHeight
      },
      0,
      0
    );
  }

  function restoreInitialCrop() {
    if (!width || !height) return;
    if (
      initialCrop &&
      Number.isFinite(initialCrop.x) &&
      Number.isFinite(initialCrop.y) &&
      Number.isFinite(initialCrop.width) &&
      Number.isFinite(initialCrop.height) &&
      initialCrop.width > 0 &&
      initialCrop.height > 0
    ) {
      const baseSide = Math.min(width, height);
      const cropSide = Math.min(initialCrop.width * width, initialCrop.height * height);
      const derivedZoom = cropSide > 0 ? (baseSide * 100) / cropSide : MIN_ZOOM;
      const targetZoom =
        typeof initialZoom === 'number' && Number.isFinite(initialZoom) ? initialZoom : derivedZoom;
      applySquareCrop(
        targetZoom,
        initialCrop.x + initialCrop.width / 2,
        initialCrop.y + initialCrop.height / 2
      );
      return;
    }
    if (typeof initialZoom === 'number' && Number.isFinite(initialZoom)) {
      applySquareCrop(initialZoom, 0.5, 0.5);
      return;
    }
    applySquareCrop(MIN_ZOOM, 0.5, 0.5);
  }

  onMount(() => {
    dialog.showModal();
    const source = URL.createObjectURL(file);
    async function load() {
      const type = await detectImageFileContentType(file);
      if (!['image/jpeg', 'image/png', 'image/webp', 'image/gif'].includes(type)) throw new Error();
      originalOnly =
        !expression && type !== 'image/gif' && (await inspectImageAnimation(file, type)).animated;
      url = source;
    }
    void load().catch(() => (failed = true));
    return () => {
      dialog.close();
      URL.revokeObjectURL(source);
    };
  });

  function setZoom(value: number) {
    applySquareCrop(value);
  }

  function pan(dx: number, dy: number) {
    crop = moveCrop(crop, -dx * crop.width, -dy * crop.height);
  }

  function keydown(event: KeyboardEvent) {
    const step = event.shiftKey ? 0.1 : 0.02;
    switch (event.key) {
      case 'ArrowRight':
        pan(step, 0);
        break;
      case 'ArrowLeft':
        pan(-step, 0);
        break;
      case 'ArrowDown':
        pan(0, step);
        break;
      case 'ArrowUp':
        pan(0, -step);
        break;
      default:
        return;
    }
    event.preventDefault();
  }
</script>

<dialog
  {@attach dismissOnBackdrop}
  bind:this={dialog}
  class="action-dialog"
  aria-labelledby="avatar-title"
  oncancel={onCancel}
>
  <form
    onsubmit={(event) => {
      event.preventDefault();
      if (width && !failed)
        onSave(originalOnly ? undefined : crop, originalOnly ? undefined : zoom);
    }}
  >
    <header>
      <h2 id="avatar-title">
        {expression
          ? $t('expression_crop')
          : originalOnly
            ? $t('ui_change_avatar_732392ee')
            : $t('avatar_crop_title')}
      </h2>
    </header>
    {#if failed}
      <p role="alert">{$t('ui_choose_a_png_jpeg_gif_or_webp_image_4cef2205')}</p>
    {:else}
      {#if !width}<p role="status">{$t('ui_loading_ba3bbbe1')}</p>{/if}
      {#if url}
        <div
          class="preview"
          class:square={Boolean(expression)}
          class:original={originalOnly}
          class:loading={!width}
        >
          <img
            src={url}
            alt=""
            draggable="false"
            style:width={100 / crop.width + '%'}
            style:height={100 / crop.height + '%'}
            style:left={(-100 * crop.x) / crop.width + '%'}
            style:top={(-100 * crop.y) / crop.height + '%'}
            onload={(event) => {
              if (!(event.currentTarget instanceof HTMLImageElement)) return;
              width = event.currentTarget.naturalWidth;
              height = event.currentTarget.naturalHeight;
              if (!originalOnly) restoreInitialCrop();
            }}
            onerror={() => (failed = true)}
          />
          {#if !originalOnly && width && (crop.width < 1 || crop.height < 1)}
            <button
              type="button"
              class="move"
              aria-label={$t('ui_crop_selection_drag_to_move_or_use_the_arrow__b25c1380')}
              onkeydown={keydown}
              onpointerdown={(event) => {
                if (!event.isPrimary || event.button !== 0) return;
                event.currentTarget.setPointerCapture(event.pointerId);
                drag = { id: event.pointerId, x: event.clientX, y: event.clientY };
              }}
              onpointermove={(event) => {
                if (drag?.id !== event.pointerId) return;
                const side = event.currentTarget.clientWidth;
                if (!side) return;
                pan((event.clientX - drag.x) / side, (event.clientY - drag.y) / side);
                drag.x = event.clientX;
                drag.y = event.clientY;
              }}
              onlostpointercapture={() => (drag = null)}
            ></button>
          {/if}
        </div>
      {/if}
      {#if width}
        {#if originalOnly}
          <p>{$t('avatar_original_animation')}</p>
        {:else}
          <p>{expression ? $t('expression_crop_hint') : $t('avatar_crop_hint')}</p>
          <label
            >{$t('avatar_zoom')}
            <input
              type="range"
              min="0"
              max="100"
              value={zoomPercent}
              oninput={(event) =>
                setZoom(
                  MIN_ZOOM + (event.currentTarget.valueAsNumber / 100) * (MAX_ZOOM - MIN_ZOOM)
                )}
            />
            <span>{zoomPercent}%</span>
          </label>
        {/if}
      {/if}
    {/if}
    <footer>
      <button class="secondary-button" type="button" onclick={onCancel}
        >{$t('ui_cancel_19766ed6')}</button
      >
      <button class="primary-button" disabled={!width || failed}
        >{expression ? $t('expression_apply_crop') : $t('avatar_save')}</button
      >
    </footer>
  </form>
</dialog>

<style>
  dialog.action-dialog {
    width: min(402px, calc(100vw - 24px));
    max-height: calc(100dvh - 24px);
    overflow: auto;
  }
  .action-dialog form {
    padding: clamp(14px, 4vw, 22px);
    gap: 12px;
  }
  h2 {
    font-size: 1.25rem;
  }
  p {
    margin: 0;
    color: var(--text-soft);
    font-size: 0.875rem;
    text-align: center;
  }
  .preview {
    position: relative;
    isolation: isolate;
    width: min(100%, max(160px, calc(100dvh - 274px)));
    margin: auto;
    aspect-ratio: 1;
    overflow: hidden;
    background: var(--surface-subtle);
    border-radius: 8px;
  }
  .loading {
    display: none;
  }
  img {
    position: absolute;
    max-width: none;
    max-height: none;
    user-select: none;
  }
  .original img {
    object-fit: contain;
  }
  .preview:not(.original, .square)::after {
    content: '';
    position: absolute;
    inset: 0;
    border-radius: 50%;
    border: 1px solid #fffc;
    box-shadow: 0 0 0 100vmax #080b1880;
    pointer-events: none;
  }
  .move {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    padding: 0;
    border: 0;
    background: transparent;
    cursor: grab;
    touch-action: none;
    outline-offset: -3px;
  }
  .move:active {
    cursor: grabbing;
  }
  label {
    display: flex;
    align-items: center;
    gap: 12px;
    font-size: 0.9rem;
  }
  input[type='range'] {
    min-width: 0;
    flex: 1;
    accent-color: var(--accent);
    height: 36px;
    padding: 0;
    cursor: pointer;
  }
  span {
    font-variant-numeric: tabular-nums;
  }
</style>
