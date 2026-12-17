<script lang="ts">
  let {
    type,
    content,
    createdAt,
    time,
    title
  }: {
    type: number;
    content: string | null;
    createdAt: string;
    time: string;
    title: string;
  } = $props();

  // Preserve historical display names and fall back to the complete text for unknown formats.
  const formats: Record<number, RegExp> = {
    3: /^(.+?)( added )(.+)( to the group\.)$/,
    4: /^(.+?)( left the group\. ?)(?:(.+)( is now the owner\.))?$/,
    5: /^(.+?)( removed )(.+?)( from the group\.)(?: (.+)( is now the owner\.))?$/
  };
  const parts = $derived(formats[type]?.exec(content ?? ''));
</script>

<div class="membership-notice">
  <svg
    aria-hidden="true"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="2"
    stroke-linecap="round"
  >
    <circle cx="9" cy="7.5" r="3.5" />
    <path d="M2 20v-1a5 5 0 0 1 5-5h4a5 5 0 0 1 5 5v1M16 10h6" />
    {#if type === 3}<path d="M19 7v6" />{/if}
  </svg>
  <span>
    {#if parts}
      {@const [, actor, action, member, detail, owner, transfer] = parts}
      <strong>{actor}</strong>{action}{#if member}<strong>{member}</strong>{detail}{/if}
      {#if owner}<strong>{owner}</strong>{transfer}{/if}
    {:else}
      {content}
    {/if}
    <time datetime={createdAt} {title}>{time}</time>
  </span>
</div>

<style>
  .membership-notice {
    display: grid;
    grid-template-columns: var(--message-avatar-width) minmax(0, 1fr);
    column-gap: var(--message-gap);
    align-items: start;
    color: var(--text-muted);
    font-size: 0.9rem;
    line-height: 1.5;
    overflow-wrap: anywhere;
    text-wrap: pretty;
  }

  svg {
    justify-self: center;
    width: 19px;
    height: 1lh;
    color: var(--accent);
  }

  strong {
    color: var(--text);
    font-weight: var(--weight-semibold);
  }

  time {
    margin-inline-start: 0.35rem;
    font-size: 0.76rem;
    white-space: nowrap;
  }
</style>
