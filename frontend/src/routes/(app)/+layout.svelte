<script lang="ts">
  import { t } from '$lib/ui/locale';

  import { api, userErrorMessage } from '$lib/api/client';
  import { applyTtsPreferences } from '$lib/chat/tts';
  import { entityKey } from '$lib/chat/refs';
  import LanguageSuggestion from '$lib/components/LanguageSuggestion.svelte';
  import IncomingCall from '$lib/components/IncomingCall.svelte';
  import AppInbox from '$lib/components/AppInbox.svelte';
  import CommandSwitcher from '$lib/components/CommandSwitcher.svelte';
  import InteractionOverlay from '$lib/components/InteractionOverlay.svelte';
  import { authenticatedGateway } from '$lib/gateway/runtime.svelte';
  import {
    browserNotifications,
    shouldOfferBrowserNotificationPrompt,
    type GuildNotificationPreference
  } from '$lib/notifications/browser.svelte';
  import { initializeNativeInstance, isNativeDesktop } from '$lib/platform/native';
  import { guildNavigation } from '$lib/stores/guild-navigation.svelte';
  import { guildPrivacy, type GuildPrivacySettings } from '$lib/stores/guild-privacy.svelte';
  import { animatedMedia } from '$lib/ui/animated-media.svelte';
  import { developerMode } from '$lib/ui/developer-mode.svelte';
  import { applyLocale } from '$lib/ui/locale';
  import { applyTheme, type ThemePreference } from '$lib/ui/theme';
  import { onMount, tick } from 'svelte';
  import { contentSafety } from '$lib/chat/content-safety.svelte';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { mediaUploads } from '$lib/stores/media-uploads.svelte';
  import Toast from '$lib/components/Toast.svelte';
  import { presenceControl, type PresenceStatePayload } from '$lib/stores/presence.svelte';

  import ShoppingPrompt from '$lib/vendor/ShoppingPrompt.svelte';
  import { shopping } from '$lib/vendor/shopping.svelte';
  import { untrack } from 'svelte';
  const shoppingAccount = $derived(
    chatEntities.currentUser ? entityKey(chatEntities.currentUser) : ''
  );
  $effect(() => {
    if (!shoppingAccount) return;
    untrack(() => {
      if (!document.hidden) void shopping.load();
    });
    const refresh = () => {
      if (!document.hidden) void shopping.load();
    };
    document.addEventListener('visibilitychange', refresh);
    document.addEventListener('click', shopping.activate, true);
    document.addEventListener('auxclick', shopping.activate, true);
    return () => {
      document.removeEventListener('visibilitychange', refresh);
      document.removeEventListener('click', shopping.activate, true);
      document.removeEventListener('auxclick', shopping.activate, true);
      shopping.reset();
    };
  });
  let { children } = $props();
  let notificationSettingsLoaded = $state(false);
  let notificationPromptBusy = $state(false);
  let notificationPromptError = $state('');
  let notificationPromptHeight = $state(0);
  let notificationRetryBusy = $state(false);
  let notificationController: AbortController | null = null;
  let userSettingsRequest: Promise<void> | null = null;
  let guildPreferenceRequest: Promise<void> | null = null;
  let guildPrivacyRequest: Promise<void> | null = null;
  let lastGatewayState = '';
  const canCheckMessages = $derived(
    authenticatedGateway.status.state === 'connected' ||
      authenticatedGateway.status.state === 'degraded'
  );
  const resuming = $derived(contentSafety.resuming && !contentSafety.error);
  let workspace: HTMLDivElement;
  let showDelayNotice = $state(false);
  $effect(() => {
    if (contentSafety.ready) {
      showDelayNotice = false;
      return;
    }
    // Use one grace period across retries and the ensuing availability check.
    const timer = setTimeout(() => (showDelayNotice = true), 2000);
    return () => clearTimeout(timer);
  });
  $effect.pre(() => {
    if (!resuming) return;
    // Top-layer dialogs and portalled menus can escape an inert ancestor.
    // Unmount those views just as we do for a full session reset.
    if (
      Array.from(document.querySelectorAll('dialog[open], [role="dialog"], [role="menu"]')).some(
        (overlay) => overlay.getClientRects().length > 0
      ) ||
      workspace.querySelector('iframe') ||
      Array.from(workspace.querySelectorAll<HTMLMediaElement>('audio, video')).some(
        (media) => !media.paused
      )
    ) {
      contentSafety.resuming = false;
      return;
    }
    const focused = document.activeElement;
    if (!(focused instanceof HTMLElement) || !workspace.contains(focused)) return;
    return () => {
      void tick().then(() => {
        if (contentSafety.ready && document.activeElement === document.body && focused.isConnected)
          focused.focus({ preventScroll: true });
      });
    };
  });
  const showNotificationPrompt = $derived(
    notificationSettingsLoaded &&
      chatEntities.currentUser &&
      !browserNotifications.isPromptDismissed(chatEntities.currentUser) &&
      (notificationPromptError ||
        shouldOfferBrowserNotificationPrompt(
          browserNotifications.supported,
          browserNotifications.permission,
          browserNotifications.enabled,
          browserNotifications.promptHandled,
          browserNotifications.configured
        ))
  );

  $effect(() => {
    const user = chatEntities.currentUser;
    if (!isNativeDesktop() || !user || !contentSafety.ready) return;
    let current = true;
    void import('$lib/e2ee/client')
      .then(({ initializeE2EE }) => {
        if (current) return initializeE2EE(user);
      })
      .catch(() => {
        // Opening an encrypted room retries initialization and surfaces any error.
      });
    return () => {
      current = false;
    };
  });

  interface UserSettingsPayload {
    theme: ThemePreference;
    locale: string;
    dm_privacy?: 'everyone' | 'shared_guild' | 'friends';
    default_guild_dms?: boolean;
    presence_preference: 'online' | 'idle' | 'dnd' | 'invisible';
    presence_state?: PresenceStatePayload;
    notification_settings: Record<string, unknown>;
  }

  function requestWasAborted(caught: unknown): boolean {
    return caught instanceof DOMException && caught.name === 'AbortError';
  }

  function isTransientRefreshError(caught: unknown): boolean {
    if (requestWasAborted(caught)) return false;
    if (
      caught &&
      typeof caught === 'object' &&
      'status' in caught &&
      typeof (caught as { status?: unknown }).status === 'number'
    ) {
      const status = (caught as { status: number }).status;
      return status === 0 || status === 502 || status === 503 || status === 504;
    }
    return caught instanceof TypeError;
  }

  function refreshUserSettings(): Promise<void> {
    if (userSettingsRequest) return userSettingsRequest;
    const controller = notificationController;
    const signal = controller?.signal;
    const run = async (attempt: number): Promise<void> => {
      try {
        const {
          theme,
          locale,
          dm_privacy,
          default_guild_dms,
          presence_preference,
          presence_state,
          notification_settings
        } = await api<UserSettingsPayload>('/users/@me/settings', { signal });
        if (controller?.signal.aborted || notificationController !== controller) return;
        applyTheme(theme);
        applyLocale(locale);
        guildPrivacy.applyUserSettings({ dm_privacy, default_guild_dms });
        if (presence_state) {
          presenceControl.apply(presence_state);
        } else {
          presenceControl.applyFallbackPreference(presence_preference);
        }
        authenticatedGateway.client.rememberPresence(presence_preference);
        developerMode.apply(notification_settings);
        animatedMedia.apply(notification_settings);
        browserNotifications.apply(notification_settings);
        applyTtsPreferences(notification_settings);
        notificationSettingsLoaded = true;
        browserNotifications.clearHealthIssue('settings');
      } catch (caught) {
        if (
          requestWasAborted(caught) ||
          controller?.signal.aborted ||
          notificationController !== controller
        )
          return;
        if (attempt === 0 && isTransientRefreshError(caught)) {
          await new Promise((resolve) => window.setTimeout(resolve, 400));
          if (controller?.signal.aborted || notificationController !== controller) return;
          return run(1);
        }
        browserNotifications.reportHealthIssue(
          'settings',
          userErrorMessage(caught, $t('ui_could_not_load_notification_settings_notifica_0921d755'))
        );
      }
    };
    userSettingsRequest = run(0).finally(() => {
      userSettingsRequest = null;
    });
    return userSettingsRequest;
  }

  function refreshGuildNotificationPreferences(): Promise<void> {
    if (guildPreferenceRequest) return guildPreferenceRequest;
    const controller = notificationController;
    const run = async (attempt: number): Promise<void> => {
      try {
        const preferences = await api<GuildNotificationPreference[]>(
          '/users/@me/guild-notification-settings',
          { signal: controller?.signal }
        );
        if (controller?.signal.aborted || notificationController !== controller) return;
        browserNotifications.applyGuildPreferences(preferences);
      } catch (caught: unknown) {
        if (
          requestWasAborted(caught) ||
          controller?.signal.aborted ||
          notificationController !== controller
        )
          return;
        if (attempt === 0 && isTransientRefreshError(caught)) {
          await new Promise((resolve) => window.setTimeout(resolve, 400));
          if (controller?.signal.aborted || notificationController !== controller) return;
          return run(1);
        }
        browserNotifications.reportHealthIssue(
          'guild-preferences',
          userErrorMessage(caught, $t('ui_could_not_load_guild_notification_preferences_f7a391ff'))
        );
      }
    };
    guildPreferenceRequest = run(0).finally(() => {
      guildPreferenceRequest = null;
    });
    return guildPreferenceRequest;
  }

  function refreshGuildPrivacyPreferences(): Promise<void> {
    if (guildPrivacyRequest) return guildPrivacyRequest;
    const controller = notificationController;
    guildPrivacyRequest = api<GuildPrivacySettings[]>('/users/@me/guild-privacy-settings', {
      signal: controller?.signal
    })
      .then((preferences) => {
        if (controller?.signal.aborted || notificationController !== controller) return;
        guildPrivacy.applyOverrides(preferences);
      })
      .catch(() => {
        // Guild privacy defaults safely to userSettings.default_guild_dms until loaded.
      })
      .finally(() => {
        guildPrivacyRequest = null;
      });
    return guildPrivacyRequest;
  }

  async function retryNotificationHealth(): Promise<void> {
    if (notificationRetryBusy) return;
    notificationRetryBusy = true;
    try {
      if (
        browserNotifications.enabled &&
        browserNotifications.supported &&
        browserNotifications.permission !== 'granted'
      ) {
        await browserNotifications.requestPermission();
      }
      await Promise.all([
        refreshUserSettings(),
        refreshGuildNotificationPreferences(),
        refreshGuildPrivacyPreferences()
      ]);
      browserNotifications.retryPending();
    } finally {
      notificationRetryBusy = false;
    }
  }

  onMount(() => {
    const controller = new AbortController();
    notificationController = controller;
    // Avoid browser form history in chat and settings. Respect explicit autofill hints.
    document.addEventListener(
      'focus',
      (event) => {
        const field = event.target;
        if (
          (field instanceof HTMLTextAreaElement ||
            (field instanceof HTMLInputElement && ['text', 'search'].includes(field.type))) &&
          !field.hasAttribute('autocomplete')
        ) {
          field.autocomplete = 'off';
        }
      },
      { capture: true, signal: controller.signal }
    );
    let disposed = false;

    function recoverNotificationHealth() {
      if (!notificationSettingsLoaded || browserNotifications.hasHealthIssue('settings')) {
        void refreshUserSettings();
      }
      if (browserNotifications.hasHealthIssue('guild-preferences')) {
        void refreshGuildNotificationPreferences();
      }
    }

    function refreshPreferencesWhenBackgrounded() {
      if (document.visibilityState === 'visible' && document.hasFocus()) {
        browserNotifications.handleAppActive();
      }
      if (!notificationSettingsLoaded || browserNotifications.hasHealthIssue('settings')) {
        void refreshUserSettings();
      }
      void refreshGuildNotificationPreferences();
      void refreshGuildPrivacyPreferences();
      void guildNavigation.load(true);
    }

    function handleWindowFocus() {
      browserNotifications.handleAppActive();
      recoverNotificationHealth();
    }

    function handleOnline() {
      recoverNotificationHealth();
      void refreshGuildPrivacyPreferences();
    }

    developerMode.reset();
    animatedMedia.reset();
    browserNotifications.setHealthRecoveryHandler(recoverNotificationHealth);
    void initializeNativeInstance()
      .then(() => {
        if (!disposed) authenticatedGateway.start();
      })
      .catch((caught: unknown) => {
        if (disposed) return;
        authenticatedGateway.reportStartupFailure(
          userErrorMessage(caught, $t('ui_live_updates_could_not_start_because_the_desk_8f9c9d71'))
        );
      });
    browserNotifications.refreshPromptPreference();
    void refreshUserSettings();
    void refreshGuildNotificationPreferences();
    void refreshGuildPrivacyPreferences();
    void guildNavigation.load();
    window.addEventListener('blur', refreshPreferencesWhenBackgrounded);
    window.addEventListener('focus', handleWindowFocus);
    window.addEventListener('online', handleOnline);
    document.addEventListener('visibilitychange', refreshPreferencesWhenBackgrounded);
    const guildPreferenceRefreshTimer = window.setInterval(() => {
      if (!notificationSettingsLoaded || browserNotifications.hasHealthIssue('settings')) {
        void refreshUserSettings();
      }
      void refreshGuildNotificationPreferences();
      void refreshGuildPrivacyPreferences();
    }, 60_000);
    return () => {
      disposed = true;
      controller.abort();
      if (notificationController === controller) notificationController = null;
      window.clearInterval(guildPreferenceRefreshTimer);
      window.removeEventListener('blur', refreshPreferencesWhenBackgrounded);
      window.removeEventListener('focus', handleWindowFocus);
      window.removeEventListener('online', handleOnline);
      document.removeEventListener('visibilitychange', refreshPreferencesWhenBackgrounded);
      browserNotifications.setHealthRecoveryHandler(null);
      authenticatedGateway.stop();
      developerMode.reset();
      animatedMedia.reset();
      browserNotifications.disable();
      guildPrivacy.reset();
      guildNavigation.reset();
      mediaUploads.reset();
    };
  });

  $effect(() => {
    const gatewayState = authenticatedGateway.status.state;
    const reconnected = gatewayState === 'connected' && lastGatewayState !== 'connected';
    lastGatewayState = gatewayState;
    if (!reconnected || !notificationController) return;
    if (!notificationSettingsLoaded || browserNotifications.hasHealthIssue('settings')) {
      void refreshUserSettings();
    }
    if (browserNotifications.hasHealthIssue('guild-preferences')) {
      void refreshGuildNotificationPreferences();
    }
  });

  function dismissNotificationPrompt() {
    if (chatEntities.currentUser) browserNotifications.dismissPrompt(chatEntities.currentUser);
    notificationPromptError = '';
  }

  async function enableBrowserNotifications() {
    const user = chatEntities.currentUser;
    const controller = notificationController;
    if (notificationPromptBusy || !user || !controller) return;
    const current = () =>
      !controller.signal.aborted &&
      chatEntities.currentUser &&
      entityKey(chatEntities.currentUser) === entityKey(user) &&
      !browserNotifications.isPromptDismissed(user);
    notificationPromptBusy = true;
    notificationPromptError = '';
    try {
      const permission = await browserNotifications.requestPermission();
      if (!current()) return;
      if (permission !== 'granted') {
        notificationPromptError = browserNotifications.permissionError
          ? browserNotifications.permissionError
          : permission === 'denied'
            ? 'Notifications are blocked in this browser’s site permissions. Allow them and try again.'
            : 'Notification permission was not granted. Try again when you are ready.';
        return;
      }
      const latest = await api<UserSettingsPayload>('/users/@me/settings', {
        signal: controller.signal
      });
      if (!current()) return;
      const updated = await api<UserSettingsPayload>('/users/@me/settings', {
        method: 'PATCH',
        signal: controller.signal,
        body: JSON.stringify({
          notification_settings: {
            ...latest.notification_settings,
            browser_notifications: true
          }
        })
      });
      if (!current()) return;
      browserNotifications.apply(updated.notification_settings);
      browserNotifications.markPromptHandled();
    } catch (caught) {
      if (!current()) return;
      notificationPromptError = userErrorMessage(
        caught,
        `Could not enable ${isNativeDesktop() ? 'desktop' : 'browser'} notifications. Try again in settings.`
      );
    } finally {
      notificationPromptBusy = false;
    }
  }
