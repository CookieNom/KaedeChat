export interface AutosizeOptions {
  value: string;
  maxHeight?: number;
}

export function autosizeTextarea(
  node: HTMLTextAreaElement,
  options: AutosizeOptions
): { update: (next: AutosizeOptions) => void; destroy: () => void } {
  let maxHeight = options.maxHeight ?? 180;

  function resize() {
    node.style.height = 'auto';
    const nextHeight = Math.min(node.scrollHeight, maxHeight);
    node.style.height = `${nextHeight}px`;
    node.style.overflowY = node.scrollHeight > maxHeight ? 'auto' : 'hidden';
  }

  let destroyed = false;
  function scheduleResize() {
    // Svelte can update the action before bind:value writes the new text.
    queueMicrotask(() => {
      if (!destroyed) resize();
    });
  }

  scheduleResize();
  return {
    update(next) {
      maxHeight = next.maxHeight ?? 180;
      scheduleResize();
    },
    destroy() {
      destroyed = true;
      node.style.removeProperty('height');
      node.style.removeProperty('overflow-y');
    }
  };
}
