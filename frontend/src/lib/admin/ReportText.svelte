<script module lang="ts">
  import { parseCanonicalEntityRef, isCanonicalFederationDomain } from '$lib/chat/refs';
  import { isNativeDesktop, storedNativeInstance } from '$lib/platform/native';

  function reportEmojiUrl(ref: string, digest?: string | null) {
    if (!parseCanonicalEntityRef(ref)) return '';
    const path =
      '/media/profile-emojis/' +
      ref +
      (digest ? '?expected_hash=' + encodeURIComponent(digest) : '');
    if (!isNativeDesktop()) return path;
    const home = storedNativeInstance();
    return isCanonicalFederationDomain(home) ? 'https://' + home + path : '';
  }

  export interface EmojiSnapshot {
    name: string;
    animated: boolean;
    available: boolean;
    preserved?: boolean;
    media_hash: string | null;
    source_type: 'guild' | 'application';
    source_name: string;
    source_ref: string;
  }

  const segmenter = new Intl.Segmenter();
  const pictograph = /[\p{Extended_Pictographic}\p{Regional_Indicator}\u20e3]/u;

  function* unicodeParts(text: string) {
    let start = 0;
    if (pictograph.test(text)) {
      for (const { segment, index } of segmenter.segment(text)) {
        if (!pictograph.test(segment)) continue;
        if (index > start) yield text.slice(start, index);
        const ref = Array.from(
          segment,
          (c) => 'U+' + c.codePointAt(0)!.toString(16).toUpperCase().padStart(4, '0')
        ).join(' ');
        yield { token: segment, ref, unicode: true as const };
        start = index + segment.length;
      }
    }
    if (start < text.length) yield text.slice(start);
  }

  function* parse(content: string, emojis: Record<string, EmojiSnapshot>) {
    let start = 0;
    for (const match of content.matchAll(
      /<(a?):([A-Za-z0-9_]{2,32}):([1-9][0-9]{0,18})@([A-Za-z0-9.-]{1,253})>/g
    )) {
      const [token, animated, name, id, domain] = match;
      const ref = id + '@' + domain.toLowerCase().replace(/\.+$/, '');
      const snapshot = emojis[ref];
      const url =
        snapshot?.preserved || snapshot?.available === false
          ? ''
          : reportEmojiUrl(ref, snapshot?.media_hash);
      yield* unicodeParts(content.slice(start, match.index));
      yield {
        unicode: false as const,
        token,
        animated: !!animated,
        name,
        ref,
        snapshot,
        url
      };
      start = match.index + token.length;
    }
    yield* unicodeParts(content.slice(start));
  }
</script>

<script lang="ts">
  import { SvelteSet } from 'svelte/reactivity';
  import { api } from '$lib/api/client';
  import { loadUnicodeEmojis } from '$lib/chat/emojis';
  import Icon from '$lib/components/Icon.svelte';
  import { t } from '$lib/ui/locale';

  let {
    reportId,
    content,
    emojis = {}
  }: { reportId: string; content: string; emojis?: Record<string, EmojiSnapshot> } = $props();
  const message = $derived([...parse(content, emojis)]);
  let selected = $state<number>();
  const current = $derived(selected === undefined ? undefined : message[selected]);
  let failed = $state<Record<string, boolean>>({});
  let saved = $state<Record<string, string>>({});
  $effect(() => {
    const controller = new AbortController();
    const refs = new SvelteSet<string>();
    saved = {};
    failed = {};
    for (const part of message) {
      if (
        typeof part === 'string' ||
        part.unicode ||
        !part.snapshot?.preserved ||
        refs.has(part.ref)
      )
        continue;
      refs.add(part.ref);
      api<{ url: string }>(
        `/administration/reports/${reportId}/emojis/${encodeURIComponent(part.ref)}`,
        { signal: controller.signal }
      )
        .then(({ url }) => {
          if (!controller.signal.aborted) saved[part.ref] = url;
        })
        .catch(() => {
          if (!controller.signal.aborted) failed[part.ref] = true;
        });
    }
    return () => controller.abort();
  });
</script>

