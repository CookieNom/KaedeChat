<script lang="ts">
  import type { Token } from 'marked';
  import { previewTokens } from '$lib/chat/markdown';

  let { content }: { content: string } = $props();
</script>

{#snippet inline(tokens: Token[] = [])}
  {#each tokens as token (token)}
    {#if token.type === 'strong' && token.raw.startsWith('__')}
      <u>{@render inline(token.tokens)}</u>
    {:else if token.type === 'strong'}
      <strong>{@render inline(token.tokens)}</strong>
    {:else if token.type === 'em'}
      <em>{@render inline(token.tokens)}</em>
    {:else if token.type === 'codespan'}
      <code>{token.text}</code>
    {:else if token.type === 'del'}
      <del>{@render inline(token.tokens)}</del>
    {:else if token.type === 'link'}
      {@render inline(token.tokens)}
    {:else}
      {token.type === 'escape' ? token.text : token.raw}
    {/if}
  {/each}
{/snippet}

{@render inline(previewTokens(content))}

<style>
  code {
    border-radius: 3px;
    padding: 0 0.2em;
    background: var(--surface-hover);
    font-family: var(--font-mono);
  }
</style>
