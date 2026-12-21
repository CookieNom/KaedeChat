// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { get } from 'svelte/store';
import Settings from '../../routes/(app)/settings/+page.svelte';
import { desktopThemes } from '$lib/ui/desktop-themes';
import { applyLocale } from '$lib/ui/locale';

const network = vi.hoisted(() => ({ api: vi.fn(), native: true, saveVoice: vi.fn() }));
vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api: network.api
}));
vi.mock('$lib/auth/config', () => ({
  loadAuthConfiguration: vi.fn().mockResolvedValue({ password_recovery_enabled: false })
}));
vi.mock('$lib/e2ee/client', () => ({
  initializeE2EE: vi.fn().mockRejectedValue(new Error('unavailable'))
}));
vi.mock('$lib/platform/native', async (original) => ({
  ...(await original<typeof import('$lib/platform/native')>()),
  isNativeDesktop: () => network.native,
  nativeInvoke: vi.fn(async (command: string, args: unknown) => {
    if (command === 'native_preferences_get')
      return {
        audio_quality: 'standard',
        screen_share_profile: 'smooth',
        noise_suppression: 'off',
        input_mode: 'voice_activity',
        vad_threshold: 0.02,
        opus_dtx: true,
        echo_cancellation: true,
        automatic_gain_control: true
      };
    if (command === 'native_preferences_set') return network.saveVoice(args);
    if (command === 'native_audio_devices')
      return { inputs: [], outputs: [], cameras: [], screens: [] };
    return {};
  })
}));
let component: ReturnType<typeof mount> | undefined;
let saved: Record<string, unknown>;
const save = () => document.querySelector<HTMLButtonElement>('[data-unsaved-bar] .unsaved-save');
function choose(selector: string, value: string) {
  const el = document.querySelector<HTMLSelectElement>(selector)!;
  const query = el.querySelector.bind(el);
  vi.spyOn(el, 'querySelector').mockImplementation((selector: string) =>
    selector === ':checked'
      ? (Array.from(el.options).find((option) => option.value === el.value) ?? null)
      : query(selector)
  );
  flushSync(() => {
    el.value = value;
    for (const option of el.options) option.selected = option.value === value;
    el.dispatchEvent(new Event('change', { bubbles: true }));
  });
}
function toggle(selector: string) {
  flushSync(() => document.querySelector<HTMLInputElement>(selector)!.click());
}
async function render() {
  component = mount(Settings, { target: document.body });
  flushSync();
  await vi.waitFor(() => expect(document.querySelector('#appearance select')).not.toBeNull());
}
beforeEach(() => {
  network.native = true;
  network.saveVoice.mockReset();
  localStorage.clear();
  applyLocale('en');
  desktopThemes.set({
    themes: [
      {
        id: 'cyberpunk-midnight.theme.css',
        name: 'Cyberpunk Midnight',
        description: '',
        base: 'dark'
      }
    ],
    selected: '',
    error: '',
    missing: false,
    skipped: []
  });
  saved = {
    locale: 'en-US',
    theme: 'system',
    dm_privacy: 'shared_guild',
    share_locale_with_bots: true,
    age_restricted_dm_commands_enabled: false,
    notification_settings: {}
  };
  network.api.mockReset().mockImplementation(async (path: string, options?: RequestInit) => {
    if (path === '/users/@me/settings') {
      if (options?.method === 'PATCH') saved = { ...saved, ...JSON.parse(String(options.body)) };
      return structuredClone(saved);
    }
    if (path === '/users/@me')
      return {
        id: '1',
        origin_domain: 'chat.example',
        username: 'User',
        handle: '@user@chat.example',
        age_assurance_state: 'adult'
      };
    if (path === '/users/@me/content-deletion') return { status: 'none' };
    if (path === '/e2ee/devices') return { devices: [] };
    return [];
  });
});
afterEach(async () => {
  if (component) await unmount(component);
  component = undefined;
  document.body.replaceChildren();
  applyLocale('en');
});

