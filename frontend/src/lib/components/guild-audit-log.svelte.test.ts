// @vitest-environment happy-dom
import { expect, it, vi } from 'vitest';
import { mount, unmount } from 'svelte';
import GuildAuditLog from './GuildAuditLog.svelte';
import type { Guild } from '$lib/chat/types';

const api = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api
}));

it('keeps earlier events after a failed scroll and retries at the same cursor', async () => {
  const event = (id: number) => ({
    id: String(id),
    actor_id: '2',
    actor_domain: 'chat.example',
    action_type: 1000,
    target_type: 'member',
    changes: [],
    created_at: '2026-08-26T12:00:00Z'
  });
  api
    .mockResolvedValueOnce(Array.from({ length: 50 }, (_, i) => event(59 - i)))
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce([event(10), event(9)]);
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      constructor(private callback: IntersectionObserverCallback) {}
      observe(target: Element) {
        this.callback(
          [{ isIntersecting: true, target } as IntersectionObserverEntry],
          this as unknown as IntersectionObserver
        );
      }
      disconnect() {}
    }
  );
  const component = mount(GuildAuditLog, {
    target: document.body,
    props: { guild: { id: '1', origin_domain: 'chat.example' } as Guild, members: [] }
  });
  try {
    await vi.waitFor(() => expect(document.querySelector('[role="alert"]')).not.toBeNull());
    expect(document.querySelectorAll('article')).toHaveLength(50);
    expect(api).toHaveBeenCalledTimes(2);
    expect(api.mock.calls[1][0]).toContain('before=10');
    document.querySelector<HTMLButtonElement>('[role="alert"] button')!.click();
    await vi.waitFor(() => expect(document.querySelectorAll('article')).toHaveLength(51));
    expect(api.mock.calls[2][0]).toBe(api.mock.calls[1][0]);
    expect(document.querySelector('[role="alert"]')).toBeNull();
  } finally {
    await unmount(component);
    vi.unstubAllGlobals();
  }
});
