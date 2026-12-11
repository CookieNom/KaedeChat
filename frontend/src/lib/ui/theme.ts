export type ThemePreference = 'system' | 'light' | 'dark';

declare global {
  interface Document {
    kaedeDesktopTheme?: { sheet: CSSStyleSheet; css: string };
  }
}

let desktopBase: ThemePreference | null = null;
let windowBackground: string | undefined;

export function applyDesktopTheme(theme: { base: ThemePreference; css: string } | null): void {
  desktopBase = theme?.base ?? null;
  // CSSOM styles work under the static app's strict style-src policy.
  const active = document.kaedeDesktopTheme;
  if (theme) {
    const sheet = active?.sheet ?? new CSSStyleSheet();
    if (active?.css !== theme.css) sheet.replaceSync(theme.css);
    if (document.adoptedStyleSheets.at(-1) !== sheet) {
      document.adoptedStyleSheets = [
        ...document.adoptedStyleSheets.filter((item) => item !== sheet),
        sheet
      ];
    }
    document.kaedeDesktopTheme = { sheet, css: theme.css };
  } else if (active) {
    document.adoptedStyleSheets = document.adoptedStyleSheets.filter(
      (item) => item !== active.sheet
    );
    delete document.kaedeDesktopTheme;
  }
  applyTheme(storedTheme(), false);
}

export function storedTheme(): ThemePreference {
  try {
    const stored = localStorage.getItem('kaede.theme');
    if (stored === 'light' || stored === 'dark') return stored;
  } catch {
    // Hardened browser contexts may expose storage but deny access.
  }
  return 'system';
}

export function applyTheme(theme: ThemePreference, persist = true): void {
  const effectiveTheme = desktopBase ?? theme;
  if (document.documentElement.dataset.theme !== effectiveTheme) {
    document.documentElement.dataset.theme = effectiveTheme;
  }
  if (persist) {
    try {
      localStorage.setItem('kaede.theme', theme);
    } catch {
      // The current page still receives the theme when storage is unavailable.
    }
  }

  const dark =
    effectiveTheme === 'dark' ||
    (effectiveTheme === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
  const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  const color = dark ? '#181715' : '#f3efe8';
  if (meta && meta.content !== color) meta.content = color;
  if (
    color !== windowBackground &&
    window.__TAURI__?.webviewWindow &&
    /Windows/i.test(navigator.userAgent)
  ) {
    const view = window.__TAURI__.webviewWindow.getCurrentWebviewWindow();
    if (view.label === 'main') {
      windowBackground = color;
      void view.setBackgroundColor(color).catch(() => {
        if (windowBackground === color) windowBackground = undefined;
      });
    }
  }
}
