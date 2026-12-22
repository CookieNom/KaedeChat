// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import GifPicker from './GifPicker.svelte';
import { api } from '$lib/api/client';

vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api: vi.fn(),
  userErrorMessage: () => 'Failed'
}));
const original = vi.hoisted(() => vi.fn(async () => new Blob(['GIF89a'])));
vi.mock('$lib/media/authenticated', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/media/authenticated')>()),
  authenticatedMedia: () => ({}),
  authenticatedMediaBlob: original
}));
let component: ReturnType<typeof mount>;
afterEach(async () => {
  if (component) await unmount(component);
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

it('loads near the bottom once, preserves results, and stops at the last page', async () => {
  let intersect: (entries: { isIntersecting: boolean }[]) => void;
  const disconnect = vi.fn();
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      constructor(callback: typeof intersect) {
        intersect = callback;
      }
      observe = vi.fn();
      disconnect = disconnect;
    }
  );
  const gif = (id: string) => ({
    id,
    title: id,
    preview_url: `https://example.com/${id}.gif`,
    url: `https://example.com/${id}.gif`
  });
  vi.mocked(api)
    .mockResolvedValueOnce({ items: [gif('first')], next_page: 2 })
    .mockResolvedValueOnce({ items: [gif('second')], next_page: null });
  component = mount(GifPicker, {
    target: document.body,
    props: { onSelect: vi.fn(), onClose: vi.fn() }
  });
  flushSync();
  await vi.waitFor(() => expect(document.querySelector('[aria-label="first"]')).not.toBeNull());
  intersect!([{ isIntersecting: false }]);
  expect(api).toHaveBeenCalledTimes(1);
  intersect!([{ isIntersecting: true }]);
  intersect!([{ isIntersecting: true }]);
  expect(api).toHaveBeenCalledTimes(2);
  expect(api).toHaveBeenLastCalledWith('/gifs?page=2&limit=24', expect.anything());
  await vi.waitFor(() => expect(document.querySelector('[aria-label="second"]')).not.toBeNull());
  expect(document.querySelector('[aria-label="first"]')).not.toBeNull();
  intersect!([{ isIntersecting: true }]);
  expect(api).toHaveBeenCalledTimes(2);
  expect(disconnect).toHaveBeenCalled();
  expect(document.body.textContent).not.toContain('Load more');
});

it('dismisses on pointer presses outside the picker except on its toggle', () => {
  const trigger = document.createElement('button');
  document.body.append(trigger);
  const onClose = vi.fn();
  vi.mocked(api).mockResolvedValueOnce({ items: [], next_page: null });
  component = mount(GifPicker, {
    target: document.body,
    props: { trigger, onSelect: vi.fn(), onClose }
  });
  flushSync();

  document.querySelector('.gif-search input')!.dispatchEvent(new PointerEvent('pointerdown'));
  trigger.dispatchEvent(new PointerEvent('pointerdown'));
  expect(onClose).not.toHaveBeenCalled();

  document.body.dispatchEvent(new PointerEvent('pointerdown'));
  expect(onClose).toHaveBeenCalledTimes(1);
});

it('queues a saved upload as a file without provider search and isolates favorites by account', async () => {
  const { chatEntities } = await import('$lib/stores/entities.svelte');
  const { uploadedGifs } = await import('$lib/chat/uploaded-gifs.svelte');
  const user = {
    id: '10',
    origin_domain: 'chat.example',
    username: 'test',
    handle: 'test',
    display_name: null,
    avatar_hash: null
  };
  chatEntities.currentUser = user;
  const gif = { id: '42', origin_domain: 'remote.example', title: 'wave.gif' };
  const { default: MessageRow } = await import('./MessageRow.svelte');
  const attachment = {
    id: gif.id,
    origin_domain: gif.origin_domain,
    filename: gif.title,
    content_type: 'image/gif',
    scan_status: 'clean',
    size: 6,
    variants: {}
  };
  const message = {
    id: '3',
    origin_domain: 'chat.example',
    channel_id: '2',
    channel_domain: 'chat.example',
    content: '',
    flags: 0,
    message_type: 0,
    created_at: '2026-01-01T00:00:00Z',
    author: { ...user, id: '7' },
    attachments: [attachment, { ...attachment, id: '43', scan_status: 'pending' }],
    embeds: [],
    components: [],
    sticker_items: [],
    reactions: []
  } as unknown as import('$lib/chat/types').Message;
  const row = mount(MessageRow, { target: document.body, props: { message } });
  flushSync();
  const stars = document.querySelectorAll<HTMLButtonElement>('.sent-gif-favorite');
  expect(stars).toHaveLength(1);
  stars[0].click();
  flushSync();
  expect(stars[0].getAttribute('aria-pressed')).toBe('true');
  await unmount(row);
  chatEntities.currentUser = { ...user, id: '11' };
  expect(uploadedGifs.items).toEqual([]);
  chatEntities.currentUser = user;
  const onAttach = vi.fn();
  vi.mocked(api).mockClear();
  component = mount(GifPicker, {
    target: document.body,
    props: { browseEnabled: false, onAttach, onSelect: vi.fn(), onClose: vi.fn() }
  });
  flushSync();
  expect(api).not.toHaveBeenCalled();
  const select = document.querySelector<HTMLButtonElement>('.gif-select')!;
  select.click();
  select.click();
  await vi.waitFor(() => expect(onAttach).toHaveBeenCalledTimes(1));
  expect(onAttach.mock.calls[0][0]).toMatchObject({ name: 'wave.gif', type: 'image/gif', size: 6 });
  expect(original).toHaveBeenCalledWith(
    { path: '/media/remote.example/42/original', contentType: 'image/gif' },
    undefined,
    expect.anything()
  );
  document.querySelector<HTMLButtonElement>('.gif-favorite')!.click();
  flushSync();
  expect(uploadedGifs.has(gif)).toBe(false);
  expect(document.querySelector('.gif-select')).toBeNull();
  chatEntities.currentUser = null;
});
