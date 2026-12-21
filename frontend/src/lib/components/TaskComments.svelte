<script lang="ts">
  import { tick } from 'svelte';
  import type { CustomEmojiOption } from '$lib/chat/emojis';
  import { canonicalReactionEmoji } from '$lib/chat/reactions';
  import { entityRef } from '$lib/chat/refs';
  import type { GuildMemberSummary, UserSummary } from '$lib/chat/types';
  import { assetUrl } from '$lib/media/assets';
  import type { SaveComments, TrackerComment, TrackerField } from '$lib/task-tracker/types';
  import EmojiPicker from './EmojiPicker.svelte';
  import Markdown from './Markdown.svelte';
  import ReactionEmoji from './ReactionEmoji.svelte';

  let {
    field,
    thread,
    currentUser,
    members,
    disabled,
    customEmojis,
    change,
    saveComments
  }: {
    field: TrackerField;
    thread: { saved: TrackerComment[]; draft: string };
    currentUser: UserSummary | null;
    members: GuildMemberSummary[];
    disabled: boolean;
    customEmojis: CustomEmojiOption[];
    change: (entries: (TrackerComment | string)[]) => void;
    saveComments?: SaveComments;
  } = $props();
  const me = $derived(currentUser ? entityRef(currentUser) : '');
  const people = $derived(members.map((m) => m.user));
  let input = $state<HTMLTextAreaElement>();
  let picker = $state<number | 'write' | null>(null);
  let editing = $state<number | null>(null);
  let editText = $state('');
  let preview = $state(false);
  let pending = $state(false);
  const text = $derived(editing === null ? thread.draft : editText);
  const blocked = $derived(disabled || pending);
  function resolveUser(ref: string) {
    return ref === me ? currentUser : people.find((u) => entityRef(u) === ref);
  }
  function author(ref: string) {
    const user = resolveUser(ref);
    return user?.display_name || user?.username || ref;
  }
  function write(value: string) {
    if (blocked) return;
    if (editing !== null) editText = value;
    else change(value.trim() ? [...thread.saved, value] : thread.saved);
  }
  async function insert(prefix: string, suffix = '') {
    if (blocked || !input) return;
    picker = null;
    preview = false;
    const start = input.selectionStart;
    const end = input.selectionEnd;
    if (text.length + prefix.length + suffix.length > 2000) return;
    write(text.slice(0, start) + prefix + text.slice(start, end) + suffix + text.slice(end));
    await tick();
    input.focus();
    input.setSelectionRange(start + prefix.length, end + prefix.length);
  }
  async function commit(entries: (TrackerComment | string)[], action: 'post' | 'edit' | 'react') {
    if (!saveComments || blocked) return;
    pending = true;
    picker = null;
    try {
      const saved = await saveComments(field.id, entries);
      if (!saved) return;
      change(action !== 'post' && thread.draft ? [...saved, thread.draft] : saved);
      if (action !== 'react') {
        editing = null;
        preview = false;
        editText = '';
      }
    } finally {
      pending = false;
    }
  }
  function post() {
    if (!text.trim() || blocked) return;
    if (editing === null) void commit([...thread.saved, text], 'post');
    else if (text.trim() !== thread.saved[editing].text)
      void commit(
        thread.saved.map((item, i) => (i === editing ? { ...item, text } : item)),
        'edit'
      );
  }
  function react(index: number, value: string) {
    const emoji = canonicalReactionEmoji(value);
    if (!emoji || !me || blocked) return;
    const entries = [...thread.saved];
    const reactions = { ...entries[index].reactions };
    const users = reactions[emoji] ?? [];
    const next = users.includes(me) ? users.filter((ref) => ref !== me) : [...users, me];
    if (next.length) reactions[emoji] = next;
    else delete reactions[emoji];
    entries[index] = { ...entries[index], reactions };
    void commit(entries, 'react');
  }
</script>