</script>

<div
  bind:this={workspace}
  class="authenticated-workspace"
  inert={resuming}
  style:--notification-space={showNotificationPrompt ? `${notificationPromptHeight + 20}px` : '0px'}
>
  {#if contentSafety.ready || resuming}
    <AppInbox />
    {@render children()}
  {:else}
    <div class="workspace-placeholder" aria-hidden="true">
      <strong>Kaede</strong>
      {#if !contentSafety.error}<span></span>{/if}
    </div>
  {/if}
</div>
{#if !contentSafety.ready && (contentSafety.error || (canCheckMessages && (showDelayNotice || !resuming)) || authenticatedGateway.status.state === 'connecting')}
  <div class="content-safety-check" role="status">
    <strong
      >{contentSafety.error
        ? $t('safety_unavailable')
        : canCheckMessages
          ? $t('safety_checking')
          : $t('safety_wait_connection')}</strong
    >
    {#if contentSafety.error}
      <p>{contentSafety.error}</p>
      {#if !canCheckMessages}<p>{$t('safety_wait_connection')}</p>{/if}
      <button
        type="button"
        disabled={!canCheckMessages}
        onclick={() => void authenticatedGateway.retryContentSafety().catch(() => undefined)}
        >{$t('ui_try_again_d8b8392e')}</button
      >
    {/if}
  </div>
{/if}
{#if contentSafety.ready}<CommandSwitcher />{/if}
<IncomingCall ready={notificationSettingsLoaded} />
{#if chatEntities.currentUser}<ShoppingPrompt
    domain={chatEntities.currentUser.origin_domain}
  />{/if}
{#if notificationSettingsLoaded}<LanguageSuggestion />{/if}
{#if contentSafety.ready}<InteractionOverlay />{/if}
{#if mediaUploads.notifications.length > 0}
  {@const activeMediaToast = mediaUploads.notifications[0]}
  <Toast
    message={activeMediaToast.message}
    tone={activeMediaToast.kind}
    onDismiss={() => mediaUploads.dismissNotification(activeMediaToast.id)}
  />
{/if}

{#if !contentSafety.error && ((authenticatedGateway.status.state === 'reconnecting' && showDelayNotice) || authenticatedGateway.status.state === 'offline' || (authenticatedGateway.status.state === 'degraded' && contentSafety.ready))}
  <aside
    class="realtime-status"
    class:offline={authenticatedGateway.status.state === 'offline'}
    class:degraded={authenticatedGateway.status.state === 'degraded'}
    role={authenticatedGateway.status.state === 'offline' ||
    authenticatedGateway.status.state === 'degraded'
      ? 'alert'
      : 'status'}
    aria-live="polite"
  >
    <span aria-hidden="true"
      >{authenticatedGateway.status.state === 'reconnecting' ? '↻' : '!'}</span
    >
    <span>{authenticatedGateway.status.message}</span>
  </aside>
{/if}

{#if showNotificationPrompt}
  <aside
    class="notification-opt-in"
    aria-labelledby="notification-opt-in-title"
    bind:offsetHeight={notificationPromptHeight}
  >
    <div>
      <strong id="notification-opt-in-title">{$t('ui_stay_up_to_date_3fea6421')}</strong>
      <p>
        {$t('ui_enable_value0_notifications_for_direct_messag_1f91056f', {
          value0: String(isNativeDesktop() ? 'desktop' : 'browser')
        })}
      </p>
      {#if notificationPromptError}<small role="alert">{notificationPromptError}</small>{/if}
    </div>
    <div class="notification-opt-in-actions">
      <button type="button" onclick={dismissNotificationPrompt}>{$t('ui_not_now_a0e63d7c')}</button>
      <button
        class="notification-opt-in-primary"
        type="button"
        disabled={notificationPromptBusy ||
          !browserNotifications.supported ||
          browserNotifications.permission === 'denied'}
        onclick={() => void enableBrowserNotifications()}
      >
        {notificationPromptBusy
          ? $t('ui_enabling_e22c2423')
          : $t('ui_enable_notifications_682be64a')}
      </button>
    </div>
  </aside>
{/if}

{#if browserNotifications.health.message && browserNotifications.health.message !== browserNotifications.dismissedHealthMessage}
  <aside class="notification-health" role="alert" aria-live="polite">
    <div>
      <strong>{$t('ui_notifications_need_attention_78a1240f')}</strong>
      <p>{browserNotifications.health.message}</p>
      {#if browserNotifications.health.pendingCount > 0}
        <small>
          {$t('ui_value0_notification_value1_waiting_to_be_deli_bfb7771d', {
            value0: String(browserNotifications.health.pendingCount),
            value1: String(browserNotifications.health.pendingCount === 1 ? '' : 's')
          })}
        </small>
      {/if}
    </div>
    <div class="notification-health-actions">
      <button type="button" onclick={() => browserNotifications.dismissHealth()}
        >{$t('ui_dismiss_48845bff')}</button
      >
      <button
        type="button"
        disabled={notificationRetryBusy}
        onclick={() => void retryNotificationHealth()}
      >
        {notificationRetryBusy ? $t('ui_retrying_a16c8b1c') : $t('ui_retry_notifications_037b2587')}
      </button>
    </div>
  </aside>
{/if}

<style>
  /* Keep the scroll container laid out, but show only navigation while the
     server checks messages. Inert also removes keyboard and assistive access. */
  .authenticated-workspace[inert] :global(*) {
    visibility: hidden !important;
  }
  .authenticated-workspace[inert]
    :global(
      :is(
        .app-utility-bar,
        .guild-spine,
        .channel-sidebar,
        .home-sidebar,
        .member-roster,
        .channel-header-primary
      )
    ) {
    &,
    & :global(*) {
      visibility: visible !important;
    }
  }
  .workspace-placeholder {
    min-height: 100dvh;
    background: linear-gradient(
      to right,
      var(--rail) 76px,
      var(--sidebar) 76px 29%,
      var(--surface) 29%
    );
  }
  .workspace-placeholder strong {
    display: block;
    background: var(--rail);
    color: var(--text-muted);
    font: 600 12px / var(--app-utility-height) var(--font-display);
    padding-left: 20px;
  }
  @media (max-width: 740px) {
    .workspace-placeholder {
      background: var(--surface);
    }
  }
  .workspace-placeholder span,
  .authenticated-workspace[inert] :global(.message-pane::after) {
    content: '';
    visibility: visible;
    position: absolute;
    inset: 45% auto auto calc(50% - 15px);
    width: 24px;
    height: 24px;
    border: 3px solid var(--line);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: checking 1s linear infinite;
  }
  @keyframes checking {
    to {
      transform: rotate(1turn);
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .workspace-placeholder span,
    .authenticated-workspace[inert] :global(.message-pane::after) {
      animation: none;
    }
  }
  .content-safety-check {
    position: fixed;
    top: 12px;
    left: 50%;
    transform: translateX(-50%);
    z-index: 125;
    width: max-content;
    max-width: min(32rem, calc(100vw - 24px));
    padding: 12px 16px;
    border: 1px solid var(--line);
    border-radius: 12px;
    background: var(--surface-raised);
    color: var(--text);
    box-shadow: var(--shadow-md);
    display: grid;
    gap: 1rem;
  }
  .content-safety-check p {
    margin: 0;
  }
  .content-safety-check button {
    justify-self: start;
    min-height: 2.75rem;
    padding: 0.65rem 1rem;
    border: 1px solid var(--line);
    border-radius: 0.5rem;
    background: var(--accent);
    color: var(--on-accent);
    cursor: pointer;
  }
  .content-safety-check button:disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }
  .realtime-status {
    position: fixed;
    z-index: 126;
    top: 12px;
    left: 50%;
    display: flex;
    width: max-content;
    max-width: min(560px, calc(100vw - 24px));
    align-items: center;
    gap: 9px;
    transform: translateX(-50%);
    border: 1px solid color-mix(in srgb, var(--warning) 60%, var(--line));
    border-radius: 999px;
    padding: 8px 14px;
    color: var(--text);
    background: color-mix(in srgb, var(--surface-raised) 90%, var(--warning));
    box-shadow: var(--shadow-md);
    font-size: 0.78rem;
    font-weight: var(--weight-semibold);
  }

  .authenticated-workspace[inert] ~ .realtime-status,
  .authenticated-workspace[inert] ~ .content-safety-check {
    top: 120px;
  }
  .realtime-status.offline {
    border-color: color-mix(in srgb, var(--danger) 65%, var(--line));
    background: color-mix(in srgb, var(--surface-raised) 90%, var(--danger));
  }

  .realtime-status.degraded {
    border-color: color-mix(in srgb, var(--warning) 65%, var(--line));
  }

  .notification-opt-in {
    position: fixed;
    z-index: 125;
    right: 18px;
    bottom: 18px;
    display: grid;
    width: min(420px, calc(100vw - 36px));
    gap: 14px;
    border: 1px solid var(--line);
    border-radius: 16px;
    padding: 18px;
    background: var(--surface-raised);
    box-shadow: var(--shadow-lg);
  }

  .notification-health {
    position: fixed;
    z-index: 127;
    right: 18px;
    bottom: 18px;
    display: flex;
    width: min(460px, calc(100vw - 36px));
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    border: 1px solid color-mix(in srgb, var(--danger) 60%, var(--line));
    border-radius: 16px;
    padding: 16px;
    background: color-mix(in srgb, var(--surface-raised) 94%, var(--danger));
    box-shadow: var(--shadow-lg);
  }

  .notification-health strong,
  .notification-health p,
  .notification-health small {
    display: block;
  }

  .notification-health p,
  .notification-health small {
    margin: 4px 0 0;
    color: var(--text-muted);
    font-size: 0.76rem;
    line-height: 1.4;
  }

  .notification-health button {
    flex: 0 0 auto;
    min-height: 38px;
    border: 1px solid var(--danger);
    border-radius: 10px;
    padding: 8px 13px;
    color: var(--text);
    background: transparent;
    font: inherit;
    font-size: 0.75rem;
    font-weight: var(--weight-bold);
    cursor: pointer;
  }

  .notification-health-actions {
    display: flex;
    flex-direction: column;
    gap: 8px;
    flex-shrink: 0;
  }

  .notification-health button:disabled {
    cursor: wait;
    opacity: 0.62;
  }

  .notification-opt-in strong {
    color: var(--text);
    font-size: 0.94rem;
  }

  .notification-opt-in p,
  .notification-opt-in small {
    display: block;
    margin: 5px 0 0;
    color: var(--text-muted);
    font-size: 0.76rem;
    line-height: 1.45;
  }

  .notification-opt-in small {
    color: var(--danger);
  }

  .notification-opt-in-actions {
    display: flex;
    justify-content: flex-end;
    gap: 8px;
  }

  .notification-opt-in button {
    min-height: 38px;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 8px 14px;
    color: var(--text-soft);
    background: transparent;
    font: inherit;
    font-size: 0.78rem;
    font-weight: 700;
    cursor: pointer;
  }

  .notification-opt-in button:disabled {
    cursor: wait;
    opacity: 0.62;
  }

  .notification-opt-in .notification-opt-in-primary {
    border-color: var(--accent);
    color: var(--on-accent);
    background: var(--accent);
  }

  @media (max-width: 740px) {
    .authenticated-workspace :global(.home-app),
    .authenticated-workspace :global(.chat-app) {
      height: calc(100dvh - var(--app-utility-height) - var(--notification-space));
    }

    .notification-opt-in {
      right: 10px;
      bottom: 10px;
      width: calc(100vw - 20px);
    }

    .notification-health {
      right: 10px;
      bottom: 10px;
      width: calc(100vw - 20px);
    }
  }
</style>
