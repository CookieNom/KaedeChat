// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, tick, unmount } from 'svelte';
import VirtualMessageList from './VirtualMessageList.svelte';

let component: ReturnType<typeof mount>;
afterEach(async () => {
  if (component) await unmount(component);
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

it.each([true, false])(
  'preserves bottom pinning (%s) when history loads before a retained ephemeral response',
  async (atBottom) => {
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        disconnect() {}
      }
    );
    const props = $state({ items: [{ key: 'ephemeral:20@chat.example' }] });
    component = mount(VirtualMessageList, {
      target: document.body,
      props: {
        get items() {
          return props.items;
        },
        renderItem: createRawSnippet(() => ({ render: () => '<p>Bot response</p>' }))
      }
    });
    flushSync();
    const viewport = document.querySelector<HTMLElement>('.virtual-message-viewport')!;
    let height = 1000;
    Object.defineProperties(viewport, {
      scrollHeight: { get: () => height },
      clientHeight: { value: 400 }
    });
    viewport.scrollTo = (options?: ScrollToOptions | number, y?: number) => {
      viewport.scrollTop = Number(typeof options === 'number' ? y : options?.top);
    };
    await tick();
    await tick();
    viewport.scrollTop = atBottom ? 600 : 300;
    viewport.dispatchEvent(new Event('scroll'));

    height = 1800;
    props.items = [{ key: 'message:10@chat.example' }, ...props.items];
    flushSync();
    await tick();
    await tick();

    expect(viewport.scrollTop).toBe(atBottom ? height : 300);
    expect(Boolean(document.querySelector('.new-message-pill'))).toBe(!atBottom);
  }
);

it('loads earlier pages when the current page has no visible messages', async () => {
  const props = $state({ items: [] as { key: string }[] });
  const loadEarlier = vi
    .fn()
    .mockResolvedValueOnce(undefined)
    .mockImplementationOnce(() => {
      props.items = [{ key: 'message:10@chat.example' }];
    });
  component = mount(VirtualMessageList, {
    target: document.body,
    props: {
      get items() {
        return props.items;
      },
      hasEarlier: true,
      onLoadEarlier: loadEarlier,
      renderItem: createRawSnippet(() => ({ render: () => '<p>Earlier message</p>' }))
    }
  });
  flushSync();
  const button = document.querySelector<HTMLButtonElement>('.history-button')!;
  const viewport = document.querySelector<HTMLElement>('.virtual-message-viewport')!;
  Object.defineProperty(viewport, 'scrollHeight', { get: () => (props.items.length ? 900 : 180) });
  viewport.scrollTo = vi.fn();
  button.click();
  await tick();
  expect(document.querySelector('[data-virtual-key]')).toBeNull();
  button.click();
  await tick();
  await tick();
  expect(loadEarlier).toHaveBeenCalledTimes(2);
  expect(document.querySelector('[data-virtual-key]')?.textContent).toBe('Earlier message');
  expect(viewport.scrollTop).toBe(900);
});

it('jumps directly to latest history and keeps the saved-position control available', async () => {
  const latest = vi.fn();
  const saved = vi.fn();
  const markRead = vi.fn();
  const bottom = vi.fn();
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      disconnect() {}
    }
  );
  component = mount(VirtualMessageList, {
    target: document.body,
    props: {
      items: [{ key: 'message:10@chat.example' }],
      hasLater: true,
      canJumpToRead: true,
      onJumpToLatest: latest,
      onJumpToRead: saved,
      onMarkRead: markRead,
      unreadCount: 852,
      unreadSince: '2026-09-14T15:32:00Z',
      onBottomChange: bottom,
      renderItem: createRawSnippet(() => ({ render: () => '<p>Old message</p>' }))
    }
  });
  flushSync();
  await tick();
  await tick();
  document.querySelector<HTMLButtonElement>('.new-message-pill')!.click();
  document.querySelector<HTMLButtonElement>('.unread-jump')!.click();
  expect(latest).toHaveBeenCalledOnce();
  expect(saved).toHaveBeenCalledOnce();
  expect(document.querySelector('.unread-count')?.textContent).toBe('852 new messages');
  expect(document.querySelector('.unread-since')?.textContent).toContain('since ');
  document.querySelector<HTMLButtonElement>('.unread-mark-read')!.click();
  expect(markRead).toHaveBeenCalledOnce();
  expect(bottom).not.toHaveBeenCalledWith(true);
  const viewport = document.querySelector<HTMLElement>('.virtual-message-viewport')!;
  viewport.dispatchEvent(
    new KeyboardEvent('keydown', { key: 'PageUp', shiftKey: true, bubbles: true })
  );
  viewport.dispatchEvent(
    new KeyboardEvent('keydown', { key: 'End', ctrlKey: true, bubbles: true })
  );
  expect(saved).toHaveBeenCalledTimes(2);
  expect(latest).toHaveBeenCalledTimes(2);
});