<section aria-label={field.name}>
  <strong>{field.name} ({thread.saved.length})</strong>
  {#each thread.saved as comment, i (i)}
    {@const user = resolveUser(comment.actor)}
    {@const name = author(comment.actor)}
    <article>
      <header>
        <span class="avatar" aria-hidden="true">
          {name.slice(0, 1).toUpperCase()}
          {#if user?.avatar_hash}
            {#key user.avatar_hash}
              <img
                src={assetUrl(user.avatar_hash, 'thumbnail_128', user)}
                alt=""
                onerror={(event) => event.currentTarget.setAttribute('hidden', '')}
              />
            {/key}
          {/if}
        </span>
        <strong title={comment.actor}>{name}</strong>
        <small>{new Date(comment.at).toLocaleString()}{comment.edited_at ? ' · edited' : ''}</small>
      </header>
      <Markdown content={comment.text} mentionUsers={people} />
      <div class="row">
        {#each Object.entries(comment.reactions ?? {}) as [emoji, users] (emoji)}
          <button
            type="button"
            class="chip"
            disabled={blocked || !me || !saveComments}
            aria-label={`${emoji} · ${users.map(author).join(', ')}`}
            title={users.map(author).join(', ')}
            aria-pressed={users.includes(me)}
            onclick={() => react(i, emoji)}
          >
            <ReactionEmoji value={emoji} />
            {users.length}
          </button>
        {/each}
        {#if saveComments && (!disabled || pending)}
          <button
            type="button"
            disabled={blocked || !me}
            aria-expanded={picker === i}
            onclick={() => (picker = picker === i ? null : i)}>React</button
          >
          <button
            type="button"
            disabled={blocked || editing !== null || text.length > 1650}
            onclick={() =>
              void insert(
                `> ${author(comment.actor)}: ${comment.text.slice(0, 200).replaceAll('\n', '\n> ')}\n\n`
              )}>Reply</button
          >
          {#if me === comment.actor}
            <button
              type="button"
              disabled={blocked || editing !== null}
              onclick={() => {
                editing = i;
                editText = comment.text;
                preview = false;
                picker = null;
                void tick().then(() => input?.focus());
              }}>Edit</button
            >
          {/if}
        {/if}
      </div>
      {#if picker === i && !blocked}
        <EmojiPicker
          inline
          {customEmojis}
          onSelect={(value) => react(i, value)}
          onClose={() => (picker = null)}
        />
      {/if}
    </article>
  {:else}
    <small>No comments yet</small>
  {/each}
  {#if !disabled || pending}
    <div class="editor">
      {#if editing !== null}<strong>Editing comment</strong>{/if}
      <div class="row">
        {#if !preview}
          {#each [['Bold', '**', '**'], ['Italic', '*', '*'], ['Code', '`', '`'], ['Link', '[', '](https://)'], ['Quote', '> ', '']] as tool (tool[0])}
            <button
              type="button"
              disabled={blocked || text.length + tool[1].length + tool[2].length > 2000}
              onclick={() => void insert(tool[1], tool[2])}>{tool[0]}</button
            >
          {/each}
          <button
            type="button"
            disabled={blocked || text.length >= 2000}
            aria-expanded={picker === 'write'}
            onclick={() => (picker = picker === 'write' ? null : 'write')}>Emoji</button
          >
        {/if}
        <button
          type="button"
          disabled={blocked || !text.trim()}
          aria-pressed={preview}
          onclick={() => {
            preview = !preview;
            picker = null;
          }}>{preview ? 'Write' : 'Preview'}</button
        >
      </div>
      {#if picker === 'write' && !blocked}
        <EmojiPicker
          inline
          {customEmojis}
          onSelect={(value) => void insert(value)}
          onClose={() => (picker = null)}
        />
      {/if}
      <textarea
        bind:this={input}
        hidden={preview}
        id={`field-${field.id}`}
        aria-label={`Add a comment to ${field.name}`}
        disabled={blocked}
        rows="3"
        maxlength="2000"
        placeholder="Write a comment… Markdown supported"
        value={text}
        oninput={(event) => write(event.currentTarget.value)}
        onkeydown={(event) => {
          if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && saveComments) {
            event.preventDefault();
            post();
          }
        }}></textarea>
      {#if preview}<Markdown content={text} mentionUsers={people} />{/if}
      <div class="row">
        <small>{text.length}/2000</small>
        {#if saveComments}
          {#if editing !== null}
            <button
              type="button"
              disabled={blocked}
              onclick={() => {
                editing = null;
                preview = false;
                picker = null;
              }}>Cancel edit</button
            >
          {/if}
          <button
            class="primary"
            type="button"
            disabled={blocked ||
              !text.trim() ||
              (editing !== null && text.trim() === thread.saved[editing].text)}
            onclick={post}>{editing === null ? 'Post comment' : 'Save edit'}</button
          >
        {:else}<small>Posts when you save the task</small>{/if}
      </div>
    </div>
  {/if}
</section>

<style>
  section,
  article,
  .editor {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0.55rem;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  article {
    padding: 0.8rem 0;
    border-top: 1px solid var(--line);
  }
  header,
  .row {
    display: flex;
    align-items: center;
    gap: 0.35rem;
    flex-wrap: wrap;
  }
  header {
    gap: 0.6rem;
  }
  .avatar {
    position: relative;
    overflow: hidden;
    color: var(--text);
    display: grid;
    place-items: center;
    width: 2rem;
    height: 2rem;
    border-radius: 50%;
    background: var(--surface-subtle);
    font-weight: 700;
  }
  .avatar img {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: cover;
    background: var(--surface-subtle);
  }
  .avatar img:global([hidden]) {
    display: none;
  }
  small {
    color: var(--text-muted);
    font-size: 0.78rem;
  }
  .editor {
    padding: 0.65rem;
    border: 1px solid var(--line);
    border-radius: 10px;
    background: var(--surface-subtle);
  }
  textarea {
    font: inherit;
    font-size: 0.9rem;
    color: var(--text);
    background: transparent;
    border: 0;
    width: 100%;
    padding: 0.4rem;
    resize: vertical;
    box-sizing: border-box;
  }
  button {
    border: 1px solid var(--line);
    border-radius: 7px;
    min-height: 32px;
    padding: 0.3rem 0.55rem;
    background: var(--surface);
    color: var(--text);
    font-size: 0.78rem;
    cursor: pointer;
  }
  button:hover:not(:disabled),
  button[aria-pressed='true'],
  button[aria-expanded='true'] {
    border-color: var(--accent);
    color: var(--accent);
  }
  .chip {
    display: inline-flex;
    gap: 0.35rem;
    align-items: center;
    border-radius: 1rem;
  }
  .row small:first-child {
    margin-right: auto;
  }
  .primary {
    background: var(--accent);
    color: var(--on-accent, white);
    font-weight: 600;
  }
  .primary:hover:not(:disabled) {
    color: var(--on-accent, white);
    filter: brightness(1.1);
  }
  button:disabled {
    opacity: 0.55;
    cursor: default;
  }
  section :global(.emoji-picker.inline) {
    max-width: 100%;
    min-width: 0;
  }
  @media (max-width: 540px) {
    button {
      min-height: 38px;
    }
  }
</style>
