<script lang="ts">
  import { t } from '$lib/ui/locale';

  import { userErrorMessage } from '$lib/api/client';
  import {
    loadLinkPreview,
    peekCachedLinkPreview,
    type LinkPreview as Preview
  } from '$lib/chat/link-previews';
  import { spotifyEmbedUrl } from '$lib/chat/links';
  import { authenticatedMedia, isSafeSameOriginMediaPath } from '$lib/media/authenticated';
  import VideoPlayer from './VideoPlayer.svelte';

  let {
    url,
    mediaOnly = false,
    compactMedia = false
  }: { url: string; mediaOnly?: boolean; compactMedia?: boolean } = $props();
  let preview = $state<Preview | null>(null);
  let loadError = $state('');
  let loading = $state(false);
  let mediaFailed = $state(false);
  let loadAttempt = $state(0);
  const spotifyUrl = $derived(!mediaOnly && !compactMedia ? spotifyEmbedUrl(url) : null);
  const playerUrl = $derived(
    spotifyUrl || (!mediaOnly && !compactMedia && preview ? spotifyEmbedUrl(preview.url) : null)
  );
  const hasUsableMedia = $derived(
    Boolean(
      preview &&
      !mediaFailed &&
      isSafeSameOriginMediaPath(preview.media_url) &&
      (preview.media_type === 'image' || preview.media_type === 'video')
    )
  );
  const hasTextSummary = $derived(Boolean(preview && (preview.title || preview.description)));

  $effect(() => {
    const target = url;
    const attempt = loadAttempt;
    const controller = new AbortController();
    loadError = '';
    mediaFailed = false;
    if (spotifyUrl) {
      preview = null;
      loading = false;
      return () => controller.abort();
    }
    const cached = attempt === 0 ? peekCachedLinkPreview(target) : null;
    if (cached) {
      preview = cached.kind === 'ok' ? cached.preview : null;
      loading = false;
      return () => controller.abort();
    }
    preview = null;
    loading = true;
    void loadLinkPreview(target, controller.signal, { force: attempt > 0 })
      .then((outcome) => {
        if (!controller.signal.aborted && target === url) {
          preview = outcome.kind === 'ok' ? outcome.preview : null;
          loading = false;
        }
      })
      .catch((caught) => {
        if (!controller.signal.aborted && target === url) {
          loading = false;
          loadError = userErrorMessage(
            caught,
            $t('ui_could_not_load_this_link_preview_open_the_lin_02e6a4d3')
          );
        }
      });
    return () => controller.abort();
  });
</script>

