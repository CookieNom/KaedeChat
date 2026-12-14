<script lang="ts">
  import { tick } from 'svelte';
  import { api } from '$lib/api/client';
  import { completionAt } from '$lib/chat/completion';
  import {
    customEmojiToken,
    loadUnicodeEmojis,
    unicodeEmojiCompletions,
    type CustomEmojiOption,
    type EmojiOption
  } from '$lib/chat/emojis';
  import type { CustomEmoji } from '$lib/chat/types';
  import { assetUrl } from '$lib/media/assets';
  import { t } from '$lib/ui/locale';
  import ComposerAutocomplete from './ComposerAutocomplete.svelte';
  import EmojiPicker from './EmojiPicker.svelte';

  let {
    value = $bindable(''),
    disabled = false,
    rows = 3
  }: { value: string; disabled?: boolean; rows?: number } = $props();
  const id = $props.id();
  let input: HTMLTextAreaElement;
  let trigger = $state<HTMLButtonElement>();
  let menu = $state<ComposerAutocomplete>();
  let activeIndex = $state(0);
  let picking = $state(false);
  let cursor = $state<number | null>(null);
  let custom = $state<CustomEmojiOption[]>([]);
  let unicode = $state<EmojiOption[]>([]);
  let failed = $state(false);
  let tooLong = $state(false);
  let loading: Promise<void> | undefined;
  const completion = $derived(cursor === null ? null : completionAt(value, cursor));
  const query = $derived(completion?.marker === ':' ? completion.query : null);
  const options = $derived(
    query === null
      ? []
      : [
          ...custom
            .filter((item) => item.name.toLowerCase().includes(query.toLowerCase()))
            .map((item) => ({
              value: item.value,
              label: `:${item.name}:`,
              detail: item.guild_name,
              imageUrl: item.url,
              kind: 'custom-emoji' as const
            })),
          ...unicodeEmojiCompletions(unicode, query)
        ]
  );

  function load() {
    if (loading) return;
    failed = false;
    loading = api<CustomEmoji[]>('/users/@me/emojis')
      .then((items) => {
        custom = items
          .filter((item) => item.media_hash && item.available !== false)
          .map((item) => ({
            ...item,
            value: customEmojiToken(item),
            url: assetUrl(item.media_hash ?? '', 'thumbnail_128', item.origin_domain)
          }))
          .filter((item) => item.value && item.url);
      })
      .catch(() => {
        failed = true;
        loading = undefined;
      });
  }

  $effect(() => {
    if (disabled) close();
    else if (picking || query !== null) {
      load();
      if (!picking)
        void loadUnicodeEmojis()
          .then((items) => (unicode = items))
          .catch(() => (failed = true));
    }
  });

  function updateCursor() {
    cursor = input.selectionStart === input.selectionEnd ? input.selectionStart : null;
  }

  function close() {
    picking = false;
    cursor = null;
  }

  async function insert(emoji: string) {
    if (disabled) return;
    const start = completion?.marker === ':' ? completion.start : input.selectionStart;
    const end = input.selectionEnd;
    const suffix = value.slice(end);
    const space = !picking && !suffix && start + emoji.length < 500 ? ' ' : '';
    const next = value.slice(0, start) + emoji + space + suffix;
    tooLong = next.length > 500;
    close();
    if (!tooLong) value = next;
    await tick();
    input.focus();
    if (!tooLong) {
      const caret = start + emoji.length + space.length;
      input.setSelectionRange(caret, caret);
    }
  }

  function position(panel: HTMLElement) {
    panel.showPopover?.();
    panel.addEventListener('keydown', keydown);
    function align() {
      const rect = input.getBoundingClientRect();
      const width = panel.offsetWidth;
      const height = panel.offsetHeight;
      const above = rect.top - height - 6;
      const top = above >= 8 ? above : Math.min(rect.bottom + 6, window.innerHeight - height - 8);
      panel.style.top = Math.max(8, top) + 'px';
      panel.style.left =
        Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8)) + 'px';
    }
    const observer = new ResizeObserver(align);
    observer.observe(panel);
    window.addEventListener('resize', align);
    window.addEventListener('scroll', align, true);
    return {
      destroy() {
        observer.disconnect();
        panel.removeEventListener('keydown', keydown);
        window.removeEventListener('resize', align);
        window.removeEventListener('scroll', align, true);
      }
    };
  }

  function keydown(event: KeyboardEvent) {
    if (event.isComposing) return;
    if (event.key === 'Escape' && (picking || query !== null)) {
      event.preventDefault();
      event.stopPropagation();
      close();
      input.focus();
    } else if (picking && event.key === 'Enter' && event.target instanceof HTMLInputElement) {
      event.preventDefault();
    } else if (menu?.handleKeydown(event)) event.stopPropagation();
    else if (['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) cursor = null;
  }
</script>

<div class="form-field compact-field bio-field">
  <label class="field-count" for={id}
    >{$t('ui_about_me_1359ec88')} <small>{value.length}/500</small></label
  >
  <div class="editor">
    <textarea
      bind:this={input}
      onkeydown={keydown}
      {id}
      {rows}
      {disabled}
      autocomplete="off"
      aria-autocomplete="list"
      aria-controls={options.length && !picking ? id + '-suggestions' : undefined}
      aria-activedescendant={options.length && !picking
        ? id + '-suggestions-option-' + activeIndex
        : undefined}
      maxlength="500"
      bind:value
      oninput={() => {
        tooLong = false;
        updateCursor();
      }}
      onclick={updateCursor}
      onkeyup={(event) => {
        if (['ArrowLeft', 'ArrowRight', 'PageUp', 'PageDown'].includes(event.key)) updateCursor();
      }}
      onselect={() => {
        if (input.selectionStart !== input.selectionEnd) cursor = null;
      }}
      onblur={() => (cursor = null)}></textarea>
    <button
      type="button"
      class="icon-button"
      bind:this={trigger}
      {disabled}
      aria-label={$t('ui_choose_an_emoji_54bc3777')}
      title={$t('ui_choose_an_emoji_54bc3777')}
      aria-expanded={picking}
      onclick={() => (picking = !picking)}>☺</button
    >
  </div>
  {#if picking || options.length}
    <div class="panel" popover="manual" use:position>
      {#if picking}
        <EmojiPicker inline {trigger} customEmojis={custom} onSelect={insert} onClose={close} />
      {:else}
        <ComposerAutocomplete
          bind:this={menu}
          onActiveIndexChange={(index) => (activeIndex = index)}
          listboxId={id + '-suggestions'}
          query={query ?? ''}
          {options}
          onSelect={(option) => insert(option.value)}
        />
      {/if}
      {#if failed}<small role="alert">{$t('search_custom_emoji_error')}</small>{/if}
    </div>
  {/if}
  {#if tooLong}<small role="alert">{$t('bio_emoji_limit')}</small>{/if}
</div>

<style>
  .bio-field {
    min-width: 0;
    display: grid;
    gap: 6px;
  }
  .editor {
    position: relative;
  }
  .editor textarea {
    display: block;
    width: 100%;
    min-width: 0;
    padding: 10px 46px 10px 10px;
    border-radius: 10px;
    border: 1px solid var(--line);
    background: var(--surface-subtle);
    color: var(--text);
    resize: vertical;
  }
  .editor button {
    position: absolute;
    right: 5px;
    top: 5px;
    width: 36px;
    height: 36px;
    font-size: 1.45rem;
  }
  .editor button[aria-expanded='true'] {
    background: var(--surface-hover);
    color: var(--text);
  }
  .panel {
    position: fixed;
    inset: auto;
    margin: 0;
    padding: 0;
    border: 0;
    width: min(420px, 100vw - 16px);
    background: var(--surface-raised);
    color: var(--text);
    border-radius: 16px;
    box-shadow: var(--shadow-md);
  }
  .panel :global(.emoji-picker.inline) {
    width: 100%;
    height: min(420px, 55dvh);
  }
  .panel :global(.composer-autocomplete) {
    position: static;
    max-height: min(260px, 35dvh);
  }
  small[role='alert'] {
    display: block;
    padding: 6px;
    color: var(--danger);
  }
</style>
