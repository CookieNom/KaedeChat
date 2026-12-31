<script lang="ts">
  import { placeContextMenu } from '$lib/ui/context-menu';
  import { portal } from '$lib/ui/portal';
  import { onMount, tick } from 'svelte';
  import Icon, { type IconName } from './Icon.svelte';

  export type ContextMenuItem =
    | {
        kind?: 'action';
        id: string;
        label: string;
        icon?: IconName;
        danger?: boolean;
        disabled?: boolean;
        title?: string;
        subtitle?: string;
        onSelect: () => void | Promise<void>;
      }
    | {
        kind: 'separator';
        id: string;
      }
    | {
        kind: 'header';
        id: string;
        label: string;
      };

  let {
    x,
    y,
    label,
    compact = false,
    items,
    onClose,
    ignoreDismiss
  }: {
    x: number;
    y: number;
    label: string;
    compact?: boolean;
    items: ContextMenuItem[];
    onClose: (restoreFocus?: boolean) => void;
    ignoreDismiss?: (target: EventTarget) => boolean;
  } = $props();

  let menuElement = $state<HTMLElement | null>(null);

  function mountMenu(node: HTMLElement) {
    // A modal dialog makes everything outside it inert, including body portals.
    if (!node.closest('dialog')) return portal(node);
  }

  function enabledMenuItems(): HTMLButtonElement[] {
    if (!menuElement) return [];
    return Array.from(
      menuElement.querySelectorAll<HTMLButtonElement>('button[role="menuitem"]:not(:disabled)')
    );
  }

  async function positionMenu(focusFirst = false) {
    await tick();
    if (!menuElement) return;
    placeContextMenu(menuElement, x, y);
    if (focusFirst) {
      const first = enabledMenuItems()[0];
      if (first) first.focus({ preventScroll: true });
      else menuElement.focus({ preventScroll: true });
    }
  }

  $effect(() => {
    void x;
    void y;
    void items;
    void positionMenu(false);
  });

  onMount(() => {
    void positionMenu(true);

    const dismissOnPointer = (event: PointerEvent) => {
      if (
        menuElement &&
        event.target instanceof Node &&
        !menuElement.contains(event.target) &&
        !ignoreDismiss?.(event.target)
      ) {
        onClose(false);
      }
    };
    const dismissOnContext = (event: MouseEvent) => {
      if (menuElement && event.target instanceof Node && !menuElement.contains(event.target)) {
        onClose(false);
      }
    };
    const dismissOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        onClose(true);
      }
    };
    const reposition = () => {
      if (menuElement) placeContextMenu(menuElement, x, y);
    };
    const dismissOnBlur = () => onClose(false);

    window.addEventListener('pointerdown', dismissOnPointer, true);
    window.addEventListener('contextmenu', dismissOnContext, true);
    window.addEventListener('keydown', dismissOnEscape, true);
    window.addEventListener('resize', reposition);
    window.addEventListener('blur', dismissOnBlur);

    return () => {
      window.removeEventListener('pointerdown', dismissOnPointer, true);
      window.removeEventListener('contextmenu', dismissOnContext, true);
      window.removeEventListener('keydown', dismissOnEscape, true);
      window.removeEventListener('resize', reposition);
      window.removeEventListener('blur', dismissOnBlur);
    };
  });

  function handleKeydown(event: KeyboardEvent) {
    const buttons = enabledMenuItems();
    if (!buttons.length) return;
    const currentIndex = buttons.indexOf(document.activeElement as HTMLButtonElement);
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      buttons[(currentIndex + 1 + buttons.length) % buttons.length]?.focus();
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      buttons[(currentIndex - 1 + buttons.length) % buttons.length]?.focus();
    } else if (event.key === 'Home') {
      event.preventDefault();
      buttons[0]?.focus();
    } else if (event.key === 'End') {
      event.preventDefault();
      buttons.at(-1)?.focus();
    }
  }
