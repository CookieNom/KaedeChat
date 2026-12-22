<script lang="ts">
  import { animatedMedia } from '$lib/ui/animated-media.svelte';

  let {
    src,
    alt = '',
    kind,
    hovered = false,
    class: className = ''
  }: {
    src: string;
    alt?: string;
    kind: 'guild-icon' | 'avatar' | 'member-avatar';
    hovered?: boolean;
    class?: string;
  } = $props();

  const alwaysPlay = $derived(
    kind === 'guild-icon'
      ? animatedMedia.alwaysPlayGuildIcons
      : kind === 'avatar' && animatedMedia.alwaysPlayAvatars
  );
  const playing = $derived(alwaysPlay || hovered);

  let canvasEl = $state<HTMLCanvasElement | null>(null);
  let capturedSrc = $state('');
  let canvasSupported = $state(true);

  $effect(() => {
    if (playing || !src || !canvasEl || !canvasSupported || capturedSrc === src) return;

    const targetCanvas = canvasEl;
    const targetSrc = src;
    let cancelled = false;
    const loader = new Image();
    loader.decoding = 'async';

    const paint = () => {
      if (cancelled || !targetCanvas) return;
      const width = loader.naturalWidth;
      const height = loader.naturalHeight;
      if (!width || !height) return;
      const ctx = targetCanvas.getContext('2d');
      if (!ctx) {
        canvasSupported = false;
        return;
      }
      targetCanvas.width = width;
      targetCanvas.height = height;
      ctx.clearRect(0, 0, width, height);
      ctx.drawImage(loader, 0, 0, width, height);
      capturedSrc = targetSrc;
    };

    loader.onload = () => {
      if (cancelled) return;
      if (typeof loader.decode === 'function') {
        loader.decode().then(paint, paint);
      } else {
        paint();
      }
    };
    loader.src = targetSrc;
    if (loader.complete && loader.naturalWidth > 0) {
      paint();
    }

    return () => {
      cancelled = true;
      loader.onload = null;
      loader.onerror = null;
    };
  });
</script>

{#if playing || !canvasSupported}
  <img {src} {alt} class={className || undefined} data-animated-state="playing" />
{/if}
{#if canvasSupported}
  <canvas
    bind:this={canvasEl}
    class={className || undefined}
    class:animated-asset-hidden={playing}
    data-animated-state={playing ? 'playing' : 'paused'}
    role={alt ? 'img' : undefined}
    aria-label={alt || undefined}
    aria-hidden={alt ? undefined : 'true'}
  ></canvas>
{/if}

<style>
  .animated-asset-hidden {
    display: none !important;
  }
</style>
