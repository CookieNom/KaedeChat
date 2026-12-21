<script lang="ts">
  import { t } from '$lib/ui/locale';
  import { authenticatedMedia, type AuthenticatedMediaSource } from '$lib/media/authenticated';
  import Icon from './Icon.svelte';
  import { mediaPreferences, MiB } from '$lib/chat/media-budget';
  import { onCacheReset, setMediaPreferences } from '$lib/chat/device-cache';
  import type { VideoPosition } from '$lib/media/video-copy';
  import HevcPlayer from './HevcPlayer.svelte';
  import { isNativeDesktop } from '$lib/platform/native';
  import { prepareVideo, preparedPlayback, queueVideoPreparation } from '$lib/media/prepare-video';
  import {
    mediaReference,
    onMediaRevoked,
    createMediaObjectURL,
    revokeMediaObjectURL
  } from '$lib/media/content-revocation';
  import type { HevcClip } from '$lib/media/hevc';
  import { onDestroy } from 'svelte';

  let {
    authenticated,
    optimized,
    sourceQuality = false,
    onSourceFallback,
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
    optimized?: AuthenticatedMediaSource;
    sourceQuality?: boolean;
    onSourceFallback?: () => void;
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

  let clip = $state.raw<HevcClip | null>(null);
  let probe: ((failed: boolean) => boolean) | undefined;
  let checking = false;
  let retryVvc = $state<(() => void) | null>(null);
  let enabling = $state(false);
  let saveFailed = $state(false);

  let vvcEnabled = $state(false);

  $effect(() => {
    if (!retryVvc) return;
    const refresh = () => {
      vvcEnabled = mediaPreferences().vvc;
      if (vvcEnabled) saveFailed = false;
    };
    refresh();
    const unsubscribe = onCacheReset(refresh);
    return () => {
      unsubscribe();
    };
  });

  async function enableVvc() {
    const retry = retryVvc;
    if (!retry || enabling) return;
    enabling = true;
    saveFailed = false;
    try {
      const prefs = mediaPreferences();
      if (!prefs.vvc) await setMediaPreferences({ ...prefs, vvc: true });
    } catch {
      // Saving the preference can succeed even if subsequent cache trimming fails.
    } finally {
      enabling = false;
    }
    if (retryVvc !== retry) return;
    if (!mediaPreferences().vvc) {
      saveFailed = true;
      return;
    }
    retryVvc = null;
    retry();
  }
  let video: HTMLVideoElement;
  let software = $state<HevcPlayer>();
  let restore = $state.raw<VideoPosition>();
  let failedCopy = $state('');
  const useCopy = $derived(optimized && !sourceQuality && failedCopy !== optimized.path);
  const selected = $derived(useCopy ? optimized : authenticated);

  function fallbackToSource() {
    if (!optimized || !useCopy) return false;
    failedCopy = optimized.path;
    onSourceFallback?.();
    return true;
  }
  $effect(() => {
    if (sourceQuality) failedCopy = '';
  });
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
    if (checking || clip) return;
    // A WebView without HEVC support may accept the AAC track alone.
    if (target.videoWidth === 0 && (fallbackToSource() || probe?.(true))) return;
    if (restore) {
      const snapshot = restore;
      restore = undefined;
      target.muted = snapshot.muted;
      target.volume = snapshot.volume;
      target.currentTime = Math.min(snapshot.position, target.duration || snapshot.position);
      if (snapshot.playing) void target.play().catch(() => {});
    }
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
    if (fallbackToSource()) return;
    if (!(event.currentTarget as HTMLVideoElement).dataset.mediaError && probe?.(true)) return;
    clip = null;
    if (onerror) {
      onerror(event);
      return;
    }
    const target = event.currentTarget as HTMLVideoElement;
    fallbackError = target.dataset.mediaErrorMessage || $t('ui_media_unavailable_3d434618');
  }

  interface SourceParams {
    originalPath?: string;
    serverCopy?: boolean;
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
    let cleanup: (() => void) | undefined;
    let activeKey = '';
    let originalPath: string | undefined;

    function apply(next: SourceParams) {
      const nextKey = sourceIdentity(next);
      // A message update can replace the source object during playback.
      if (nextKey === activeKey) return;
      // A live derivative switch keeps the current playhead. Never carry a
      // position across different attachments, including recycled chat rows.
      if (next.originalPath && originalPath === next.originalPath) {
        restore = software?.snapshot() ??
          restore ?? {
            position: node.currentTime || 0,
            playing: !node.paused && !node.ended,
            muted: node.muted,
            volume: node.volume
          };
      } else restore = undefined;
      originalPath = next.originalPath;
      cleanup?.();
      node.removeAttribute('data-media-error');
      node.removeAttribute('data-media-error-message');
      activeKey = nextKey;
      retryVvc = null;
      saveFailed = false;
      clearMetadataTimer();
      ready = false;
      fallbackError = '';

      const controller = new AbortController();
      const path = next.authenticated?.path ?? next.src;
      const playable =
        next.authenticated?.contentType.startsWith('video/') || next.src?.startsWith('blob:');
      let preparedUrl = '';

      checking = false;
      let attempted = false;
      const fail = () => {
        if (controller.signal.aborted) return;
        controller.abort();
        retryVvc = null;
        node.pause();
        node.removeAttribute('src');
        clip = null;
        node.dataset.mediaError = 'true';
        node.dispatchEvent(new Event('error'));
      };
      const unsubscribe = onMediaRevoked((refs) => {
        if (path && refs.has(mediaReference(path) ?? '') && (clip || checking || preparedUrl))
          fail();
      });
      cleanup = () => {
        controller.abort();
        unsubscribe();
        if (preparedUrl) revokeMediaObjectURL(preparedUrl);
        clip?.dispose();
        authHandle?.destroy();
        authHandle = null;
        node.pause();
        node.removeAttribute('src');
        clip = null;
        probe = undefined;
      };
      probe = (failed) => {
        if (!playable || !path || controller.signal.aborted) return false;
        if (checking) return true;
        if (preparedUrl) {
          revokeMediaObjectURL(preparedUrl);
          preparedUrl = '';
          node.removeAttribute('src');
          startOriginal();
          return true;
        }
        if (attempted || clip) return false;
        checking = true;
        attempted = failed;
        clearMetadataTimer();
        ready = false;
        node.pause();
        const original = node.src.startsWith('blob:') ? node.src : path;
        const retry = () => {
          if (controller.signal.aborted) return;
          checking = false;
          if (failed) fail();
          else standard();
        };
        const fallback = async () => {
          const { openHevc } = await import('$lib/media/hevc');
          const result = failed
            ? await openHevc(original, next.authenticated?.size, controller.signal)
            : await openHevc(original, next.authenticated?.size, controller.signal, true);
          if (controller.signal.aborted) return;
          if (result === 'vvc-disabled') {
            node.removeAttribute('src');
            retryVvc = () => void fallback().catch(retry);
            return;
          }
          if (!result) {
            retry();
            return;
          }
          // Only queue clips confirmed to need software playback.
          if (next.authenticated && !next.serverCopy) queueVideoPreparation(path);
          checking = false;
          node.removeAttribute('src');
          node.load();
          clip = result;
        };
        void fallback().catch(retry);
        return true;
      };
      // Preparing a clip retires the original from the device cache. Look up
      // an authorized playback copy before issuing any original media requests.
      const cached =
        next.authenticated && !next.serverCopy && playable
          ? preparedPlayback(next.authenticated.path)
          : null;
      if (cached) {
        checking = true;
        void cached
          .then((blob) => {
            if (controller.signal.aborted) return;
            checking = false;
            if (!blob) return startOriginal();
            preparedUrl = createMediaObjectURL(blob);
            node.src = preparedUrl;
            node.load();
            armManualPlayback();
          })
          .catch(() => {
            if (controller.signal.aborted) return;
            checking = false;
            startOriginal();
          });
      } else startOriginal();

      function startOriginal() {
        // Probe large files before downloading them on desktops without HEVC.
        // For small clips, use one local blob for both native playback and
        // fallback, avoiding a separate range probe for ordinary H.264 MOVs.
        if (
          !next.authenticated?.path.endsWith('/h264') &&
          isNativeDesktop() &&
          next.authenticated?.size &&
          next.authenticated.size > 8 * MiB &&
          ['video/mp4', 'video/quicktime', 'video/x-m4v'].includes(
            next.authenticated.contentType
          ) &&
          !node.canPlayType('video/mp4; codecs="hvc1.1.6.L93.B0"') &&
          probe?.(false)
        )
          return;
        standard();
      }

      function standard() {
        if (next.authenticated) {
          authHandle = authenticatedMedia(node, next.authenticated);
        } else {
          if (next.src) {
            node.src = next.src;
          } else {
            node.removeAttribute('src');
          }
          node.load();
        }

        armManualPlayback();
      }

      function armManualPlayback() {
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
    }

    apply(initial);

    return {
      update(next: SourceParams) {
        apply(next);
      },
      destroy() {
        cleanup?.();
      }
    };
  }

  onDestroy(() => {
    clearMetadataTimer();
  });
</script>

<div
  use:prepareVideo={optimized ? null : authenticated}
  class={`video-player ${variant} ${className}`.trim()}
  class:full-width={fullWidth}
  class:is-ready={ready}
  style:--video-max-width={`${maxWidth}px`}
  style:--video-max-height={`${maxHeight}px`}
  style:--video-radius={radius}
>
  {#if retryVvc}
    <div class="vvc-notice">
      <span class="vvc-icon" aria-hidden="true"><Icon name="video" size={21} /></span>
      <strong>{$t('vvc_disabled_title')}</strong>
      {#if !vvcEnabled}<span>{$t('vvc_disabled_help')}</span>{/if}
      {#if saveFailed}<span role="alert">{$t('vvc_save_failed')}</span>{/if}
      <button type="button" class="primary-button" disabled={enabling} onclick={enableVvc}>
        {enabling ? $t('ui_enabling_e22c2423') : vvcEnabled ? $t('vvc_load') : $t('vvc_enable')}
      </button>
    </div>
  {:else if fallbackError}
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
  {#if clip}
    <div class="decoded" class:pending={!ready}>
      <HevcPlayer
        bind:this={software}
        initialPlayback={restore}
        viewer={variant === 'viewer'}
        {clip}
        {label}
        onready={() => {
          restore = undefined;
          markReady();
        }}
        onfailure={() => {
          video.dataset.mediaError = 'true';
          video.dispatchEvent(new Event('error'));
        }}
      />
    </div>
  {/if}
  <video
    bind:this={video}
    hidden={!!clip}
    class:is-loading={!ready || Boolean(fallbackError) || !!clip}
    use:videoSource={{
      authenticated: selected,
      originalPath: authenticated?.path,
      serverCopy: !!optimized,
      src
    }}
    onloadedmetadata={handleLoadedMetadata}
    onloadeddata={() => {
      if (!checking && !clip) markReady();
    }}
    oncanplay={() => {
      if (!checking && !clip) markReady();
    }}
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

  .decoded {
    max-width: 100%;
    max-height: 100%;
    min-width: 0;
  }
  .decoded.pending {
    position: absolute;
    visibility: hidden;
  }
  video[hidden] {
    display: none;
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

  .vvc-notice {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 0.5rem;
    box-sizing: border-box;
    width: min(22rem, 100%);
    max-height: 100%;
    overflow: auto;
    padding: 1rem;
    border: 1px solid var(--line);
    border-radius: var(--video-radius, var(--radius-md));
    background: var(--surface);
    color: var(--text-muted);
    font-size: 0.875rem;
    line-height: 1.45;
    text-align: left;
    white-space: normal;
  }
  .vvc-notice strong {
    color: var(--text);
    font-size: 1rem;
  }
  .vvc-icon {
    display: grid;
    place-items: center;
    width: 2.5rem;
    min-height: 2.5rem;
    border-radius: 50%;
    color: var(--accent);
    background: color-mix(in srgb, var(--accent) 14%, transparent);
  }
  .vvc-notice button {
    min-height: 2.75rem;
    margin-top: 0.25rem;
  }
  .vvc-notice [role='alert'] {
    color: var(--danger);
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
