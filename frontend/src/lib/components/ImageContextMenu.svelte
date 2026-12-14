<script lang="ts">
  import { t } from '$lib/ui/locale';
  import ContextMenu from './ContextMenu.svelte';

  let { onReport, loadImage }: { onReport?: () => void; loadImage?: () => Promise<Blob> } =
    $props();
  let menu = $state<{ x: number; y: number; trigger: HTMLElement; image: HTMLImageElement } | null>(
    null
  );
  let copying = $state(false);
  let status = $state('');

  $effect(() => {
    if (!status) return;
    const timeout = window.setTimeout(() => (status = ''), 4000);
    return () => window.clearTimeout(timeout);
  });

  export function open(event: MouseEvent, image: HTMLImageElement) {
    event.preventDefault();
    event.stopPropagation();
    const trigger = event.currentTarget as HTMLElement;
    const bounds = trigger.getBoundingClientRect();
    const pointer = event.clientX || event.clientY;
    menu = {
      x: pointer ? event.clientX : bounds.left,
      y: pointer ? event.clientY : bounds.bottom,
      trigger,
      image
    };
  }

  async function png(image: HTMLImageElement): Promise<Blob> {
    if (loadImage) {
      const bitmap = await createImageBitmap(await loadImage());
      try {
        return encodePng(bitmap, bitmap.width, bitmap.height);
      } finally {
        bitmap.close();
      }
    }
    // External previews can display without CORS. Request pixel access only when copying.
    if (new URL(image.src).origin !== location.origin) {
      const source = image.src;
      image = new Image();
      image.crossOrigin = 'anonymous';
      image.referrerPolicy = 'no-referrer';
      image.src = source;
    }
    await image.decode();
    return encodePng(image, image.naturalWidth, image.naturalHeight);
  }

  function encodePng(
    image: HTMLImageElement | ImageBitmap,
    width: number,
    height: number
  ): Promise<Blob> {
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    canvas.getContext('2d')!.drawImage(image, 0, 0);
    return new Promise((resolve, reject) =>
      canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error('PNG conversion failed'))))
    );
  }

  async function copy(image: HTMLImageElement) {
    if (copying) return;
    copying = true;
    status = '';
    try {
      if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') throw new Error();
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': png(image) })]);
      status = $t('image_copied');
    } catch {
      status = $t('ui_could_not_copy_this_image_on_this_device_9f40ad37');
    } finally {
      copying = false;
    }
  }
</script>

{#if menu}
  {@const image = menu.image}
  <ContextMenu
    x={menu.x}
    y={menu.y}
    label={$t('image_actions')}
    items={[
      {
        id: 'copy',
        label: copying ? $t('image_copying') : $t('ui_copy_image_3cb27ae0'),
        icon: 'copy',
        disabled: copying,
        onSelect: copy.bind(null, image)
      },
      ...(onReport
        ? [
            {
              id: 'report',
              label: $t('report_image'),
              icon: 'shield' as const,
              danger: true,
              onSelect: onReport
            }
          ]
        : [])
    ]}
    onClose={(restore) => {
      if (restore) menu?.trigger.focus({ preventScroll: true });
      menu = null;
    }}
  />
{/if}
{#if status}<span class="image-status" role="status">{status}</span>{/if}

<style>
  .image-status {
    font-size: 0.8rem;
    padding: 0.4rem;
    text-align: center;
  }
</style>
