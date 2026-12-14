<script lang="ts">
  import { t } from '$lib/ui/locale';
  import { authenticatedMedia, type AuthenticatedMediaSource } from '$lib/media/authenticated';
  import { onDestroy } from 'svelte';

  let {
    authenticated,
    src,
    label = '',
    variant = 'inline',
    width = null,
    height = null,
    maxWidth = 520,
    maxHeight = 380,
    fullWidth = false,
    radius,
    class: className = '',
    onerror
  }: {
    authenticated?: AuthenticatedMediaSource;
    src?: string;
    label?: string;
    variant?: 'inline' | 'viewer';
    width?: number | null;
    height?: number | null;
    maxWidth?: number;
    maxHeight?: number;
    fullWidth?: boolean;
    radius?: string;
    class?: string;
    onerror?: (event: Event) => void;
  } = $props();

  let ready = $state(false);
  let fallbackError = $state('');
  let metadataTimer: ReturnType<typeof setTimeout> | null = null;

  const placeholderBox = $derived.by(() => {
    if (
      typeof width === 'number' &&
      typeof height === 'number' &&
      Number.isFinite(width) &&
      Number.isFinite(height) &&
      width > 0 &&
      height > 0
    ) {
      const scale = Math.min(1, maxWidth / width, maxHeight / height);
      return {
        width: Math.max(220, Math.round(width * scale)),
        height: Math.max(136, Math.round(height * scale))
      };
    }
    const defaultWidth = Math.min(360, maxWidth);
    const defaultHeight = Math.min(maxHeight, Math.max(140, Math.round((defaultWidth * 9) / 16)));
    return { width: defaultWidth, height: defaultHeight };
  });

  const loadingAriaLabel = $derived(
    label.trim()
      ? $t('ui_loading_value0_e87d0f13', { value0: label.trim() })
      : $t('ui_loading_ba3bbbe1')
  );

  function clearMetadataTimer(): void {
    if (metadataTimer !== null) {
      clearTimeout(metadataTimer);
      metadataTimer = null;
    }
  }

  function markReady(): void {
    clearMetadataTimer();
    fallbackError = '';
    ready = true;
  }

  function handleLoadedMetadata(event: Event): void {
    const target = event.currentTarget as HTMLVideoElement;
    if (target.readyState >= 2) {
      markReady();
      return;
    }
    clearMetadataTimer();
    metadataTimer = setTimeout(() => {
      metadataTimer = null;
      if (target.readyState >= 1 && !target.error) {
        fallbackError = '';
        ready = true;
      }
    }, 250);
  }

  function handleError(event: Event): void {
    clearMetadataTimer();
    if (onerror) {
      onerror(event);
      return;
    }
    const target = event.currentTarget as HTMLVideoElement;
    fallbackError = target.dataset.mediaErrorMessage || $t('ui_media_unavailable_3d434618');
  }

  interface SourceParams {
    authenticated?: AuthenticatedMediaSource;
    src?: string;
  }

  function sourceIdentity(params: SourceParams): string {
    if (params.authenticated) {
      return `auth:${params.authenticated.path}:${params.authenticated.contentType}`;
    }
    return `src:${params.src ?? ''}`;
  }

  function videoSource(node: HTMLVideoElement, initial: SourceParams) {
    let authHandle: ReturnType<typeof authenticatedMedia> | null = null;
    let activeKey = '';

    function apply(next: SourceParams) {
      const nextKey = sourceIdentity(next);
      // A message update can replace the source object during playback.
      if (nextKey === activeKey) return;
      activeKey = nextKey;
      clearMetadataTimer();
      ready = false;
      fallbackError = '';

      if (next.authenticated) {
        if (authHandle) {
          authHandle.update(next.authenticated);
        } else {
          authHandle = authenticatedMedia(node, next.authenticated);
        }
      } else {
        authHandle?.destroy();
        authHandle = null;
        if (next.src) {
          node.src = next.src;
        } else {
          node.removeAttribute('src');
        }
        node.load();
      }

      if (node.readyState >= 2) {
        markReady();
      } else if (!node.error) {
        // Some mobile browsers defer even metadata until the user taps Play.
        // Don't leave those users with an indefinite spinner and no controls.
        metadataTimer = setTimeout(() => {
          if (node.hasAttribute('src') && !node.error) markReady();
        }, 4000);
      }
    }

    apply(initial);

    return {
      update(next: SourceParams) {
        apply(next);
      },
      destroy() {
        authHandle?.destroy();
        authHandle = null;
      }
    };
  }

  onDestroy(() => {
    clearMetadataTimer();
  });
</script>

