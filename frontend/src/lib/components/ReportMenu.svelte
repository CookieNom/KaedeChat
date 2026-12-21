<script lang="ts">
  import ContextMenu from './ContextMenu.svelte';
  import Icon from './Icon.svelte';

  let {
    label,
    action,
    onReport,
    contextOnly = false,
    disabled = false
  }: {
    label: string;
    action: string;
    onReport: () => void;
    contextOnly?: boolean;
    disabled?: boolean;
  } = $props();

  let trigger = $state<HTMLButtonElement>();
  let position = $state<{ x: number; y: number } | null>(null);

  export function open(event: MouseEvent) {
    if (disabled && !contextOnly) return;
    event.preventDefault();
    event.stopPropagation();
    const rect = trigger?.getBoundingClientRect();
    position =
      !rect || event.type === 'contextmenu'
        ? { x: event.clientX, y: event.clientY }
        : { x: rect.left, y: rect.bottom };
  }

  function close(restoreFocus = false) {
    position = null;
    if (restoreFocus) trigger?.focus({ preventScroll: true });
  }
</script>

{#if !contextOnly}
  <button
    bind:this={trigger}
    type="button"
    {disabled}
    title={label}
    aria-label={label}
    aria-haspopup="menu"
    aria-expanded={!!position}
    onclick={open}
    oncontextmenu={open}><Icon name="more" size={19} /></button
  >
{/if}
{#if position}
  <ContextMenu
    compact
    {...position}
    {label}
    items={[{ id: 'report', label: action, icon: 'shield', disabled, onSelect: onReport }]}
    onClose={close}
  />
{/if}

<style>
  button {
    display: inline-grid;
    place-items: center;
    flex: none;
    width: 2.375rem;
    height: 2.375rem;
    padding: 0;
    border: 1px solid var(--line);
    border-radius: 9px;
    background: var(--surface-subtle);
    color: var(--text-soft);
    cursor: pointer;
  }
  button:hover:not(:disabled),
  button[aria-expanded='true'] {
    background: var(--surface-hover);
    color: var(--text);
  }
  button:disabled {
    opacity: 0.5;
    cursor: default;
  }
</style>
