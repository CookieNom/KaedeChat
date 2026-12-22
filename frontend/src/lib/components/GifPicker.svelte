<script lang="ts">
  import { uploadedGifs, type UploadedGif } from '$lib/chat/uploaded-gifs.svelte';
  import { entityKey } from '$lib/chat/refs';
  import {
    attachmentMediaPath,
    authenticatedMedia,
    authenticatedMediaBlob
  } from '$lib/media/authenticated';
  import { t } from '$lib/ui/locale';

  import { api, userErrorMessage } from '$lib/api/client';
  import { loadGifFavorites, saveGifFavorites, type GifPage, type GifResult } from '$lib/chat/gifs';
  import { onDestroy, onMount } from 'svelte';

  let {
    trigger,
    browseEnabled = true,
    onAttach,
    attachDisabled = false,
    onSelect,
    onClose
  }: {
    browseEnabled?: boolean;
    onAttach?: (file: File) => void;
    attachDisabled?: boolean;
    trigger?: HTMLButtonElement;
    onSelect: (gif: GifResult) => void;
    onClose: () => void;
  } = $props();
  let picker: HTMLDivElement;
  let query = $state('');
  let items = $state<GifResult[]>([]);
  let favorites = $state<GifResult[]>([]);
  let view = $state<'browse' | 'favorites'>('browse');
  const section = $derived(browseEnabled ? view : 'favorites');
  const uploads = $derived(
    uploadedGifs.items.filter((gif) => gif.title.toLowerCase().includes(query.trim().toLowerCase()))
  );
  let selecting = $state.raw<UploadedGif | null>(null);
  let uploadError = $state('');
  const selection = new AbortController();

  async function attach(gif: UploadedGif) {
    if (!onAttach || attachDisabled || selecting) return;
    selecting = gif;
    uploadError = '';
    try {
      const blob = await authenticatedMediaBlob(
        {
          path: attachmentMediaPath(gif.origin_domain, gif.id, 'original'),
          contentType: 'image/gif'
        },
        undefined,
        selection.signal
      );
      if (!selection.signal.aborted && !attachDisabled && uploadedGifs.items.includes(gif)) {
        onAttach(new File([blob], gif.title, { type: 'image/gif' }));
        onClose();
      }
    } catch {
      uploadError = $t('ui_could_not_load_gifs_try_again_48c68a6d');
    } finally {
      selecting = null;
    }
  }

  let nextPage = $state<number | null>(null);
  let loading = $state(false);
  let error = $state('');
  let request: AbortController | null = null;
  let debounce: ReturnType<typeof setTimeout> | null = null;
  let results: HTMLDivElement;
  let searchInput = $state<HTMLInputElement | null>(null);
  const displayedItems = $derived(
    section === 'browse'
      ? items
      : favorites.filter((gif) => gif.title.toLowerCase().includes(query.trim().toLowerCase()))
  );

  function saveFavorites() {
    saveGifFavorites(favorites);
  }

  function isFavorite(gif: GifResult) {
    return favorites.some((favorite) => favorite.id === gif.id);
  }

  function toggleFavorite(gif: GifResult) {
    favorites = isFavorite(gif)
      ? favorites.filter((favorite) => favorite.id !== gif.id)
      : [gif, ...favorites].slice(0, 100);
    saveFavorites();
  }

  async function load(page = 1, append = false) {
    if (append && (loading || debounce || section !== 'browse')) return;
    request?.abort();
    const controller = new AbortController();
    request = controller;
    loading = true;
    if (!append) nextPage = null;
    error = '';
    const parameter = query.trim() ? `&query=${encodeURIComponent(query.trim())}` : '';
    try {
      const result = await api<GifPage>(`/gifs?page=${page}&limit=24${parameter}`, {
        signal: controller.signal
      });
      if (controller.signal.aborted) return;
      items = append ? [...items, ...result.items] : result.items;
      nextPage = result.next_page;
    } catch (caught) {
      if (controller.signal.aborted) return;
      error = userErrorMessage(caught, $t('ui_could_not_load_gifs_try_again_48c68a6d'));
      if (!append) items = [];
    } finally {
      if (request === controller) loading = false;
    }
  }

  function search() {
    if (debounce) clearTimeout(debounce);
    request?.abort();
    nextPage = null;
    if (section === 'browse')
      debounce = setTimeout(() => {
        debounce = null;
        void load();
      }, 300);
  }

  function show(next: 'browse' | 'favorites') {
    if (debounce) clearTimeout(debounce);
    debounce = null;
    view = next;
    query = '';
    if (next === 'browse') void load();
    void Promise.resolve().then(() => searchInput?.focus());
  }

  function observeEnd(node: HTMLElement) {
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting && nextPage && !error) void load(nextPage, true);
      },
      { root: results, rootMargin: '0px 0px 200px 0px' }
    );
    observer.observe(node);
    return { destroy: () => observer.disconnect() };
  }

  function dismissOutside(event: PointerEvent) {
    const path = event.composedPath();
    if (!path.includes(picker) && !(trigger && path.includes(trigger))) onClose();
  }

  function windowKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape') onClose();
  }

  onMount(() => {
    document.addEventListener('pointerdown', dismissOutside, true);
    window.addEventListener('keydown', windowKeydown);
    favorites = loadGifFavorites();
    if (browseEnabled) void load();
    searchInput?.focus();
  });

  onDestroy(() => {
    selection.abort();
    document.removeEventListener('pointerdown', dismissOutside, true);
    window.removeEventListener('keydown', windowKeydown);
    request?.abort();
    if (debounce) clearTimeout(debounce);
  });