it('keeps an expired status cleared when saving other profile edits', async () => {
  const respond = network.api.getMockImplementation()!;
  network.api.mockImplementation(async (path: string, options?: RequestInit) => {
    const result = await respond(path, options);
    return path === '/users/@me' && !options?.method
      ? { ...result, custom_status: 'On holiday', custom_status_expires_at: '2020-01-01T00:00:00Z' }
      : result;
  });
  await render();
  expect(document.querySelector<HTMLTextAreaElement>('.status-field textarea')?.value).toBe('');
  expect(save()).toBeNull();
  const name = document.querySelector<HTMLInputElement>(
    '.profile-controls input[maxlength="100"]'
  )!;
  flushSync(() => {
    name.value = 'Cedar';
    name.dispatchEvent(new Event('input', { bubbles: true }));
  });
  flushSync(() => save()!.click());
  await vi.waitFor(() => {
    const patch = network.api.mock.calls.find(
      ([path, init]) => path === '/users/@me' && init?.method === 'PATCH'
    );
    const body = JSON.parse(patch![1].body);
    expect(body.display_name).toBe('Cedar');
    expect(body).not.toHaveProperty('custom_status');
  });
});

it('stages Cyberpunk Midnight, hides reverted edits, and persists only when Save is clicked', async () => {
  await render();
  expect(save()).toBeNull();
  const selector = '.desktop-theme-settings select';
  choose(selector, 'cyberpunk-midnight.theme.css');
  expect(save()?.disabled).toBe(false);
  expect(get(desktopThemes).selected).toBe('');
  expect(localStorage.getItem('kaede.desktop-theme')).toBeNull();
  choose(selector, '');
  expect(save()).toBeNull();
  choose(selector, 'cyberpunk-midnight.theme.css');
  network.api.mockRejectedValueOnce(new Error('offline'));
  flushSync(() => save()!.click());
  await vi.waitFor(() => expect(save()?.disabled).toBe(false));
  expect(get(desktopThemes).selected).toBe('');
  expect(localStorage.getItem('kaede.desktop-theme')).toBeNull();
  flushSync(() => save()!.click());
  expect(save()?.disabled).toBe(true);
  await vi.waitFor(() =>
    expect(document.querySelector<HTMLSelectElement>(selector)!.disabled).toBe(false)
  );
  expect(get(desktopThemes).selected).toBe('cyberpunk-midnight.theme.css');
  expect(save()).toBeNull();
  expect(localStorage.getItem('kaede.desktop-theme')).toBe('cyberpunk-midnight.theme.css');
  expect(document.querySelector('.settings-toast')?.textContent).toContain('saved');
  choose(selector, '');
  expect(save()?.disabled).toBe(false);
});

it('tracks account theme and language changes on web and keeps failed saves retryable', async () => {
  network.native = false;
  await render();
  expect(save()).toBeNull();
  toggle('#appearance input[value="dark"]');
  expect(save()?.disabled).toBe(false);
  expect(saved.theme).toBe('system');
  toggle('#appearance input[value="system"]');
  expect(save()).toBeNull();
  toggle('#appearance input[value="dark"]');
  choose('#appearance select', 'system');
  expect(save()?.disabled).toBe(false);
  network.api.mockRejectedValueOnce(new Error('offline'));
  flushSync(() => save()!.click());
  await vi.waitFor(() => expect(document.body.textContent).toContain('Could not reach the server'));
  expect(save()?.disabled).toBe(false);
  flushSync(() => save()!.click());
  await vi.waitFor(() =>
    expect(document.querySelector<HTMLSelectElement>('#appearance select')!.disabled).toBe(false)
  );
  expect(saved.locale).toBe('system');
  expect(document.documentElement.dataset.theme).toBe('dark');
  expect(save()).toBeNull();
});

