// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';
import ShoppingPrompt from './ShoppingPrompt.svelte';
import { shopping } from './shopping.svelte';

const mocks = vi.hoisted(() => ({ api: vi.fn(), isNativeDesktop: vi.fn() }));
vi.mock('$lib/api/client', () => mocks);
vi.mock('$lib/platform/native', () => mocks);

afterEach(() => {
  shopping.reset();
  vi.resetAllMocks();
});

it('starts disabled and waits for an explicit, single save of the privacy preference', async () => {
  const pending = { available: true, mode: 'disabled', prompt: true, rules: [] };
  mocks.api.mockResolvedValueOnce(pending);
  await shopping.load();
  const prompt = mount(ShoppingPrompt, { target: document.body, props: { domain: 'home.test' } });
  try {
    flushSync();
    const dialog = document.querySelector('dialog')!;
    const selected = () => dialog.querySelector<HTMLInputElement>('input:checked')!.value;
    expect(selected()).toBe('disabled');
    flushSync(() => dialog.querySelector<HTMLInputElement>('input[value=privacy]')!.click());
    expect(selected()).toBe('privacy');
    expect(shopping.state.mode).toBe('disabled');
    expect(mocks.api).toHaveBeenCalledTimes(1);
    const save = dialog.querySelector<HTMLButtonElement>('button.primary-button')!;
    mocks.api.mockResolvedValueOnce({ ...pending, mode: 'privacy', prompt: false });
    flushSync(() => save.click());
    expect(save.disabled).toBe(true);
    save.click();
    await tick();
    expect(mocks.api).toHaveBeenCalledTimes(2);
    expect(mocks.api).toHaveBeenLastCalledWith('/users/@me/shopping-links?format=2&platform=web', {
      method: 'PUT',
      body: JSON.stringify({ mode: 'privacy' })
    });
    expect(shopping.state.mode).toBe('privacy');
    expect(dialog.open).toBe(false);
  } finally {
    await unmount(prompt);
  }
});

it('discards a delayed response from a previous desktop account', async () => {
  mocks.isNativeDesktop.mockReturnValue(true);
  mocks.api.mockResolvedValueOnce({
    prompt: false,
    mode: 'extended',
    rules: [{ host: 'shop.test' }]
  });
  const load = shopping.load();
  shopping.reset();
  await load;
  expect(mocks.api).toHaveBeenCalledWith(
    '/users/@me/shopping-links/open?format=2&platform=desktop',
    {
      method: 'POST'
    }
  );
  expect(shopping.state.mode).toBe('disabled');
  expect(shopping.state.rules).toEqual([]);
});