<div
  class={`video-player ${variant} ${className}`.trim()}
  class:full-width={fullWidth}
  class:is-ready={ready}
  style:--video-max-width={`${maxWidth}px`}
  style:--video-max-height={`${maxHeight}px`}
  style:--video-radius={radius}
>
  {#if fallbackError}
    <div
      class="video-fallback-error"
      role="alert"
      style:width={variant === 'inline' && !fullWidth ? `${placeholderBox.width}px` : undefined}
    >
      <span>{fallbackError}</span>
    </div>
  {:else if !ready}
    <div
      class="video-loading"
      role="status"
      aria-live="polite"
      aria-label={loadingAriaLabel}
      style:width={variant === 'inline'
        ? fullWidth
          ? '100%'
          : `${placeholderBox.width}px`
        : undefined}
      style:aspect-ratio={variant === 'inline'
        ? `${placeholderBox.width} / ${placeholderBox.height}`
        : undefined}
    >
      <span class="video-loading-spinner" aria-hidden="true"></span>
      <span class="video-loading-label">{$t('ui_loading_ba3bbbe1')}</span>
    </div>
  {/if}
  <video
    class:is-loading={!ready || Boolean(fallbackError)}
    use:videoSource={{ authenticated, src }}
    onloadedmetadata={handleLoadedMetadata}
    onloadeddata={markReady}
    oncanplay={markReady}
    onerror={handleError}
    controls={ready && !fallbackError}
    playsinline
    preload="metadata"
    aria-label={label || undefined}
  >
    <track kind="captions" />
  </video>
</div>

<style>
  .video-player {
    position: relative;
    min-width: 0;
    min-height: 0;
  }

  .video-player.inline {
    width: fit-content;
    max-width: min(var(--video-max-width, 520px), 100%);
  }

  .video-player.inline.full-width {
    width: 100%;
    max-width: 100%;
  }

  .video-player.viewer {
    display: grid;
    width: 100%;
    height: 100%;
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: minmax(0, 1fr);
    place-items: center;
  }

  .video-loading {
    display: flex;
    box-sizing: border-box;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 0.6rem;
    padding: 1.25rem;
    text-align: center;
    user-select: none;
  }

  .video-player.inline .video-loading {
    max-width: 100%;
    min-height: 136px;
    max-height: var(--video-max-height, 380px);
    border: 1px solid var(--line);
    border-radius: var(--video-radius, var(--radius-md));
    color: var(--text-muted);
    background: var(--surface-subtle);
  }

  .video-player.inline.full-width .video-loading {
    border: 0;
  }

  .video-player.viewer .video-loading {
    color: rgb(255 255 255 / 74%);
  }

  .video-loading-spinner {
    width: 28px;
    height: 28px;
    flex: 0 0 auto;
    border: 3px solid var(--line);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: video-spin 0.8s linear infinite;
  }

  .video-player.viewer .video-loading-spinner {
    width: 38px;
    height: 38px;
    border-color: rgb(255 255 255 / 18%);
    border-top-color: color-mix(in srgb, var(--accent) 88%, white);
  }

  .video-loading-label {
    font-size: 0.78rem;
    font-weight: var(--weight-medium, 500);
    line-height: 1.3;
  }

  .video-player.viewer .video-loading-label {
    font-size: 0.84rem;
  }

  video {
    display: block;
    background: #000;
  }

  .video-player.inline video {
    width: auto;
    height: auto;
    max-width: 100%;
    max-height: var(--video-max-height, 380px);
    border-radius: var(--video-radius, var(--radius-md));
    background: #000;
  }

  .video-player.inline.full-width video {
    width: 100%;
    object-fit: contain;
  }

  .video-player.viewer video {
    width: auto;
    height: auto;
    max-width: 100%;
    max-height: 100%;
    min-width: 0;
    min-height: 0;
    border-radius: var(--video-radius, 8px);
    background: #000;
    object-fit: contain;
  }

  video.is-loading {
    position: absolute;
    inset: 0;
    width: 1px !important;
    height: 1px !important;
    overflow: hidden;
    opacity: 0;
    pointer-events: none;
  }

  .video-fallback-error {
    display: flex;
    box-sizing: border-box;
    max-width: 100%;
    min-height: 72px;
    align-items: center;
    justify-content: center;
    border: 1px solid color-mix(in srgb, var(--danger) 55%, var(--line));
    border-radius: var(--video-radius, var(--radius-md));
    padding: 0.75rem 1rem;
    color: var(--danger);
    background: var(--surface-subtle);
    font-size: 0.78rem;
    text-align: center;
  }

  @keyframes video-spin {
    to {
      transform: rotate(360deg);
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .video-loading-spinner {
      animation: none;
    }
  }
</style>
