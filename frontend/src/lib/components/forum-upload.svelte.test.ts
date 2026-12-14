// @vitest-environment happy-dom
import { expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { Channel, Guild } from '$lib/chat/types';
import type { PendingUpload } from '$lib/media/uploads';
import ForumView from './ForumView.svelte';

it('keeps attachment-only posts blocked through processing and allows a queued encrypted starter', async () => {
  const uploads = $state<PendingUpload[]>([
    { key: 'file', file: new File(['data'], 'notes.pdf'), status: 'uploading', progress: 0 }
  ]);
  const target = document.createElement('div');
  const component = mount(ForumView, {
    target,
    props: {
      guild: { id: '1', origin_domain: 'chat.example' } as Guild,
      forum: { id: '2', origin_domain: 'chat.example', type: 15 } as Channel,
      posts: [],
      canCreate: true,
      uploads,
      onCreate: vi.fn(),
      onRemoveUpload: vi.fn()
    }
  });
  try {
    flushSync(() => target.querySelector<HTMLButtonElement>('.new-post')!.click());
    const title = target.querySelector<HTMLInputElement>('input[required]')!;
    title.value = 'Notes';
    flushSync(() => title.dispatchEvent(new Event('input')));
    const submit = target.querySelector<HTMLButtonElement>('.submit-post')!;
    const bar = target.querySelector('[role="progressbar"]')!;
    expect(bar.hasAttribute('aria-valuenow')).toBe(false);
    flushSync(() => (uploads[0].progress = 45));
    expect(bar.getAttribute('aria-valuenow')).toBe('45');
    flushSync(() => (uploads[0].progress = 100));
    expect(bar.hasAttribute('aria-valuenow')).toBe(false);
    expect(submit.disabled).toBe(true);
    flushSync(() => (uploads[0].status = 'ready'));
    expect(target.querySelector('[role="progressbar"]')).toBeNull();
    expect(submit.disabled).toBe(false);
  } finally {
    await unmount(component);
  }
});