<p>
  {#each message as part, index (index)}{#if typeof part === 'string'}{part}{:else}<button
        type="button"
        aria-expanded={selected === index}
        title={part.unicode ? part.ref : (part.snapshot?.source_name ?? part.ref)}
        onclick={() => (selected = selected === index ? undefined : index)}
      >
        {#if part.unicode}<span>{part.token}</span
          >{:else if (part.url || saved[part.ref]) && !failed[part.ref]}
          <img
            src={part.url || saved[part.ref]}
            alt=""
            loading="lazy"
            referrerpolicy="no-referrer"
            onerror={() => (failed[part.ref] = true)}
          />
        {/if}
        {#if !part.unicode}<bdi>:{part.name}:</bdi>{/if}
        <Icon name={selected === index ? 'chevron-down' : 'chevron-right'} size={15} />
      </button>{/if}{/each}
</p>
{#if current && typeof current !== 'string'}
  {#if current.unicode}
    {@const glyph = current.token}
    <section aria-live="polite">
      <span>{glyph}</span>
      <div>
        <small>Unicode</small>
        {#await loadUnicodeEmojis() then catalog}
          <strong
            >{catalog.find(
              (item) => item.value.replace(/\uFE0F/g, '') === glyph.replace(/\uFE0F/g, '')
            )?.name ?? ''}</strong
          >
        {:catch}
          <!-- The exact sequence remains available offline. -->
        {/await}
        <code>{current.ref}</code>
      </div>
    </section>
  {:else}
    {@const source = current.snapshot}
    <section aria-live="polite">
      {#if (current.url || saved[current.ref]) && !failed[current.ref]}
        <img
          src={current.url || saved[current.ref]}
          alt=""
          referrerpolicy="no-referrer"
          onerror={() => (failed[current.ref] = true)}
        />
      {/if}
      <div>
        <small
          >{(source?.animated ?? current.animated)
            ? $t('reports_emoji_animated')
            : $t('reports_emoji_still')}</small
        >
        <strong>:{source?.name ?? current.name}:</strong>
        <bdi>{current.ref}</bdi>
        {#if (!current.url && !source?.preserved) || failed[current.ref]}<small
            >{$t('reports_emoji_preview')}</small
          >
        {:else if saved[current.ref]}<small>{$t('reports_emoji_saved')}</small>
        {:else if !source?.media_hash}<small>{$t('reports_emoji_live')}</small>{/if}
      </div>
      <div class="source">
        {#if source}
          <small
            >{source.source_type === 'guild'
              ? $t('reports_emoji_server')
              : $t('reports_emoji_app')}</small
          >
          <strong><bdi>{source.source_name}</bdi></strong>
          <bdi>{source.source_ref}</bdi>
        {:else}
          {$t('reports_emoji_unknown')}
        {/if}
      </div>
      <div class="source">
        <small>{$t('reports_emoji_original')}</small>
        <code>{current.token}</code>
      </div>
    </section>
  {/if}
{/if}

<style>
  p {
    white-space: pre-wrap;
    margin: 0.75rem 0 0;
  }
  button {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    max-width: 100%;
    min-height: 2.25rem;
    padding: 0.25rem 0.45rem;
    margin: 0.125rem;
    vertical-align: middle;
    background: var(--surface);
    border: 1px solid var(--line);
    border-radius: 0.55rem;
    color: var(--accent-text);
    cursor: pointer;
    font: inherit;
    font-weight: 600;
  }
  button:hover,
  button[aria-expanded='true'] {
    background: var(--accent-soft);
    border-color: currentColor;
  }
  img {
    width: 1.5rem;
    height: 1.5rem;
    object-fit: contain;
  }
  section {
    overflow-wrap: anywhere;
    display: flex;
    flex-wrap: wrap;
    gap: 0.75rem;
    align-items: center;
    margin-top: 0.75rem;
    padding: 0.85rem;
    border: 1px solid var(--line);
    border-radius: 0.65rem;
    background: var(--surface);
    font-size: 0.9rem;
  }
  span {
    font-size: 1.25rem;
  }
  section span {
    font-size: 2.5rem;
  }
  section img {
    width: 7rem;
    height: 7rem;
  }
  div {
    display: grid;
    gap: 0.15rem;
    flex: 1 1 9rem;
    min-width: 0;
  }
  small {
    color: var(--muted);
    font-size: 0.82rem;
  }
  .source {
    flex-basis: 100%;
    border-top: 1px solid var(--line);
    padding-top: 0.6rem;
  }
  @media (pointer: coarse) {
    button {
      min-height: 2.75rem;
    }
  }
</style>
