// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import ComposerActionMenu from './ComposerActionMenu.svelte';

let component: ReturnType<typeof mount> | undefined;

afterEach(async () => {
  if (component) await unmount(component);
  component = undefined;
  document.body.replaceChildren();
});

function doubleClick(button: HTMLButtonElement) {
  flushSync(() => {
    button.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }));
  });
  flushSync(() => {
    button.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 2 }));
    button.dispatchEvent(new MouseEvent('dblclick', { bubbles: true, detail: 2 }));
  });
}

describe('ComposerActionMenu', () => {
  it('opens the file picker and closes the menu when double-clicking the + button', () => {
    const onAttach = vi.fn();
    const onPoll = vi.fn();
    component = mount(ComposerActionMenu, {
      target: document.body,
      props: { canAttach: true, canPoll: true, onAttach, onPoll }
    });
    flushSync();

    const trigger = document.querySelector<HTMLButtonElement>('.attach-button')!;
    doubleClick(trigger);

    expect(onAttach).toHaveBeenCalledTimes(1);
    expect(onPoll).not.toHaveBeenCalled();
    expect(document.querySelector('.composer-action-popover')).toBeNull();
    expect(trigger.getAttribute('aria-expanded')).toBe('false');

    // Also works when the menu is already open before double-clicking.
    flushSync(() => {
      trigger.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }));
    });
    expect(document.querySelector('.composer-action-popover')).not.toBeNull();

    doubleClick(trigger);
    expect(onAttach).toHaveBeenCalledTimes(2);
    expect(document.querySelector('.composer-action-popover')).toBeNull();
  });

  it('does not trigger file attachment on double-click when attaching is unavailable or disabled', async () => {
    const onAttach = vi.fn();
    component = mount(ComposerActionMenu, {
      target: document.body,
      props: { canAttach: false, canPoll: true, onAttach, onPoll: vi.fn() }
    });
    flushSync();

    doubleClick(document.querySelector<HTMLButtonElement>('.attach-button')!);
    expect(onAttach).not.toHaveBeenCalled();

    await unmount(component);
    document.body.replaceChildren();

    component = mount(ComposerActionMenu, {
      target: document.body,
      props: { canAttach: true, canPoll: true, disabled: true, onAttach, onPoll: vi.fn() }
    });
    flushSync();

    doubleClick(document.querySelector<HTMLButtonElement>('.attach-button')!);
    expect(onAttach).not.toHaveBeenCalled();
  });
});
