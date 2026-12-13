<script lang="ts">
  import EmojiPicker from './EmojiPicker.svelte';
  import { splitStatus } from '$lib/chat/status';
  import { t } from '$lib/ui/locale';
  let {
    value = $bindable(),
    minutes = $bindable(),
    disabled = false,
    expires = null
  }: {
    value: string;
    minutes: number | null;
    disabled?: boolean;
    expires?: string | null;
  } = $props();
  let picking = $state(false);
  const id = $props.id();
  let emoji = $state('');
  let text = $state('');
  let last = '';
  $effect(() => {
    if (value !== last) {
      last = value;
      ({ emoji, text } = splitStatus(value));
    }
  });
  function update() {
    last = value = [emoji, text].filter(Boolean).join(' ');
    if (!value.trim()) minutes = null;
  }
</script>

<div class="status-field">
  <label for={id}>{$t('ui_custom_status_ad05b1c0')}</label>
  <div class="entry">
    <button
      type="button"
      aria-label="Choose status emoji"
      aria-expanded={picking}
      {disabled}
      onclick={() => (picking = !picking)}>{emoji || '☺'}</button
    >
    <textarea
      {id}
      autocomplete="off"
      rows="2"
      placeholder="What's on your mind?"
      {disabled}
      value={text}
      oninput={(event) => {
        text = event.currentTarget.value;
        update();
      }}
      maxlength={128 - (emoji ? emoji.length + 1 : 0)}></textarea>
    {#if emoji}<button
        type="button"
        aria-label="Remove emoji"
        title="Remove emoji"
        {disabled}
        onclick={() => {
          emoji = '';
          update();
        }}>×</button
      >{/if}
  </div>
  {#if picking}
    <EmojiPicker
      inline
      onSelect={(item) => {
        if (disabled) return;
        emoji = item;
        update();
        picking = false;
      }}
      onClose={() => (picking = false)}
    />
  {/if}
  {#if value.length > 128}<small role="alert"
      >Shorten your status by {value.length - 128} characters.</small
    >{/if}
  <label class="duration"
    >Clear after
    <select bind:value={minutes} disabled={disabled || !value.trim()}>
      {#if expires}<option value={-1}
          >Keep until {new Date(expires).toLocaleString([], {
            month: 'short',
            day: 'numeric',
            hour: 'numeric',
            minute: '2-digit'
          })}</option
        >{/if}
      <option value={null}>Don't clear</option>
      <option value={15}>15 minutes</option>
      <option value={30}>30 minutes</option>
      <option value={60}>1 hour</option>
      <option value={240}>4 hours</option>
      <option value={480}>8 hours</option>
      <option value={1440}>24 hours</option>
      <option value={10080}>7 days</option>
    </select></label
  >
</div>

<style>
  .status-field {
    display: grid;
    gap: 8px;
    min-width: 0;
    font-size: 0.84rem;
    font-weight: 600;
  }
  .entry {
    display: flex;
    align-items: flex-start;
    background: var(--surface-subtle);
    border: 1px solid var(--line);
    border-radius: 12px;
    padding: 4px;
  }
  .entry:focus-within {
    border-color: var(--accent);
  }
  .entry button {
    background: transparent;
    border: none;
    color: var(--text-soft);
    border-radius: 9px;
    cursor: pointer;
    font-size: 22px;
    min-width: 38px;
    height: 40px;
    padding: 0;
  }
  .entry button:hover {
    background: var(--surface-hover);
  }
  .entry textarea {
    resize: vertical;
    padding: 8px 4px;
    min-height: 54px;
    flex: 1;
    min-width: 0;
    background: none;
    border: 0;
    outline: none;
    box-shadow: none;
    color: var(--text);
    font: inherit;
    font-weight: 400;
  }
  .duration {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    color: var(--text-muted);
  }
  .duration select {
    width: auto;
    max-width: 100%;
    border-radius: 9px;
    color: var(--text);
    background: var(--surface-subtle);
    border: 1px solid var(--line);
    padding: 7px;
    min-height: 38px;
    font: inherit;
  }
  .status-field :global(.emoji-picker.inline) {
    max-width: 100%;
    width: 100%;
    height: min(340px, 50dvh);
    box-shadow: none;
  }
</style>
