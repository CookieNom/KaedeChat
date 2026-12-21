<script lang="ts">
  import '../styles.css';
  import '@fontsource-variable/bricolage-grotesque/index.css';
  import '@fontsource-variable/inter/index.css';
  import '@fontsource-variable/inter/wght-italic.css';
  import '@fontsource-variable/jetbrains-mono/index.css';
  import { page } from '$app/state';
  import { afterNavigate, goto } from '$app/navigation';
  import { resolve } from '$app/paths';
  import {
    initializeNativeInstance,
    isNativeDesktop,
    rememberNativeRoute,
    storedNativeRoute
  } from '$lib/platform/native';
  import { applyLocale, storedLocale, setSystemLanguages } from '$lib/ui/locale';
  import { shouldAllowNativeContextMenu } from '$lib/ui/context-menu';
  import { nativeInvoke, type NativePlatformInfo } from '$lib/platform/native';
  import { applyTheme, storedTheme } from '$lib/ui/theme';
  import { startDesktopThemes } from '$lib/ui/desktop-themes';
  import { desktopDiagnostics } from '$lib/platform/diagnostics.svelte';
  import NativeDesktopLifecycle from '$lib/components/NativeDesktopLifecycle.svelte';
  import { clearActiveE2EEState } from '$lib/e2ee/client';
  import { onMount } from 'svelte';

  let { children } = $props();

  afterNavigate(({ to }) => {
    if (to && to.url.pathname !== '/voice-video')
      rememberNativeRoute(`${to.url.pathname}${to.url.search}${to.url.hash}`);
  });

  onMount(() => {
    const blockNativeContextMenu = (event: MouseEvent) => {
      if (event.defaultPrevented || shouldAllowNativeContextMenu(event.target)) return;
      event.preventDefault();
    };
    window.addEventListener('contextmenu', blockNativeContextMenu);
    const stopDesktopThemes = startDesktopThemes();
    void desktopDiagnostics.initialize();
    if (window.location.pathname === '/voice-video') {
      applyTheme(storedTheme(), false);
      return () => {
        window.removeEventListener('contextmenu', blockNativeContextMenu);
        stopDesktopThemes();
        desktopDiagnostics.dispose();
      };
    }
    const opened = window.__TAURI__?.event
      ?.listen<string>('kaede-notification-open', ({ payload }) => {
        if (/^\/(?:home\/[^/?#]+|g\/[^/?#]+\/[^/?#]+)$/.test(payload)) void goto(payload);
      })
      .catch(() => undefined);
    // Begin restoring a native session before any protected child route can
    // issue work. API calls also await the same single-flight promise.
    void initializeNativeInstance()
      .then((restored) => {
        if (!restored.authenticated || !isNativeDesktop()) return;
        if (page.url.searchParams.has('add-account')) return;
        const current = window.location.pathname;
        if (
          current === resolve('') ||
          current === resolve('login') ||
          current === resolve('register') ||
          current === resolve('forgot-password')
        ) {
          void goto(storedNativeRoute() ?? resolve('home'), { replace: true });
        }
      })
      .catch(() => {
        // The request layer retries transient native-vault failures and exposes
        // a useful error if the store remains unavailable.
      });
    applyLocale(storedLocale());
    const refreshLanguage = () => {
      if (isNativeDesktop()) {
        void nativeInvoke<NativePlatformInfo>('native_platform_info')
          .then((info) => {
            setSystemLanguages(info.locales?.length ? info.locales : undefined);
          })
          .catch(() => setSystemLanguages());
      } else setSystemLanguages();
    };
    refreshLanguage();
    window.addEventListener('languagechange', refreshLanguage);
    window.addEventListener('focus', refreshLanguage);
    applyTheme(storedTheme(), false);
    const colorScheme = window.matchMedia('(prefers-color-scheme: dark)');
    const colorSchemeChanged = () => {
      if (storedTheme() === 'system') applyTheme('system', false);
    };
    let clearingExpiredSession = false;
    const sessionExpired = () => {
      if (clearingExpiredSession) return;
      clearingExpiredSession = true;
      // IndexedDB is not guaranteed to finish once navigation tears down this
      // document. Remove the password-derived vault key and MLS state first,
      // then leave the protected route even if local storage itself is broken.
      void clearActiveE2EEState().finally(() => window.location.replace(resolve('login')));
    };
    const pageRestored = (event: PageTransitionEvent) => {
      // Never reveal a protected in-memory view restored from the back-forward
      // cache after logout; reload it so the API session guard runs again.
      if (event.persisted) window.location.reload();
    };
    window.addEventListener('kaede:session-expired', sessionExpired);
    window.addEventListener('pageshow', pageRestored);
    colorScheme.addEventListener('change', colorSchemeChanged);
    return () => {
      window.removeEventListener('contextmenu', blockNativeContextMenu);
      stopDesktopThemes();
      desktopDiagnostics.dispose();
      void opened?.then((unlisten) => unlisten?.());
      window.removeEventListener('languagechange', refreshLanguage);
      window.removeEventListener('focus', refreshLanguage);
      window.removeEventListener('kaede:session-expired', sessionExpired);
      window.removeEventListener('pageshow', pageRestored);
      colorScheme.removeEventListener('change', colorSchemeChanged);
    };
  });
</script>

{@render children()}
{#if page.url.pathname !== '/voice-video'}<NativeDesktopLifecycle />{/if}