it('preserves appearance and privacy drafts across sections and saves them together', async () => {
  await render();
  choose('.desktop-theme-settings select', 'cyberpunk-midnight.theme.css');
  toggle('#privacy input[name="age_restricted_dm_commands_enabled"]');
  choose('#privacy select', 'friends');
  for (const selector of [
    '#advanced input[type="checkbox"]',
    '#accessibility input[type="checkbox"]'
  ]) {
    toggle(selector);
    await vi.waitFor(() =>
      expect(document.querySelector<HTMLInputElement>(selector)!.disabled).toBe(false)
    );
    expect(save()?.disabled).toBe(false);
    expect(
      document.querySelector<HTMLInputElement>(
        '#privacy input[name="age_restricted_dm_commands_enabled"]'
      )!.checked
    ).toBe(true);
    expect(document.querySelector<HTMLSelectElement>('#privacy select')!.value).toBe('friends');
  }
  expect(saved.dm_privacy).toBe('shared_guild');
  expect(saved.age_restricted_dm_commands_enabled).toBe(false);
  expect(get(desktopThemes).selected).toBe('');
  flushSync(() => save()!.click());
  await vi.waitFor(() => expect(save()).toBeNull());
  expect(saved.dm_privacy).toBe('friends');
  expect(saved.age_restricted_dm_commands_enabled).toBe(true);
  expect(get(desktopThemes).selected).toBe('cyberpunk-midnight.theme.css');

  choose('#appearance select[name="spoiler-visibility"]', 'moderated');
  toggle('#appearance input[name="always_play_animated_guild_icons"]');
  toggle('#appearance input[name="always_play_animated_avatars"]');
  expect(save()?.disabled).toBe(false);
  flushSync(() => save()!.click());
  await vi.waitFor(() => expect(save()).toBeNull());
  expect(saved.notification_settings).toMatchObject({
    always_play_animated_guild_icons: true,
    show_moderated_spoilers: true,
    show_spoilers: false,
    always_play_animated_avatars: true
  });
});

it('uses one save action for account and voice changes and retries only the failed part', async () => {
  await render();
  const dtx = '#voice-devices .toggle-row input';
  toggle(dtx);
  expect(save()?.disabled).toBe(false);
  toggle(dtx);
  expect(save()).toBeNull();
  toggle(dtx);
  choose('#privacy select', 'friends');
  flushSync(() => document.querySelector<HTMLButtonElement>('.unsaved-discard')!.click());
  expect(document.querySelector<HTMLInputElement>(dtx)!.checked).toBe(true);
  expect(document.querySelector<HTMLSelectElement>('#privacy select')!.value).toBe('shared_guild');
  expect(network.saveVoice).not.toHaveBeenCalled();
  expect(save()).toBeNull();

  toggle(dtx);
  choose('#privacy select', 'friends');
  expect(
    Array.from(document.querySelectorAll('button')).filter((button) =>
      button.textContent?.trim().startsWith('Save')
    )
  ).toEqual([save()]);
  network.saveVoice.mockRejectedValueOnce(new Error('offline'));
  flushSync(() => save()!.click());
  await vi.waitFor(() => expect(document.querySelector('.unsaved-error')).not.toBeNull());
  expect(saved.dm_privacy).toBe('friends');
  expect(save()?.disabled).toBe(false);
  flushSync(() => save()!.click());
  await vi.waitFor(() => expect(save()).toBeNull());
  expect(network.api.mock.calls.filter(([, options]) => options?.method === 'PATCH')).toHaveLength(
    1
  );
  expect(network.saveVoice).toHaveBeenCalledTimes(2);
  expect(network.saveVoice).toHaveBeenLastCalledWith({
    preferences: expect.objectContaining({ opus_dtx: false })
  });
});

it('opens the avatar and banner file pickers when clicking the profile preview media', async () => {
  await render();
  const [avatarInput, bannerInput] = Array.from(
    document.querySelectorAll<HTMLInputElement>(
      '#profile .profile-media-actions input[type="file"]'
    )
  );
  expect(avatarInput).toBeDefined();
  expect(bannerInput).toBeDefined();

  const avatarClick = vi.spyOn(avatarInput, 'click').mockImplementation(() => {});
  const bannerClick = vi.spyOn(bannerInput, 'click').mockImplementation(() => {});

  const avatarTrigger = document.querySelector<HTMLButtonElement>(
    '#profile .picture .avatar-trigger'
  );
  const bannerTrigger = document.querySelector<HTMLButtonElement>(
    '#profile .profile-banner .profile-banner-trigger'
  );
  expect(avatarTrigger?.disabled).toBe(false);
  expect(bannerTrigger?.disabled).toBe(false);

  flushSync(() => avatarTrigger!.click());
  flushSync(() => bannerTrigger!.click());

  expect(avatarClick).toHaveBeenCalledTimes(1);
  expect(bannerClick).toHaveBeenCalledTimes(1);
});
