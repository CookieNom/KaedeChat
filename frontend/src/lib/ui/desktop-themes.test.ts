// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import { readFileSync } from 'node:fs';

beforeEach(() => {
  vi.resetModules();
  vi.useFakeTimers();
  localStorage.clear();
  document.head.innerHTML = '';
  document.adoptedStyleSheets = [];
  delete document.kaedeDesktopTheme;
});

afterEach(() => {
  vi.useRealTimers();
  delete window.__TAURI__;
});

it('reloads additions and edits, preserves the local choice across account updates, and restores defaults', async () => {
  let css = ':root { --accent: cyan; }';
  let themes = [{ id: 'Night.theme.css', name: 'Night', description: '', base: 'dark' }];
  const invoke = vi.fn(async () => ({ themes, css: themes.length ? css : null, skipped: [] }));
  window.__TAURI__ = {
    core: { invoke: invoke as NonNullable<typeof window.__TAURI__>['core']['invoke'] }
  };
  const { startDesktopThemes, selectDesktopTheme, desktopThemes } =
    await import('./desktop-themes');
  const { applyTheme } = await import('./theme');
  const stop = startDesktopThemes();
  try {
    await vi.advanceTimersByTimeAsync(0);
    expect(get(desktopThemes).themes).toHaveLength(1);
    selectDesktopTheme('Night.theme.css');
    await vi.advanceTimersByTimeAsync(0);
    applyTheme('light');
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(localStorage.getItem('kaede.theme')).toBe('light');
    expect(document.kaedeDesktopTheme?.sheet.cssRules[0].cssText).toBe(css);
    const sheet = document.kaedeDesktopTheme?.sheet;
    invoke.mockRejectedValueOnce(new Error('Desktop bridge temporarily unavailable'));
    await vi.advanceTimersByTimeAsync(2000);
    expect(get(desktopThemes).error).toContain('temporarily unavailable');
    expect(document.kaedeDesktopTheme?.sheet).toBe(sheet);
    expect(document.documentElement.dataset.theme).toBe('dark');
    css = ':root { --accent: pink; }';
    themes.push({ id: 'New.theme.css', name: 'New', description: '', base: 'light' });
    await vi.advanceTimersByTimeAsync(2000);
    expect(get(desktopThemes).themes).toHaveLength(2);
    expect(document.kaedeDesktopTheme?.sheet.cssRules[0].cssText).toBe(css);
    themes = [];
    await vi.advanceTimersByTimeAsync(2000);
    expect(get(desktopThemes).missing).toBe(true);
    expect(document.kaedeDesktopTheme).toBeUndefined();
    expect(document.adoptedStyleSheets).toHaveLength(0);
    expect(document.documentElement.dataset.theme).toBe('light');
    expect(localStorage.getItem('kaede.desktop-theme-cache')).toBeNull();
    selectDesktopTheme('');
    await vi.advanceTimersByTimeAsync(0);
    expect(get(desktopThemes).missing).toBe(false);
  } finally {
    stop();
  }
  const calls = invoke.mock.calls.length;
  await vi.advanceTimersByTimeAsync(4000);
  expect(invoke).toHaveBeenCalledTimes(calls);
});

it('restores the cache immediately, follows selections from another window, and ignores stale requests', async () => {
  localStorage.setItem('kaede.desktop-theme', 'Night.theme.css');
  localStorage.setItem(
    'kaede.desktop-theme-cache',
    JSON.stringify({ id: 'Night.theme.css', base: 'dark', css: ':root { --accent: cyan; }' })
  );
  let resolveOld: (value: unknown) => void = () => {};
  const invoke = vi
    .fn()
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveOld = resolve;
        })
    )
    .mockResolvedValue({
      themes: [{ id: 'Light.theme.css', name: 'Light', base: 'light', description: '' }],
      css: ':root { --accent: green; }',
      skipped: []
    });
  window.__TAURI__ = { core: { invoke } };
  const { startDesktopThemes, desktopThemes } = await import('./desktop-themes');
  const stop = startDesktopThemes();
  try {
    expect(document.documentElement.dataset.theme).toBe('dark');
    window.dispatchEvent(new Event('focus'));
    window.dispatchEvent(new Event('focus'));
    expect(invoke).toHaveBeenCalledOnce();
    window.dispatchEvent(
      new StorageEvent('storage', { key: 'kaede.desktop-theme', newValue: 'Light.theme.css' })
    );
    await vi.advanceTimersByTimeAsync(0);
    expect(document.documentElement.dataset.theme).toBe('light');
    resolveOld({ themes: [], css: null, skipped: [] });
    await vi.advanceTimersByTimeAsync(0);
    expect(get(desktopThemes).selected).toBe('Light.theme.css');
    expect(document.kaedeDesktopTheme?.sheet.cssRules[0].cssText).toContain('green');
  } finally {
    stop();
  }
});

it('does not load desktop themes in a browser', async () => {
  const { startDesktopThemes } = await import('./desktop-themes');
  startDesktopThemes()();
  expect(vi.getTimerCount()).toBe(0);
  expect(document.kaedeDesktopTheme).toBeUndefined();
  expect(document.adoptedStyleSheets).toHaveLength(0);
});

it('updates the Windows backing color only when the effective chat theme changes', async () => {
  const agent = vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('Windows NT 10.0');
  const setBackgroundColor = vi.fn().mockResolvedValue(undefined);
  const view = { label: 'main', setBackgroundColor };
  window.__TAURI__ = {
    core: { invoke: vi.fn() },
    webviewWindow: { getCurrentWebviewWindow: () => view }
  };
  try {
    const { applyTheme } = await import('./theme');
    applyTheme('dark');
    applyTheme('dark');
    applyTheme('light');
    view.label = 'voice-video';
    applyTheme('dark');
    expect(setBackgroundColor.mock.calls).toEqual([['#181715'], ['#f3efe8']]);
  } finally {
    agent.mockRestore();
  }
});

it.each([
  ['OLED', '#000000'],
  ['Cyberpunk Midnight', '#080b18']
])(
  'restores %s at startup and reuses its stylesheet until defaults are selected',
  async (name, background) => {
    const css = readFileSync(`../desktop/tauri/src-tauri/themes/${name}.theme.css`, 'utf8');
    localStorage.setItem('kaede.desktop-theme', name);
    localStorage.setItem(
      'kaede.desktop-theme-cache',
      JSON.stringify({ id: name, base: 'dark', css })
    );
    window.__TAURI__ = { core: { invoke: vi.fn() } };
    const otherSheet = new CSSStyleSheet();
    document.adoptedStyleSheets = [otherSheet];
    new Function(readFileSync('static/theme.js', 'utf8'))();
    const sheet = document.kaedeDesktopTheme?.sheet;
    expect(sheet?.cssRules[0].cssText).toContain(`--app-bg: ${background}`);
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(document.adoptedStyleSheets).toEqual([otherSheet, sheet]);
    const { applyDesktopTheme } = await import('./theme');
    applyDesktopTheme({ base: 'dark', css });
    expect(document.adoptedStyleSheets).toEqual([otherSheet, sheet]);
    applyDesktopTheme(null);
    expect(document.adoptedStyleSheets).toEqual([otherSheet]);
  }
);
