// @vitest-environment happy-dom
import { flushSync, mount, unmount } from 'svelte';
import { expect, it, vi } from 'vitest';
import Route from '../../routes/(app)/home/[dmId]/+page.svelte';
import { authenticatedGateway } from '$lib/gateway/runtime.svelte';
import { chatEntities } from '$lib/stores/entities.svelte';

const api = vi.hoisted(() => vi.fn());
vi.mock('$app/state', () => ({
  page: { params: { dmId: '2@chat.example' }, url: new URL('https://chat.example/home/2') }
}));
vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api
}));
vi.mock('$lib/auth/config', () => ({
  loadAuthConfiguration: async () => ({ gif_picker_enabled: false, e2ee_activation_enabled: false })
}));

it('updates the open DM and profile together without refreshing or changing another peer', async () => {
  const viewer = {
    id: '8',
    origin_domain: 'chat.example',
    username: 'Viewer',
    handle: 'Viewer@chat.example',
    display_name: null,
    avatar_hash: null
  };
  const peer = {
    ...viewer,
    id: '7',
    username: 'Peer',
    handle: 'Peer@chat.example',
    custom_status: 'Old'
  };
  const other = {
    ...peer,
    origin_domain: 'remote.example',
    username: 'Other',
    handle: 'Other@remote.example',
    custom_status: 'Away'
  };
  api.mockImplementation(async (path: string) => {
    if (path === '/users/@me') return viewer;
    if (path === '/users/@me/channels') {
      return [peer, other].map((user, index) => ({
        id: String(index + 2),
        origin_domain: 'chat.example',
        guild_id: null,
        type: 1,
        recipients: [user],
        encryption_mode: 'plaintext'
      }));
    }
    return [];
  });
  chatEntities.ingestCurrentUser(viewer);
  chatEntities.setPresence(peer, 'online');
  chatEntities.setPresence(other, 'online');
  const component = mount(Route, { target: document.body });
  try {
    await vi.waitFor(() =>
      expect(document.querySelector('.home-dm-list')?.textContent).toContain('Old')
    );
    const [active, control] = document.querySelectorAll<HTMLAnchorElement>('.home-dm-list a');
    active.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
    flushSync();
    Array.from(document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]'))
      .find((item) => item.textContent?.includes('View Profile'))!
      .click();
    flushSync();
    const profile = document.querySelector('[aria-label="Peer\'s profile"]')!;
    expect(profile.textContent).toContain('Old');
    const more = profile.querySelector<HTMLButtonElement>(
      '.user-popover-banner-actions button:last-child'
    )!;
    api.mockClear();
    for (const status of ['Reading', null]) {
      authenticatedGateway.client.dispatchEvent(
        new CustomEvent('dispatch', {
          detail: { t: 'USER_UPDATE', d: { ...peer, custom_status: status }, s: status ? 2 : 3 }
        })
      );
      flushSync();
      for (const surface of [active, profile]) {
        expect(surface.isConnected).toBe(true);
        expect(surface.textContent).not.toContain(status ? 'Old' : 'Reading');
        if (status) expect(surface.textContent).toContain(status);
      }
      expect(control.textContent).toContain('Away');
    }
    expect(api).not.toHaveBeenCalled();
    more.click();
    flushSync();
    expect(more.getAttribute('aria-expanded')).toBe('true');
  } finally {
    await unmount(component);
    chatEntities.clearSession();
  }
});
