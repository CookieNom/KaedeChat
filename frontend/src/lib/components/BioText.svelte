<script lang="ts">
  import { isCanonicalFederationDomain, parseCanonicalEntityRef } from '$lib/chat/refs';
  import { isNativeDesktop, storedNativeInstance } from '$lib/platform/native';
  import { SvelteSet } from 'svelte/reactivity';

  const failed = new SvelteSet<string>();

  function profileEmojiUrl(id: string, domain: string) {
    const ref = parseCanonicalEntityRef(id + '@' + domain.toLowerCase());
    if (!ref) return '';
    const native = isNativeDesktop();
    const home = native ? storedNativeInstance() : globalThis.location?.hostname;
    if (native && !isCanonicalFederationDomain(home)) return '';
    const base = native ? 'https://' + home : '';
    return (
      base +
      (ref.origin_domain === home
        ? '/media/emojis/' + id + '/thumbnail_128'
        : '/media/profile-emojis/' + id + '@' + ref.origin_domain)
    );
  }

  let { value }: { value: string } = $props();
  const parts = $derived.by(() => {
    const result: (string | { url: string; name: string })[] = [];
    let start = 0;
    for (const match of value.matchAll(/<a?:(\w{2,32}):([1-9]\d{0,18})@([a-z0-9.-]{1,253})>/gi)) {
      const url = profileEmojiUrl(match[2], match[3]);
      if (!url) continue;
      result.push(value.slice(start, match.index), { url, name: `:${match[1]}:` });
      start = match.index + match[0].length;
    }
    result.push(value.slice(start));
    return result;
  });
</script>

{#each parts as part, index (index)}{#if typeof part === 'string'}{part}{:else if failed.has(part.url)}{part.name}{:else}<img
      src={part.url}
      alt={part.name}
      onerror={() => failed.add(part.url)}
      title={part.name}
      loading="lazy"
      referrerpolicy="no-referrer"
    />{/if}{/each}

<style>
  img {
    width: 1.4em;
    height: 1.4em;
    object-fit: contain;
    vertical-align: middle;
  }
</style>