</script>

<div
  bind:this={picker}
  class="gif-picker"
  role="dialog"
  aria-modal="false"
  aria-label={$t('ui_choose_a_gif_261f5249')}
>
  <header>
    {#if browseEnabled}<div
        class="gif-tabs"
        role="tablist"
        aria-label={$t('ui_gif_picker_sections_eea2a71e')}
      >
        <button
          type="button"
          role="tab"
          disabled={!!selecting}
          aria-selected={section === 'browse'}
          class:active={section === 'browse'}
          onclick={() => show('browse')}>{$t('ui_gifs_c275c265')}</button
        >
        <button
          type="button"
          role="tab"
          disabled={!!selecting}
          aria-selected={section === 'favorites'}
          class:active={section === 'favorites'}
          onclick={() => show('favorites')}>{$t('ui_favorites_7a1f2a83')}</button
        >
      </div>{:else}<strong>{$t('ui_favorites_7a1f2a83')}</strong>{/if}
    <button
      type="button"
      class="icon-button"
      onclick={onClose}
      aria-label={$t('ui_close_gif_picker_4883e82e')}>×</button
    >
  </header>
  <label class="gif-search">
    <span class="visually-hidden"
      >{section === 'browse' ? $t('ui_search_klipy_90f8c85f') : $t('ui_search_49c266ba')}</span
    >
    <input
      bind:this={searchInput}
      bind:value={query}
      oninput={search}
      placeholder={section === 'browse' ? $t('ui_search_klipy_90f8c85f') : $t('ui_search_49c266ba')}
    />
  </label>
  <div class="gif-results" bind:this={results} aria-live="polite">
    {#if section === 'favorites'}
      {#if uploadError}<p class="gif-state form-error" role="alert">{uploadError}</p>{/if}
      {#if uploads.length && attachDisabled}<p class="gif-state">
          {$t('ui_gif_attach_disabled')}
        </p>{/if}
      {#each uploads as gif (entityKey(gif))}
        <div class="gif-result">
          <button
            type="button"
            class="gif-select"
            disabled={!onAttach || attachDisabled || !!selecting}
            aria-label={gif.title}
            aria-busy={selecting === gif}
            onclick={() => void attach(gif)}
          >
            <img
              use:authenticatedMedia={{
                path: attachmentMediaPath(gif.origin_domain, gif.id, 'thumbnail_512'),
                contentType: 'image/webp'
              }}
              alt={gif.title}
            />
            <span>{selecting === gif ? $t('ui_loading_ba3bbbe1') : gif.title}</span>
          </button>
          <button
            type="button"
            class="gif-favorite active"
            disabled={!!selecting}
            aria-label={$t('ui_remove_gif_from_favorites_5a9d9b81')}
            aria-pressed="true"
            onclick={() => uploadedGifs.toggle(gif)}>★</button
          >
        </div>
      {/each}
    {/if}
    {#each displayedItems as gif (`${gif.id}:${gif.preview_url}`)}
      <div class="gif-result">
        <button
          type="button"
          class="gif-select"
          disabled={!!selecting}
          onclick={() => onSelect(gif)}
          aria-label={gif.title}
        >
          <img
            src={gif.preview_url}
            alt={gif.title}
            loading="lazy"
            width={gif.width ?? 240}
            height={gif.height ?? 160}
          />
          <span>{gif.title}</span>
        </button>
        <button
          type="button"
          class="gif-favorite"
          class:active={isFavorite(gif)}
          aria-label={isFavorite(gif)
            ? `Remove ${gif.title} from favorites`
            : `Favorite ${gif.title}`}
          aria-pressed={isFavorite(gif)}
          onclick={() => toggleFavorite(gif)}>★</button
        >
      </div>
    {/each}
    {#if section === 'browse' && loading}<p class="gif-state">
        {$t('ui_loading_gifs_81089b1e')}
      </p>{/if}
    {#if section === 'browse' && error}
      <div class="gif-state" role="alert">
        <p class="form-error">{error}</p>
        <button
          type="button"
          disabled={loading}
          onclick={() => void load(nextPage ?? 1, nextPage !== null)}
          >{$t('ui_try_again_d8b8392e')}</button
        >
      </div>
    {/if}
    {#if section === 'browse' && !loading && !error && !items.length}<p class="gif-state">
        {$t('ui_no_gifs_found_0f57a370')}
      </p>{/if}
    {#if section === 'favorites' && !displayedItems.length && !uploads.length}
      <p class="gif-state">
        {favorites.length || uploadedGifs.items.length
          ? $t('ui_no_favorites_match_that_search_7272a490')
          : $t('ui_favorite_gifs_with_the_star_to_find_them_here_fc06b654')}
      </p>
    {/if}
    {#if section === 'browse' && nextPage && !loading && !error}
      <div class="gif-state" style="height: 1px; width: 100%" use:observeEnd></div>
    {/if}
  </div>
  {#if browseEnabled}<footer>
      <span>{$t('ui_powered_by_fdc5d2e9')} <strong>{$t('ui_klipy_487eac26')}</strong></span>
    </footer>{/if}
</div>