<!-- eslint-disable svelte/no-navigation-without-resolve -- preview destinations are external URLs returned by the API -->
{#if playerUrl}
  <iframe
    class="spotify-player"
    src={playerUrl}
    title="Spotify"
    width="100%"
    height="152"
    loading="lazy"
    allow="autoplay; clipboard-write; encrypted-media; fullscreen; picture-in-picture"
    allowfullscreen
  ></iframe>
{:else if loadError && !mediaOnly && !compactMedia}
  <aside class="link-preview link-preview-error" role="alert">
    <p>{loadError}</p>
    <div>
      <a data-shopping-link href={url} target="_blank" rel="noopener noreferrer nofollow"
        >{$t('ui_open_link_aab63f85')}</a
      >
      <button type="button" disabled={loading} onclick={() => (loadAttempt += 1)}
        >{$t('ui_try_again_d8b8392e')}</button
      >
    </div>
  </aside>
{:else if preview && compactMedia && hasUsableMedia && preview.media_type === 'image' && isSafeSameOriginMediaPath(preview.media_url)}
  <img
    class="compact-media"
    use:authenticatedMedia={{ path: preview.media_url, contentType: '' }}
    onerror={() => (mediaFailed = true)}
    alt=""
    loading="lazy"
  />
{:else if preview && mediaOnly && hasUsableMedia && isSafeSameOriginMediaPath(preview.media_url)}
  {#if preview.media_type === 'image'}
    <img
      class="media-only"
      use:authenticatedMedia={{ path: preview.media_url, contentType: '' }}
      onerror={() => (mediaFailed = true)}
      alt=""
      loading="lazy"
    />
  {:else if preview.media_type === 'video'}
    <VideoPlayer
      class="media-only-video"
      authenticated={{ path: preview.media_url, contentType: '' }}
      maxWidth={520}
      maxHeight={420}
      radius="6px"
      label={preview.title ?? ''}
    />
  {/if}
{:else if preview && (hasUsableMedia || hasTextSummary)}
  {@const isMediaCard = !preview.title && !preview.description && hasUsableMedia}
  <article
    class="link-preview"
    class:media-card={isMediaCard}
    class:summary={hasTextSummary && !(hasUsableMedia && preview.media_type === 'video')}
  >
    {#if hasUsableMedia && preview.media_type === 'image' && isSafeSameOriginMediaPath(preview.media_url)}
      <a
        data-shopping-link={preview.url === url ? true : undefined}
        href={preview.url}
        target="_blank"
        rel="noopener noreferrer nofollow"
      >
        <img
          use:authenticatedMedia={{ path: preview.media_url, contentType: '' }}
          onerror={() => (mediaFailed = true)}
          alt=""
          loading="lazy"
        />
      </a>
    {:else if hasUsableMedia && preview.media_type === 'video' && isSafeSameOriginMediaPath(preview.media_url)}
      <VideoPlayer
        authenticated={{ path: preview.media_url, contentType: '' }}
        fullWidth={!isMediaCard}
        maxWidth={520}
        maxHeight={isMediaCard ? 380 : 340}
        radius="0px"
        label={preview.title ?? ''}
      />
    {/if}
    {#if hasTextSummary}
      <div>
        {#if preview.site_name}<small>{preview.site_name}</small>{/if}
        {#if preview.title}
          <a
            data-shopping-link={preview.url === url ? true : undefined}
            href={preview.url}
            target="_blank"
            rel="noopener noreferrer nofollow">{preview.title}</a
          >
        {/if}
        {#if preview.description}<p>{preview.description}</p>{/if}
      </div>
    {/if}
  </article>
{/if}

<style>
  .spotify-player {
    display: block;
    width: min(520px, 100%);
    height: 152px;
    margin-top: 9px;
    border: 0;
    border-radius: 12px;
  }
  .link-preview {
    display: grid;
    width: min(520px, 100%);
    max-height: 520px;
    overflow: hidden;
    margin-top: 9px;
    border: 1px solid var(--line);
    border-left: 4px solid var(--accent);
    border-radius: 13px;
    background: var(--surface-raised);
    box-shadow: 0 8px 24px rgb(0 0 0 / 12%);
  }
  .link-preview > a {
    display: block;
    min-width: 0;
    overflow: hidden;
  }
  .link-preview.summary {
    box-sizing: border-box;
    width: min(460px, 100%);
    margin-top: 5px;
    padding: 10px 12px;
    border-radius: 6px;
    box-shadow: none;
    display: flex;
    flex-direction: row-reverse;
    align-items: flex-start;
    gap: 12px;
  }
  .summary > a {
    flex: 0 0 min(112px, 30%);
    border-radius: 5px;
  }
  .link-preview.summary > div {
    flex: 1;
    min-width: 0;
    padding: 0;
    overflow-wrap: anywhere;
  }
  .summary small,
  .link-preview.summary > div > a {
    display: -webkit-box;
    overflow: hidden;
    -webkit-box-orient: vertical;
    -webkit-line-clamp: 2;
    line-clamp: 2;
  }
  .summary small {
    -webkit-line-clamp: 1;
    line-clamp: 1;
  }
  .link-preview.summary > div > a {
    color: var(--accent);
    font-size: 1rem;
  }
  .summary p {
    font-size: 0.875rem;
  }
  .link-preview.media-card {
    width: fit-content;
    max-width: min(520px, 100%);
  }
  .link-preview img {
    display: block;
    width: 100%;
    height: auto;
    max-height: 340px;
    object-fit: contain;
    background: rgb(0 0 0 / 20%);
  }
  .summary img {
    max-height: 112px;
    background: transparent;
  }
  .link-preview.media-card img {
    width: auto;
    height: auto;
    max-width: 100%;
    max-height: 380px;
    object-fit: fill;
    background: transparent;
  }
  .media-only,
  :global(.media-only-video) {
    margin-top: 10px;
  }
  .media-only {
    display: block;
    width: auto;
    height: auto;
    max-width: 100%;
    max-height: 420px;
    border-radius: 6px;
  }
  .compact-media {
    display: block;
    width: 100%;
    height: 100%;
    border-radius: inherit;
    object-fit: cover;
  }
  .link-preview > div {
    display: grid;
    gap: 5px;
    padding: 12px 14px 14px;
  }
  small {
    color: var(--text-muted);
    font-size: 0.7rem;
    text-transform: uppercase;
    letter-spacing: 0.06em;
  }
  .link-preview > div > a {
    color: var(--text-strong);
    font-weight: var(--weight-bold);
    line-height: 1.25;
    text-decoration: none;
  }
  .link-preview > div > a:hover {
    text-decoration: underline;
  }
  p {
    display: -webkit-box;
    overflow: hidden;
    margin: 0;
    color: var(--text-muted);
    line-height: 1.35;
    -webkit-box-orient: vertical;
    -webkit-line-clamp: 3;
    line-clamp: 3;
  }
  .link-preview-error {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 12px 14px;
    border-left-color: var(--danger);
  }
  .link-preview-error > div {
    display: flex;
    flex: 0 0 auto;
    align-items: center;
    gap: 8px;
    padding: 0;
  }
</style>
