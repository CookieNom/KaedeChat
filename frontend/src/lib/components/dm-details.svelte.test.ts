// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import DMDetails from './DMDetails.svelte';
import { chatEntities } from '$lib/stores/entities.svelte';
import type { Channel, UserSummary } from '$lib/chat/types';

const mocks = vi.hoisted(() => ({ api: vi.fn() }));
vi.mock('$lib/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/api/client')>()),
  api: mocks.api
}));

const viewer: UserSummary = {
  id: '1',
  origin_domain: 'chat.example',
  username: 'viewer',
  handle: 'viewer@chat.example',
  display_name: 'Viewer',
  avatar_hash: null,
  account_type: 'human'
};

const peer: UserSummary = {
  id: '2',
  origin_domain: 'chat.example',
  username: 'cookie',
  handle: 'cookie@chat.example',
  display_name: 'QA Cookie',
  avatar_hash: null,
  account_type: 'human'
};

const dm: Channel = {
  id: '10',
  origin_domain: 'chat.example',
  guild_id: null,
  guild_domain: null,
  name: null,
  topic: null,
  position: 0,
  parent_id: null,
  parent_domain: null,
  rate_limit_per_user: 0,
  last_message_id: null,
  last_message_domain: null,
  type: 1,
  recipients: [peer]
};

let component: ReturnType<typeof mount> | undefined;

afterEach(async () => {
  if (component) {
    await unmount(component);
    component = undefined;
  }
  chatEntities.clearSession();
  document.body.innerHTML = '';
  vi.restoreAllMocks();
  vi.resetAllMocks();
});

function button(label: string): HTMLButtonElement {
  const found = [...document.querySelectorAll('button')].find(
    (item) =>
      item.textContent?.trim() === label ||
      item.getAttribute('aria-label') === label ||
      item.querySelector('.app-context-menu-item-copy > span')?.textContent?.trim() === label
  );
  expect(found, label).toBeTruthy();
  return found!;
}

it('renders friend and more overlay buttons on the DM side-profile banner and handles relationship states', async () => {
  chatEntities.ingestCurrentUser(viewer);
  chatEntities.relationships.replace([]);
  mocks.api
    .mockResolvedValueOnce({ type: 'pending_out', user: peer, updated_at: '2026-12-29T00:00:00Z' })
    .mockResolvedValueOnce(undefined);

  component = mount(DMDetails, {
    target: document.body,
    props: {
      channel: dm,
      currentUser: viewer,
      drawer: false,
      onClose: vi.fn(),
      onProfile: vi.fn(),
      onMessage: vi.fn(),
      onSettings: vi.fn()
    }
  });
  flushSync();

  const bannerActions = document.querySelector('.banner .banner-actions')!;
  expect(bannerActions).not.toBeNull();
  const addBtn = button('Add Friend');
  expect(bannerActions.contains(addBtn)).toBe(true);
  expect(bannerActions.contains(button('More options'))).toBe(true);

  addBtn.click();
  await vi.waitFor(() => expect(button('Friend Request Sent')).toBeTruthy());
  expect(mocks.api).toHaveBeenCalledWith('/users/@me/relationships', {
    method: 'POST',
    body: JSON.stringify({ handle: '@cookie@chat.example' })
  });

  // Clicking pending-out opens cancel menu; clicking trigger again toggles it closed.
  const pendingBtn = button('Friend Request Sent');
  pendingBtn.click();
  await vi.waitFor(() => expect(button('Cancel Friend Request')).toBeTruthy());
  pendingBtn.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
  pendingBtn.click();
  flushSync();
  expect(document.querySelector('[role="menu"]')).toBeNull();

  // Reopen and switch directly to More options menu.
  pendingBtn.click();
  await vi.waitFor(() => expect(button('Cancel Friend Request')).toBeTruthy());
  const moreBtn = button('More options');
  moreBtn.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
  moreBtn.click();
  flushSync();
  expect(document.querySelector('[role="menu"]')?.getAttribute('aria-label')).toBe('More options');
  expect(button('Block User').disabled).toBe(false);
  expect(button('Copy Username')).toBeTruthy();
  expect(button('Copy User ID')).toBeTruthy();

  // Escape closes the menu and restores focus to More options.
  window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  flushSync();
  expect(document.querySelector('[role="menu"]')).toBeNull();
  expect(document.activeElement).toBe(moreBtn);

  // Incoming request shows pending badge and accept/decline actions.
  chatEntities.relationships.upsert({
    type: 'pending_in',
    user: peer,
    created_at: '2026-12-29T00:00:00Z',
    updated_at: '2026-12-29T00:00:00Z'
  });
  flushSync();
  expect(button('Respond to Friend Request').querySelector('.pending-badge')).not.toBeNull();

  // Blocked user disables the friend button with explanatory label/title.
  chatEntities.relationships.upsert({
    type: 'blocked',
    user: peer,
    created_at: '2026-12-29T00:00:00Z',
    updated_at: '2026-12-29T00:00:00Z'
  });
  flushSync();
  expect(button('Unblock this user to add them as a friend').disabled).toBe(true);
});

it('keeps banner menu inside drawer dialog and hides friend button for bots', async () => {
  const bot: UserSummary = { ...peer, id: '3', account_type: 'bot', username: 'helper' };
  const botDm: Channel = { ...dm, id: '11', recipients: [bot] };
  const onClose = vi.fn();
  const writeText = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue();

  component = mount(DMDetails, {
    target: document.body,
    props: {
      channel: botDm,
      currentUser: viewer,
      drawer: true,
      onClose,
      onProfile: vi.fn(),
      onMessage: vi.fn(),
      onSettings: vi.fn()
    }
  });
  flushSync();

  const dialog = document.querySelector<HTMLDialogElement>('dialog')!;
  expect(dialog.querySelector('[aria-label="Add Friend"]')).toBeNull();
  button('More options').click();
  await vi.waitFor(() => expect(dialog.querySelector('[role="menu"]')).not.toBeNull());
  button('Copy User ID').click();
  await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith('3@chat.example'));
});