it('acknowledges only visible messages in a focused tab while catching up', async () => {
  vi.useFakeTimers();
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      disconnect() {}
    }
  );
  const focused = vi.spyOn(document, 'hasFocus').mockReturnValue(false);
  const read = vi.fn();
  component = mount(VirtualMessageList, {
    target: document.body,
    props: {
      items: [{ key: 'message:10@chat.example' }, { key: 'message:20@chat.example' }],
      hasLater: true,
      onRead: read,
      renderItem: createRawSnippet(() => ({ render: () => '<p>History</p>' }))
    }
  });
  flushSync();
  await tick();
  await tick();
  const viewport = document.querySelector<HTMLElement>('.virtual-message-viewport')!;
  viewport.getBoundingClientRect = () => ({ top: 0, bottom: 400 }) as DOMRect;
  const rows = document.querySelectorAll<HTMLElement>('[data-virtual-key]');
  rows[0].getBoundingClientRect = () => ({ top: 100, bottom: 200 }) as DOMRect;
  rows[1].getBoundingClientRect = () => ({ top: 500, bottom: 600 }) as DOMRect;
  viewport.dispatchEvent(new Event('scroll'));
  await vi.advanceTimersByTimeAsync(250);
  expect(read).not.toHaveBeenCalled();
  focused.mockReturnValue(true);
  window.dispatchEvent(new Event('focus'));
  await vi.advanceTimersByTimeAsync(250);
  expect(read).toHaveBeenCalledExactlyOnceWith('message:10@chat.example');
  focused.mockRestore();
  vi.useRealTimers();
});

it.each([false, true])(
  'shows newer controls on a short anchored page only with more history (%s)',
  async (hasLater) => {
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        disconnect() {}
      }
    );
    const newer = vi.fn();
    component = mount(VirtualMessageList, {
      target: document.body,
      props: {
        items: [{ key: 'message:9007199254741010@remote.example' }],
        targetKey: 'message:9007199254741010@remote.example',
        hasLater,
        onLoadLater: newer,
        renderItem: createRawSnippet(() => ({ render: () => '<p>Remote saved message</p>' }))
      }
    });
    flushSync();
    const viewport = document.querySelector<HTMLElement>('.virtual-message-viewport')!;
    Object.defineProperties(viewport, {
      clientHeight: { value: 600 },
      scrollHeight: { value: 600 },
      // A browser clamps every scroll attempt to zero when the whole page fits.
      scrollTop: { get: () => 0, set: () => {} }
    });
    await tick();
    await tick();
    await tick();
    expect(Boolean(document.querySelector('.new-message-pill'))).toBe(hasLater);
    expect(Boolean(document.querySelector('.history-button'))).toBe(hasLater);
    viewport.dispatchEvent(new Event('scroll'));
    expect(newer).not.toHaveBeenCalled();
    viewport.dispatchEvent(new Event('wheel'));
    viewport.dispatchEvent(new Event('scroll'));
    expect(newer).toHaveBeenCalledTimes(hasLater ? 1 : 0);
  }
);

it('restores a saved scrolled-up position and keeps it when a live message arrives', async () => {
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      disconnect() {}
    }
  );
  const onPositionChange = vi.fn();
  const props = $state({
    items: [
      { key: 'message:1@chat.example' },
      { key: 'message:2@chat.example' },
      { key: 'message:3@chat.example' }
    ]
  });
  component = mount(VirtualMessageList, {
    target: document.body,
    props: {
      get items() {
        return props.items;
      },
      positionKey: 'me@chat.example:dm1@chat.example',
      positionRevision: 3,
      savedPosition: {
        atBottom: false,
        anchorKey: 'message:2@chat.example',
        anchorOffset: -10,
        messageRef: '2@chat.example',
        scrollTop: 300
      },
      onPositionChange,
      renderItem: createRawSnippet(() => ({ render: () => '<p>Message</p>' }))
    }
  });
  flushSync();
  const viewport = document.querySelector<HTMLElement>('.virtual-message-viewport')!;
  Object.defineProperties(viewport, {
    scrollHeight: { value: 1200 },
    clientHeight: { value: 400 }
  });
  viewport.getBoundingClientRect = () => ({ top: 0, bottom: 400 }) as DOMRect;
  const rows = document.querySelectorAll<HTMLElement>('[data-virtual-key]');
  rows[0].getBoundingClientRect = () => ({ top: -200, bottom: -50 }) as DOMRect;
  rows[1].getBoundingClientRect = () => ({ top: 90, bottom: 240 }) as DOMRect;
  rows[2].getBoundingClientRect = () => ({ top: 240, bottom: 390 }) as DOMRect;
  viewport.scrollTo = (options?: ScrollToOptions | number, y?: number) => {
    viewport.scrollTop = Number(typeof options === 'number' ? y : options?.top);
  };
  await tick();
  await tick();
  // targetTop (90) - anchorOffset (-10) = 100
  expect(viewport.scrollTop).toBe(100);
  expect(Boolean(document.querySelector('.new-message-pill'))).toBe(true);

  props.items = [...props.items, { key: 'message:4@chat.example' }];
  flushSync();
  await tick();
  await tick();
  expect(viewport.scrollTop).toBe(100);

  await unmount(component);
  expect(onPositionChange).toHaveBeenCalledWith(
    expect.objectContaining({
      atBottom: false,
      anchorKey: 'message:2@chat.example',
      messageRef: '2@chat.example'
    }),
    'me@chat.example:dm1@chat.example',
    3
  );
  component = undefined as unknown as ReturnType<typeof mount>;
});
