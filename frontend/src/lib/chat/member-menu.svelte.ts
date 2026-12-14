import { contextMenuAnchorFromEvent } from './relationship-actions.svelte';
import type { UserSummary } from './types';
import { dismissFloatingLayers } from '$lib/ui/floating-layers';

export function createMemberMenu() {
  let target = $state<
    (ReturnType<typeof contextMenuAnchorFromEvent> & { user: UserSummary }) | null
  >(null);

  function open(user: UserSummary, event: MouseEvent | KeyboardEvent) {
    if (
      event instanceof KeyboardEvent &&
      event.key !== 'ContextMenu' &&
      !(event.shiftKey && event.key === 'F10')
    )
      return;
    event.preventDefault();
    event.stopPropagation();
    dismissFloatingLayers();
    target = { user, ...contextMenuAnchorFromEvent(event) };
  }

  function close(restoreFocus = false) {
    if (restoreFocus) target?.trigger?.focus({ preventScroll: true });
    target = null;
  }

  return {
    get target() {
      return target;
    },
    open,
    close
  };
}