</script>

<div
  bind:this={menuElement}
  use:mountMenu
  class="app-context-menu"
  class:compact
  role="menu"
  tabindex="-1"
  aria-label={label}
  onkeydown={handleKeydown}
  oncontextmenu={(event) => {
    event.preventDefault();
    event.stopPropagation();
  }}
>
  {#each items as item (item.id)}
    {#if item.kind === 'separator'}
      <div class="app-context-menu-separator" role="separator"></div>
    {:else if item.kind === 'header'}
      <div class="app-context-menu-header" role="presentation">{item.label}</div>
    {:else}
      <button
        type="button"
        role="menuitem"
        class:danger-item={item.danger}
        disabled={item.disabled}
        title={item.title}
        onclick={() => {
          if (item.disabled) return;
          onClose(false);
          void item.onSelect();
        }}
      >
        <span class="app-context-menu-item-main">
          {#if item.icon}
            <Icon name={item.icon} size={16} />
          {/if}
          <span class="app-context-menu-item-copy">
            <span>{item.label}</span>
            {#if item.subtitle}
              <small>{item.subtitle}</small>
            {/if}
          </span>
        </span>
      </button>
    {/if}
  {/each}
</div>

<style>
  .app-context-menu {
    position: fixed;
    z-index: 1300;
    display: grid;
    min-width: 224px;
    width: max-content;
    max-width: min(300px, calc(100vw - 16px));
    max-height: min(440px, calc(100dvh - 16px));
    gap: 0.15rem;
    overflow-y: auto;
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    padding: 0.35rem;
    color: var(--text);
    background: var(--surface-raised);
    box-shadow: var(--shadow-lg);
  }

  .app-context-menu.compact {
    min-width: min(160px, calc(100vw - 16px));
  }

  .app-context-menu:focus {
    outline: none;
  }

  .app-context-menu-separator {
    height: 1px;
    margin: 0.25rem 0.2rem;
    background: var(--line-soft);
  }

  .app-context-menu-header {
    padding: 0.35rem 0.65rem 0.15rem;
    color: var(--text-muted);
    font-size: 0.68rem;
    font-weight: 800;
    letter-spacing: 0.06em;
    text-transform: uppercase;
  }

  .app-context-menu button {
    display: flex;
    width: 100%;
    min-height: 37px;
    align-items: center;
    justify-content: flex-start;
    gap: 0.65rem;
    border: 0;
    border-radius: 8px;
    padding: 0.45rem 0.65rem;
    color: var(--text-soft);
    background: transparent;
    font: inherit;
    font-size: var(--text-label);
    font-weight: var(--weight-semibold);
    text-align: left;
    cursor: pointer;
  }

  .app-context-menu button:hover:not(:disabled),
  .app-context-menu button:focus-visible:not(:disabled) {
    color: var(--text);
    background: var(--surface-hover);
  }

  .app-context-menu button:disabled {
    color: var(--text-muted);
    opacity: 0.58;
    cursor: not-allowed;
  }

  .app-context-menu button.danger-item {
    color: var(--danger);
  }

  .app-context-menu button.danger-item:hover:not(:disabled),
  .app-context-menu button.danger-item:focus-visible:not(:disabled) {
    color: var(--danger);
    background: var(--danger-soft);
  }

  .app-context-menu-item-main {
    display: flex;
    min-width: 0;
    flex: 1;
    align-items: center;
    gap: 0.65rem;
  }

  .app-context-menu-item-main :global(svg) {
    flex: 0 0 auto;
  }

  .app-context-menu-item-copy {
    display: grid;
    min-width: 0;
    gap: 0.1rem;
  }

  .app-context-menu-item-copy > span {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .app-context-menu-item-copy > small {
    color: var(--text-muted);
    font-size: 0.7rem;
    font-weight: 500;
    line-height: 1.25;
    white-space: normal;
  }
</style>
