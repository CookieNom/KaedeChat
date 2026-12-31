<script lang="ts">
  import { disconnectDeviceCache } from '$lib/chat/device-cache';
  import MediaCacheSettings from '$lib/components/MediaCacheSettings.svelte';
  import BioField from '$lib/components/BioField.svelte';
  import StatusField from '$lib/components/StatusField.svelte';
  import ProfileIntro from '$lib/components/ProfileIntro.svelte';
  import { statusText, statusClock } from '$lib/chat/status';
  import ShoppingOptions from '$lib/vendor/ShoppingOptions.svelte';
  import { shopping } from '$lib/vendor/shopping.svelte';
  import { ringtoneFromSetting, playCallSound } from '$lib/voice/call-sounds';
  import { cancelableDelay } from '$lib/ui/delay';
  import { confirmDialog } from '$lib/ui/dialogs';
  import { beforeNavigate, goto } from '$app/navigation';
  import { resolve } from '$app/paths';
  import { page } from '$app/state';
  import { inCallSettingsReturnPath } from '$lib/navigation/routes';
  import { api, expireBrowserSession, userErrorMessage } from '$lib/api/client';
  import { loadAuthConfiguration } from '$lib/auth/config';
  import { loadPasswordKdfContext, preparePassword } from '$lib/auth/password-kdf';
  import type { UserSummary } from '$lib/chat/types';
  import Icon from '$lib/components/Icon.svelte';
  import UploadProgress from '$lib/components/UploadProgress.svelte';
  import AccountDeletion from '$lib/components/AccountDeletion.svelte';
  import Toast from '$lib/components/Toast.svelte';
  import UnsavedChangesBar from '$lib/components/UnsavedChangesBar.svelte';
  import PresenceSchedulesPanel from '$lib/components/PresenceSchedulesPanel.svelte';
  import { presenceControl, type PresenceStatePayload } from '$lib/stores/presence.svelte';
  import NativeVoiceSettings from '$lib/components/NativeVoiceSettings.svelte';
  import NativeDesktopSettings from '$lib/components/NativeDesktopSettings.svelte';
  import NativeDiagnosticsSettings from '$lib/components/NativeDiagnosticsSettings.svelte';
  import NativeThemeSettings from '$lib/components/NativeThemeSettings.svelte';
  import { desktopThemes, selectDesktopTheme } from '$lib/ui/desktop-themes';
  import E2EESettings from '$lib/components/E2EESettings.svelte';
  import MyPublicPosts from '$lib/components/MyPublicPosts.svelte';
  import UserApplicationInstallations from '$lib/components/UserApplicationInstallations.svelte';
  import { clearActiveE2EEState } from '$lib/e2ee/client';
  import { isNativeDesktop, nativeError, nativeInvoke } from '$lib/platform/native';
  import { assetUrl } from '$lib/media/assets';
  import AvatarCropDialog from '$lib/components/AvatarCropDialog.svelte';
  import type { NormalizedCrop } from '$lib/media/crop';
  import { prepareImageForUpload } from '$lib/media/image-prepare';
  import { uploadObject, type UploadTicket } from '$lib/media/uploads';
  import {
    browserNotifications,
    browserNotificationsFromSettings,
    desktopNotificationPopupsFromSettings
  } from '$lib/notifications/browser.svelte';
  import {
    spoilerMode,
    animatedMedia,
    animatedMediaFromSettings
  } from '$lib/ui/animated-media.svelte';
  import { developerMode, developerModeFromSettings } from '$lib/ui/developer-mode.svelte';
  import {
    applyTtsPreferences,
    ttsPreferencesFromSettings,
    type TtsPlaybackMode
  } from '$lib/chat/tts';
  import { applyLocale, languages, markLanguageChosen, matchLanguage, t } from '$lib/ui/locale';
  import { applyTheme, type ThemePreference } from '$lib/ui/theme';
  import { loadMediaQuality, saveMediaQuality } from '$lib/voice/quality';
  import { activeVoice } from '$lib/voice/active.svelte';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { mediaUploads, userAssetKey } from '$lib/stores/media-uploads.svelte';
  import { defaultGuildDmsFromSettings, guildPrivacy } from '$lib/stores/guild-privacy.svelte';
  import { dismissOnBackdrop } from '$lib/ui/dismiss-on-backdrop';
  import SettingsNavigation from '$lib/components/SettingsNavigation.svelte';
  import { onMount, tick } from 'svelte';
  import { SvelteMap } from 'svelte/reactivity';

  const conversationHref = $derived(inCallSettingsReturnPath(page.url));
  const returnHref = $derived(conversationHref ?? resolve('home'));
  const inCall = $derived((activeVoice.revision, activeVoice.session?.connected));
  const micOn = $derived((activeVoice.revision, activeVoice.session?.microphone));

  interface UserProfile extends UserSummary {
    banner_hash: string | null;
    bio: string | null;
    custom_status: string | null;
    email: string | null;
    email_verified: boolean;
    mfa_enabled: boolean;
    age_assurance_state: 'unknown' | 'adult' | 'minor';
  }

  interface UserSettings {
    locale: string;
    theme: ThemePreference;
    dm_privacy: 'everyone' | 'shared_guild' | 'friends';
    default_guild_dms: boolean;
    share_locale_with_bots: boolean;
    age_restricted_dm_commands_enabled: boolean;
    presence_preference?: 'online' | 'idle' | 'dnd' | 'invisible';
    presence_state?: PresenceStatePayload;
    notification_settings: Record<string, unknown>;
  }

  interface MfaSetup {
    secret: string;
    uri: string;
  }

  let profile = $state<UserProfile | null>(null);
  let settings = $state<UserSettings>({
    locale: 'en-US',
    theme: 'system',
    dm_privacy: 'shared_guild',
    default_guild_dms: true,
    share_locale_with_bots: true,
    age_restricted_dm_commands_enabled: false,
    notification_settings: {}
  });
  let emailEnabled = $state<boolean | null>(null);
  let notice = $state('');
  let error = $state('');
  let loaded = $state(false);
  let administrationAvailable = $state(false);
  let busy = $state(false);
  let savedSettings = $state<UserSettings | null>(null);
  let desktopThemeDraft = $state('');
  const preferencesDirty = $derived(
    !!savedSettings &&
      (settings.theme !== savedSettings.theme ||
        settings.locale !== savedSettings.locale ||
        desktopThemeDraft !== $desktopThemes.selected)
  );
  const privacyDirty = $derived(
    !!savedSettings &&
      (settings.dm_privacy !== savedSettings.dm_privacy ||
        settings.share_locale_with_bots !== savedSettings.share_locale_with_bots ||
        settings.age_restricted_dm_commands_enabled !==
          savedSettings.age_restricted_dm_commands_enabled)
  );
  let avatarFile = $state<File | null>(null);
  let avatarInput = $state<HTMLInputElement | null>(null);
  let bannerInput = $state<HTMLInputElement | null>(null);
  const avatarUploadKey = $derived(profile ? userAssetKey(profile, 'avatar') : '');
  const bannerUploadKey = $derived(profile ? userAssetKey(profile, 'banner') : '');
  const avatarUploadTask = $derived(
    avatarUploadKey ? mediaUploads.get(avatarUploadKey) : undefined
  );
  const bannerUploadTask = $derived(
    bannerUploadKey ? mediaUploads.get(bannerUploadKey) : undefined
  );
  const profileAvatarPreview = $derived(mediaUploads.previewFor(avatarUploadKey));
  const profileBannerPreview = $derived(mediaUploads.previewFor(bannerUploadKey));
  const avatarUploading = $derived(Boolean(avatarUploadTask));
  const bannerUploading = $derived(Boolean(bannerUploadTask));
  const activeProfileUploads = $derived(
    [avatarUploadTask, bannerUploadTask].filter((task): task is NonNullable<typeof task> =>
      Boolean(task)
    )
  );
  const observedUploadCompletions = new SvelteMap<string, number>();
  $effect(() => {
    const syncKeys = [avatarUploadKey, bannerUploadKey].filter(Boolean);
    let updated = false;
    for (const key of syncKeys) {
      const done = mediaUploads.completions[key] ?? 0;
      const previous = observedUploadCompletions.get(key);
      if (previous === undefined) {
        observedUploadCompletions.set(key, done);
      } else if (done > previous) {
        observedUploadCompletions.set(key, done);
        updated = true;
      }
    }
    if (!updated) return;
    const current = chatEntities.currentUser;
    if (
      !profile ||
      !current ||
      current.id !== profile.id ||
      current.origin_domain !== profile.origin_domain
    ) {
      return;
    }
    const nextAvatar = current.avatar_hash ?? null;
    const nextBanner =
      current.banner_hash !== undefined ? current.banner_hash : profile.banner_hash;
    if (nextAvatar !== profile.avatar_hash || nextBanner !== profile.banner_hash) {
      profile = {
        ...profile,
        avatar_hash: nextAvatar,
        banner_hash: nextBanner,
        profile_version: current.profile_version ?? profile.profile_version
      };
    }
  });
  let lifecycle = 0;
  let routeController: AbortController | null = null;
  let displayName = $state('');
  let bio = $state('');
  let statusDraft = $state<string | null>(null);
  let duration = $state<number | null>(null);
  let statusDurationError = $state('');
  const savedStatus = $derived(statusText(profile, $statusClock));
  const customStatus = $derived(statusDraft ?? savedStatus);
  const statusDirty = $derived(
    customStatus !== savedStatus ||
      duration !== (savedStatus && profile?.custom_status_expires_at ? -1 : null)
  );
  function setStatusDraft(value: string) {
    if (!savedStatus && duration === -1) duration = null;
    statusDraft = value === savedStatus ? null : value;
  }
  function resetStatus(user: UserProfile) {
    statusDraft = null;
    duration = statusText(user, $statusClock) && user.custom_status_expires_at ? -1 : null;
    statusDurationError = '';
  }
  const profileDirty = $derived(
    !!profile &&
      (displayName !== (profile.display_name ?? '') || bio !== (profile.bio ?? '') || statusDirty)
  );
  let developerModeDraft = $state(false);
  let alwaysPlayGuildIconsDraft = $state(false);
  let spoilerDraft = $state('click');
  let alwaysPlayAvatarsDraft = $state(false);
  let opusDtxDraft = $state(true);
  let savedOpusDtx = $state(true);
  let browserNotificationsDraft = $state(false);
  let desktopNotificationPopupsDraft = $state(true);
  let ringtoneDraft = $state<ReturnType<typeof ringtoneFromSetting>>('chime');
  let testingNotification = $state(false);
  let ttsEnabledDraft = $state(false);
  let ttsPlaybackDraft = $state<TtsPlaybackMode>('never');
  let ttsRateDraft = $state(1);
  let shoppingModeDraft = $state(shopping.state.mode);
  let shoppingDraftTouched = $state(false);
  let voiceSettings = $state<ReturnType<typeof NativeVoiceSettings>>();
  let schedules = $state<ReturnType<typeof PresenceSchedulesPanel>>();
  let savingSettings = $state(false);
  let leaveAttempted = $state(false);
  let attentionNonce = $state(0);
  let pendingNavigationUrl = $state<string | null>(null);
  let allowNavigation = false;

  const notificationSettingsDirty = $derived.by(() => {
    if (!savedSettings) return false;
    const savedTts = ttsPreferencesFromSettings(savedSettings.notification_settings);
    const savedAnimated = animatedMediaFromSettings(savedSettings.notification_settings);
    return (
      developerModeDraft !== developerModeFromSettings(savedSettings.notification_settings) ||
      alwaysPlayGuildIconsDraft !== savedAnimated.alwaysPlayGuildIcons ||
      spoilerDraft !== spoilerMode(savedSettings.notification_settings) ||
      alwaysPlayAvatarsDraft !== savedAnimated.alwaysPlayAvatars ||
      browserNotificationsDraft !==
        browserNotificationsFromSettings(savedSettings.notification_settings) ||
      desktopNotificationPopupsDraft !==
        desktopNotificationPopupsFromSettings(savedSettings.notification_settings) ||
      ringtoneDraft !== ringtoneFromSetting(savedSettings.notification_settings?.call_ringtone) ||
      ttsEnabledDraft !== savedTts.enabled ||
      ttsPlaybackDraft !== savedTts.playback ||
      Math.abs(ttsRateDraft - savedTts.rate) > 0.001
    );
  });
  const opusDtxDirty = $derived(opusDtxDraft !== savedOpusDtx);
  const shoppingDirty = $derived(shoppingModeDraft !== shopping.state.mode);
  const hasUnsavedChanges = $derived(
    loaded &&
      (profileDirty ||
        preferencesDirty ||
        privacyDirty ||
        notificationSettingsDirty ||
        opusDtxDirty ||
        shoppingDirty ||
        !!voiceSettings?.hasChanges() ||
        !!schedules?.hasChanges())
  );
  const invalidReason = $derived(
    customStatus.length > 128
      ? $t('settings_status_too_long')
      : statusDurationError || (customStatus.trim() && duration === 0)
        ? statusDurationError || 'Choose a valid clear time.'
        : schedules && !schedules.isValid()
          ? $t('settings_schedule_invalid')
          : ''
  );

  $effect(() => {
    const mode = shopping.state.mode;
    if (!shoppingDraftTouched) {
      shoppingModeDraft = mode;
    }
  });

  $effect(() => {
    if (!hasUnsavedChanges && leaveAttempted) {
      leaveAttempted = false;
      pendingNavigationUrl = null;
    }
  });

  beforeNavigate((navigation) => {
    if ((!hasUnsavedChanges && !savingSettings) || allowNavigation) return;
    if (
      navigation.to &&
      navigation.from &&
      navigation.to.url.pathname === navigation.from.url.pathname &&
      navigation.to.url.search === navigation.from.url.search
    ) {
      return;
    }
    navigation.cancel();
    pendingNavigationUrl = navigation.to?.url
      ? `${navigation.to.url.pathname}${navigation.to.url.search}${navigation.to.url.hash}`
      : null;
    leaveAttempted = true;
    attentionNonce += 1;
  });

  let nextEmail = $state('');
  let emailPassword = $state('');
  let mfaPassword = $state('');
  let mfaCurrentCode = $state('');
  let mfaCode = $state('');
  let mfaSetup = $state<MfaSetup | null>(null);
  let recoveryCodes = $state<string[]>([]);
  let disablePassword = $state('');
  let disableCode = $state('');

  onMount(() => {
    const mediaQuality = loadMediaQuality();
    opusDtxDraft = mediaQuality.dtx;
    savedOpusDtx = mediaQuality.dtx;
    void api('/administration/@me')
      .then(() => (administrationAvailable = true))
      .catch(() => (administrationAvailable = false));
    const generation = ++lifecycle;
    const controller = new AbortController();
    routeController = controller;
    void Promise.all([
      api<UserProfile>('/users/@me', { signal: controller.signal }),
      api<UserSettings>('/users/@me/settings', { signal: controller.signal }),
      loadAuthConfiguration(controller.signal)
    ])
      .then(([loadedProfile, loadedSettings, authConfiguration]) => {
        if (controller.signal.aborted || generation !== lifecycle) return;
        profile = loadedProfile;
        displayName = loadedProfile.display_name ?? '';
        bio = loadedProfile.bio ?? '';
        resetStatus(loadedProfile);
        settings = {
          ...loadedSettings,
          default_guild_dms: defaultGuildDmsFromSettings(
            loadedSettings as unknown as Record<string, unknown>
          ),
          locale:
            loadedSettings.locale === 'system'
              ? 'system'
              : (matchLanguage(loadedSettings.locale) ?? 'en')
        };
        savedSettings = {
          ...settings,
          notification_settings: { ...loadedSettings.notification_settings }
        };
        guildPrivacy.applyUserSettings(settings as unknown as Record<string, unknown>);
        desktopThemeDraft = $desktopThemes.selected;
        developerModeDraft = developerModeFromSettings(loadedSettings.notification_settings);
        developerMode.apply(loadedSettings.notification_settings);
        const loadedAnimated = animatedMediaFromSettings(loadedSettings.notification_settings);
        alwaysPlayGuildIconsDraft = loadedAnimated.alwaysPlayGuildIcons;
        alwaysPlayAvatarsDraft = loadedAnimated.alwaysPlayAvatars;
        spoilerDraft = spoilerMode(loadedSettings.notification_settings);
        animatedMedia.apply(loadedSettings.notification_settings);
        browserNotificationsDraft = browserNotificationsFromSettings(
          loadedSettings.notification_settings
        );
        desktopNotificationPopupsDraft = desktopNotificationPopupsFromSettings(
          loadedSettings.notification_settings
        );
        ringtoneDraft = ringtoneFromSetting(loadedSettings.notification_settings?.call_ringtone);
        browserNotifications.apply(loadedSettings.notification_settings);
        if (loadedSettings.presence_state) {
          presenceControl.apply(loadedSettings.presence_state);
        } else if (loadedSettings.presence_preference) {
          presenceControl.applyFallbackPreference(loadedSettings.presence_preference);
        }
        const tts = ttsPreferencesFromSettings(loadedSettings.notification_settings);
        ttsEnabledDraft = tts.enabled;
        ttsPlaybackDraft = tts.playback;
        ttsRateDraft = tts.rate;
        applyTtsPreferences(tts);
        emailEnabled = authConfiguration.password_recovery_enabled;
        loaded = true;
        applyTheme(settings.theme);
        applyLocale(settings.locale);
      })
      .catch((caught: unknown) => {
        if (controller.signal.aborted || generation !== lifecycle) return;
        error = userErrorMessage(caught, $t('ui_could_not_load_settings_try_again_e5375e07'));
      });
    return () => {
      lifecycle += 1;
      controller.abort();
      if (routeController === controller) routeController = null;
    };
  });

  function beginAction() {
    error = '';
    notice = '';
    busy = true;
  }

  function actionError(caught: unknown, fallback: string) {
    const actionableFallback = /(?:try again|reload|choose|check|contact|sign in)/i.test(fallback)
      ? fallback
      : `${fallback.replace(/\.$/, '')}. Try again.`;
    error = userErrorMessage(caught, actionableFallback);
  }

  async function currentPasswordPayload(password: string) {
    if (!profile) throw new Error($t('ui_your_account_details_are_not_loaded_reload_an_95a79c4a'));
    const prepared = await preparePassword(password, await loadPasswordKdfContext(profile.handle));
    return {
      password: prepared.authenticationSecret,
      password_kdf_version: prepared.context.version
    };
  }

  async function saveAllSettings() {
    if (!hasUnsavedChanges || invalidReason) return;
    const controller = routeController;
    if (busy || !loaded || !controller || (shoppingDirty && shopping.busy)) return;
    const generation = lifecycle;

    const enablingBrowserNotifications =
      browserNotificationsDraft &&
      savedSettings &&
      !browserNotificationsFromSettings(savedSettings.notification_settings);
    beginAction();
    savingSettings = true;
    try {
      if (enablingBrowserNotifications) {
        const permission = await browserNotifications.requestPermission();
        if (controller.signal.aborted || generation !== lifecycle) return;
        if (permission !== 'granted') {
          browserNotificationsDraft = false;
          error =
            browserNotifications.permissionError ||
            (isNativeDesktop()
              ? 'Desktop notifications could not be enabled. Check system notification settings and try again.'
              : browserNotifications.supported
                ? 'Browser notifications are blocked. Allow them in this site’s browser settings and try again.'
                : 'This browser does not support notifications.');
          return;
        }
      }

      if (profileDirty) {
        const updatedProfile = await api<UserProfile>('/users/@me', {
          method: 'PATCH',
          signal: controller.signal,
          body: JSON.stringify({
            ...(displayName !== (profile?.display_name ?? '') ? { display_name: displayName } : {}),
            ...(bio !== (profile?.bio ?? '') ? { bio } : {}),
            ...(statusDirty
              ? {
                  custom_status: customStatus,
                  ...(duration === -1 ? {} : { custom_status_duration_minutes: duration })
                }
              : {})
          })
        });
        if (controller.signal.aborted || generation !== lifecycle) return;
        profile = updatedProfile;
        displayName = updatedProfile.display_name ?? '';
        bio = updatedProfile.bio ?? '';
        resetStatus(updatedProfile);
      }

      if (preferencesDirty || privacyDirty || notificationSettingsDirty) {
        const patch: Record<string, unknown> = {};
        if (preferencesDirty) {
          patch.locale = settings.locale;
          patch.theme = settings.theme;
        }
        if (privacyDirty) {
          patch.dm_privacy = settings.dm_privacy;
          patch.age_restricted_dm_commands_enabled = settings.age_restricted_dm_commands_enabled;
          patch.share_locale_with_bots = settings.share_locale_with_bots;
        }
        if (notificationSettingsDirty) {
          patch.notification_settings = {
            ...settings.notification_settings,
            developer_mode: developerModeDraft,
            always_play_animated_guild_icons: alwaysPlayGuildIconsDraft,
            always_play_animated_avatars: alwaysPlayAvatarsDraft,
            show_spoilers: spoilerDraft === 'always',
            show_moderated_spoilers: spoilerDraft === 'moderated',
            browser_notifications: browserNotificationsDraft,
            desktop_notification_popups: desktopNotificationPopupsDraft,
            call_ringtone: ringtoneDraft,
            tts_enabled: ttsEnabledDraft,
            tts_playback: ttsPlaybackDraft,
            tts_rate: ttsRateDraft
          };
        }

        const updated = await api<UserSettings>('/users/@me/settings', {
          method: 'PATCH',
          signal: controller.signal,
          body: JSON.stringify(patch)
        });
        if (controller.signal.aborted || generation !== lifecycle) return;

        const normalizedLocale =
          updated.locale === 'system' ? 'system' : (matchLanguage(updated.locale) ?? 'en');
        settings = {
          ...settings,
          ...updated,
          default_guild_dms:
            typeof updated.default_guild_dms === 'boolean'
              ? updated.default_guild_dms
              : settings.default_guild_dms,
          locale: normalizedLocale,
          notification_settings: { ...updated.notification_settings }
        };
        savedSettings = {
          ...settings,
          notification_settings: { ...updated.notification_settings }
        };
        guildPrivacy.applyUserSettings(settings as unknown as Record<string, unknown>);

        if ('theme' in patch) {
          if (desktopThemeDraft !== $desktopThemes.selected) selectDesktopTheme(desktopThemeDraft);
          applyTheme(settings.theme);
          applyLocale(settings.locale);
          markLanguageChosen();
        }
        if ('notification_settings' in patch) {
          developerModeDraft = developerModeFromSettings(updated.notification_settings);
          developerMode.apply(updated.notification_settings);
          const savedAnimated = animatedMediaFromSettings(updated.notification_settings);
          alwaysPlayGuildIconsDraft = savedAnimated.alwaysPlayGuildIcons;
          alwaysPlayAvatarsDraft = savedAnimated.alwaysPlayAvatars;
          spoilerDraft = spoilerMode(savedSettings.notification_settings);
          animatedMedia.apply(updated.notification_settings);
          browserNotificationsDraft = browserNotificationsFromSettings(
            updated.notification_settings
          );
          desktopNotificationPopupsDraft = desktopNotificationPopupsFromSettings(
            updated.notification_settings
          );
          ringtoneDraft = ringtoneFromSetting(updated.notification_settings?.call_ringtone);
          browserNotifications.apply(updated.notification_settings);
          if (enablingBrowserNotifications) browserNotifications.markPromptHandled();
          const savedTts = ttsPreferencesFromSettings(updated.notification_settings);
          ttsEnabledDraft = savedTts.enabled;
          ttsPlaybackDraft = savedTts.playback;
          ttsRateDraft = savedTts.rate;
          applyTtsPreferences(savedTts);
        }
      }

      if (opusDtxDirty) {
        const preferences = loadMediaQuality();
        saveMediaQuality({ ...preferences, dtx: opusDtxDraft });
        savedOpusDtx = opusDtxDraft;
      }

      if (voiceSettings?.hasChanges()) {
        const voiceError = await voiceSettings.save();
        if (controller.signal.aborted || generation !== lifecycle) return;
        if (voiceError) {
          error = voiceError;
          return;
        }
      }

      if (schedules?.hasChanges()) {
        const scheduleError = await schedules.save();
        if (controller.signal.aborted || generation !== lifecycle) return;
        if (scheduleError) {
          error = scheduleError;
          return;
        }
      }

      if (shoppingDirty) {
        await shopping.choose(shoppingModeDraft);
        if (controller.signal.aborted || generation !== lifecycle) return;
        if (shopping.error) {
          error = shopping.error;
          return;
        }
        shoppingModeDraft = shopping.state.mode;
        shoppingDraftTouched = false;
      }

      leaveAttempted = false;
      pendingNavigationUrl = null;
      notice = $t('ui_preferences_saved_60d6766a');
    } catch (caught) {
      if (controller.signal.aborted || generation !== lifecycle) return;
      actionError(caught, $t('ui_could_not_save_preferences_cc5fc9bd'));
    } finally {
      if (generation === lifecycle) {
        busy = false;
        savingSettings = false;
      }
    }
  }

  let pendingDefaultGuildDms = $state<boolean | null>(null);
  let defaultGuildDmsDialog = $state<HTMLDialogElement | null>(null);
  let savingDefaultGuildDms = $state(false);
  let defaultGuildDmsError = $state('');

  function promptDefaultGuildDmsChange(event: Event): void {
    const input = event.currentTarget as HTMLInputElement;
    const nextValue = input.checked;
    // Keep the visual switch aligned with the persisted value until the user confirms scope.
    input.checked = settings.default_guild_dms;
    if (busy || savingDefaultGuildDms || nextValue === settings.default_guild_dms) return;
    pendingDefaultGuildDms = nextValue;
    defaultGuildDmsError = '';
    void tick().then(() => {
      if (defaultGuildDmsDialog && !defaultGuildDmsDialog.open) {
        defaultGuildDmsDialog.showModal();
      }
    });
  }

  function closeDefaultGuildDmsPrompt(): void {
    if (savingDefaultGuildDms) return;
    pendingDefaultGuildDms = null;
    defaultGuildDmsError = '';
    if (defaultGuildDmsDialog?.open) defaultGuildDmsDialog.close();
  }

  async function applyDefaultGuildDmsChoice(applyToExisting: boolean): Promise<void> {
    if (pendingDefaultGuildDms === null || savingDefaultGuildDms || busy || !routeController) {
      return;
    }
    const controller = routeController;
    const generation = lifecycle;
    const targetValue = pendingDefaultGuildDms;
    savingDefaultGuildDms = true;
    defaultGuildDmsError = '';
    notice = '';
    try {
      const updated = await api<Partial<UserSettings>>('/users/@me/settings', {
        method: 'PATCH',
        signal: controller.signal,
        body: JSON.stringify({
          default_guild_dms: targetValue,
          apply_default_guild_dms_to_existing: applyToExisting
        })
      });
      if (controller.signal.aborted || generation !== lifecycle) return;
      const resolvedValue =
        typeof updated.default_guild_dms === 'boolean' ? updated.default_guild_dms : targetValue;
      settings = { ...settings, default_guild_dms: resolvedValue };
      if (savedSettings) {
        savedSettings = { ...savedSettings, default_guild_dms: resolvedValue };
      }
      guildPrivacy.applyUserSettings({ default_guild_dms: resolvedValue });
      if (applyToExisting) {
        guildPrivacy.clearOverrides();
      }
      pendingDefaultGuildDms = null;
      if (defaultGuildDmsDialog?.open) defaultGuildDmsDialog.close();
      notice = $t('ui_preferences_saved_60d6766a');
    } catch (caught) {
      if (controller.signal.aborted || generation !== lifecycle) return;
      defaultGuildDmsError = userErrorMessage(caught, $t('ui_could_not_save_preferences_cc5fc9bd'));
    } finally {
      if (generation === lifecycle) {
        savingDefaultGuildDms = false;
      }
    }
  }

  function discardAllSettings() {
    if (busy) return;
    const nextUrl = leaveAttempted ? pendingNavigationUrl : null;
    if (profile) {
      displayName = profile.display_name ?? '';
      bio = profile.bio ?? '';
      resetStatus(profile);
    }
    if (savedSettings) {
      settings = {
        ...savedSettings,
        notification_settings: { ...savedSettings.notification_settings }
      };
      desktopThemeDraft = $desktopThemes.selected;
      developerModeDraft = developerModeFromSettings(savedSettings.notification_settings);
      const savedAnimated = animatedMediaFromSettings(savedSettings.notification_settings);
      alwaysPlayGuildIconsDraft = savedAnimated.alwaysPlayGuildIcons;
      alwaysPlayAvatarsDraft = savedAnimated.alwaysPlayAvatars;
      spoilerDraft = spoilerMode(savedSettings.notification_settings);
      browserNotificationsDraft = browserNotificationsFromSettings(
        savedSettings.notification_settings
      );
      desktopNotificationPopupsDraft = desktopNotificationPopupsFromSettings(
        savedSettings.notification_settings
      );
      ringtoneDraft = ringtoneFromSetting(savedSettings.notification_settings?.call_ringtone);
      const savedTts = ttsPreferencesFromSettings(savedSettings.notification_settings);
      ttsEnabledDraft = savedTts.enabled;
      ttsPlaybackDraft = savedTts.playback;
      ttsRateDraft = savedTts.rate;
    }
    voiceSettings?.discard();
    if (schedules?.hasChanges()) schedules.discard();
    opusDtxDraft = savedOpusDtx;
    shoppingModeDraft = shopping.state.mode;
    shoppingDraftTouched = false;
    error = '';
    leaveAttempted = false;
    pendingNavigationUrl = null;

    if (nextUrl) {
      allowNavigation = true;
      void goto(nextUrl).finally(() => {
        allowNavigation = false;
      });
    }
  }

  async function testDesktopNotification() {
    if (
      !isNativeDesktop() ||
      !developerModeDraft ||
      !browserNotificationsDraft ||
      !desktopNotificationPopupsDraft ||
      testingNotification
    )
      return;
    error = '';
    notice = '';
    testingNotification = true;
    try {
      await nativeInvoke('native_notify', {
        title: $t('ui_kaede_chat_notifications_21fec172'),
        body: 'Desktop notifications are working.',
        sensitive: false,
        deepLink: null
      });
      notice = $t('ui_test_notification_sent_if_it_did_not_appear_c_8fec766a');
    } catch (caught) {
      error = userErrorMessage(
        nativeError(caught),
        $t('ui_could_not_send_the_test_desktop_notification__51c8026a')
      );
    } finally {
      testingNotification = false;
    }
  }

  async function requestEmailChange() {
    const controller = routeController;
    if (busy || !loaded || !controller || !nextEmail.trim() || !emailPassword) return;
    const generation = lifecycle;
    beginAction();
    try {
      const passwordPayload = await currentPasswordPayload(emailPassword);
      await api('/auth/email/change', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({ email: nextEmail.trim(), ...passwordPayload })
      });
      if (controller.signal.aborted || generation !== lifecycle) return;
      emailPassword = '';
      notice = `A confirmation link was sent to ${nextEmail.trim()}.`;
      nextEmail = '';
    } catch (caught) {
      if (controller.signal.aborted || generation !== lifecycle) return;
      actionError(caught, $t('ui_could_not_request_the_email_change_95ebaa70'));
    } finally {
      if (generation === lifecycle) busy = false;
    }
  }

  async function startMfaSetup() {
    const controller = routeController;
    if (busy || !loaded || !controller || !mfaPassword) return;
    const generation = lifecycle;
    beginAction();
    try {
      const passwordPayload = await currentPasswordPayload(mfaPassword);
      const setup = await api<MfaSetup>('/auth/mfa/setup', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({
          ...passwordPayload,
          current_code: mfaCurrentCode || null
        })
      });
      if (controller.signal.aborted || generation !== lifecycle) return;
      mfaSetup = setup;
      mfaPassword = '';
      mfaCurrentCode = '';
      notice = $t('ui_authenticator_secret_created_verify_a_code_to_30f46782');
    } catch (caught) {
      if (controller.signal.aborted || generation !== lifecycle) return;
      actionError(caught, $t('ui_could_not_begin_authenticator_setup_4c91dcc4'));
    } finally {
      if (generation === lifecycle) busy = false;
    }
  }

  async function enableMfa() {
    const controller = routeController;
    if (busy || !loaded || !controller || !mfaSetup || !mfaCode) return;
    const generation = lifecycle;
    beginAction();
    try {
      const result = await api<{ status: string; recovery_codes: string[] }>('/auth/mfa/enable', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({ code: mfaCode })
      });
      if (controller.signal.aborted || generation !== lifecycle) return;
      recoveryCodes = result.recovery_codes;
      mfaSetup = null;
      mfaCode = '';
      if (profile) profile = { ...profile, mfa_enabled: true };
      notice = $t('ui_two_factor_authentication_is_enabled_9f98ab30');
    } catch (caught) {
      if (controller.signal.aborted || generation !== lifecycle) return;
      actionError(caught, $t('ui_could_not_verify_the_authenticator_code_e1e9ed8f'));
    } finally {
      if (generation === lifecycle) busy = false;
    }
  }

  async function disableMfa() {
    const controller = routeController;
    if (busy || !loaded || !controller || !disablePassword || !disableCode) return;
    const generation = lifecycle;
    beginAction();
    try {
      const passwordPayload = await currentPasswordPayload(disablePassword);
      await api('/auth/mfa/disable', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({ ...passwordPayload, code: disableCode })
      });
      if (controller.signal.aborted || generation !== lifecycle) return;
      disablePassword = '';
      disableCode = '';
      recoveryCodes = [];
      if (profile) profile = { ...profile, mfa_enabled: false };
      notice = $t('ui_two_factor_authentication_is_disabled_360cf0b6');
    } catch (caught) {
      if (controller.signal.aborted || generation !== lifecycle) return;
      actionError(caught, $t('ui_could_not_disable_two_factor_authentication_7222da07'));
    } finally {
      if (generation === lifecycle) busy = false;
    }
  }

  async function copyValue(value: string, label: string) {
    try {
      await navigator.clipboard.writeText(value);
      notice = `${label} copied.`;
      error = '';
    } catch {
      error = $t('ui_browser_denied_clipboard_access_allow_clipboa_1319db32');
    }
  }

  async function logout() {
    const controller = routeController;
    if (busy || !controller || hasUnsavedChanges) return;
    beginAction();
    try {
      try {
        await api('/auth/logout', { method: 'POST', signal: controller.signal });
      } catch {
        // Explicit logout is locally authoritative. The server session expires
        // independently, while local credentials and encryption state must be
        // removed even when the instance is offline.
      }
    } finally {
      try {
        await Promise.all([clearActiveE2EEState(), disconnectDeviceCache().catch(() => undefined)]);
      } finally {
        expireBrowserSession();
      }
    }
  }

  async function uploadAsset(kind: 'avatar' | 'banner', file: File, crop?: NormalizedCrop) {
    if (!loaded || !profile) return;
    const key = userAssetKey(profile, kind);
    if (mediaUploads.isActive(key)) return;
    const generation = lifecycle;
    const label = kind === 'avatar' ? 'Avatar' : 'Banner';
    error = '';
    notice = '';
    const initialPreview = URL.createObjectURL(file);
    void mediaUploads.start({
      key,
      label,
      previewUrl: initialPreview,
      formatError: (caught) => {
        const message = userErrorMessage(caught, $t('ui_could_not_update_media_94de5bae'));
        if (generation === lifecycle) error = message;
        return message;
      },
      run: async (controls) => {
        const prepared = await prepareImageForUpload(file, {
          maxWidth: kind === 'avatar' ? 512 : 1920,
          maxHeight: kind === 'avatar' ? 512 : 1080,
          crop,
          cropAnimatedGif: kind === 'avatar'
        });
        if (crop && (crop.width < 1 || crop.height < 1) && !prepared.cropApplied) {
          throw new Error($t('avatar_crop_error'));
        }
        if (
          !['image/png', 'image/jpeg', 'image/gif', 'image/webp'].includes(prepared.contentType)
        ) {
          throw new Error($t('ui_choose_a_png_jpeg_gif_or_webp_image_4cef2205'));
        }
        if (prepared.cropApplied) {
          controls.setPreview(URL.createObjectURL(prepared.file));
        }
        controls.setStage('uploading');
        const ticket = await api<UploadTicket>(`/users/@me/assets/${kind}`, {
          method: 'POST',
          signal: controls.signal,
          body: JSON.stringify({
            filename: prepared.file.name || `${kind}.png`,
            content_type: prepared.contentType,
            size: prepared.file.size
          })
        });
        await uploadObject(
          ticket,
          prepared.file,
          (progress) => controls.setUploadProgress(progress),
          controls.signal
        );
        controls.setScanProgress(0, prepared.animated ? 90 : 45);
        await api(`/users/@me/assets/${kind}`, {
          method: 'PUT',
          signal: controls.signal,
          body: JSON.stringify({ attachment_id: ticket.id })
        });
        const maxAttempts = prepared.animated ? 90 : 45;
        for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
          controls.setScanProgress(attempt + 1, maxAttempts);
          const attachment = await api<{ scan_status: string }>(`/attachments/${ticket.id}`, {
            signal: controls.signal
          });
          if (attachment.scan_status === 'clean') {
            controls.setStage('finalizing');
            await api(`/users/@me/assets/${kind}`, {
              method: 'PUT',
              signal: controls.signal,
              body: JSON.stringify({ attachment_id: ticket.id })
            });
            const updatedProfile = await api<UserProfile>('/users/@me', {
              signal: controls.signal
            });
            chatEntities.applyUserProfile(updatedProfile);
            if (generation === lifecycle) profile = updatedProfile;
            return `${label} updated.`;
          }
          if (
            attachment.scan_status === 'rejected' ||
            attachment.scan_status === 'infected' ||
            attachment.scan_status === 'failed'
          ) {
            throw new Error($t('ui_the_image_did_not_pass_media_processing_31c2350e'));
          }
          await cancelableDelay(1000, controls.signal);
        }
        throw new Error($t('ui_media_processing_is_taking_longer_than_expect_44788698'));
      }
    });
  }

  async function removeAsset(kind: 'avatar' | 'banner') {
    const controller = routeController;
    if (busy || !loaded || !controller) return;
    const label = kind === 'avatar' ? 'avatar' : 'banner';
    if (
      !(await confirmDialog({
        title: `Remove ${label}`,
        message: `Remove your ${label}? You can upload a new one at any time.`,
        confirmLabel: 'Remove',
        danger: true
      }))
    )
      return;
    if (busy || !loaded || controller.signal.aborted) return;
    const generation = lifecycle;
    beginAction();
    try {
      const updated = await api<UserProfile>(`/users/@me/assets/${kind}`, {
        method: 'DELETE',
        signal: controller.signal
      });
      if (controller.signal.aborted || generation !== lifecycle) return;
      profile = updated;
      chatEntities.applyUserProfile(updated);
      notice = `${kind === 'avatar' ? 'Avatar' : 'Banner'} removed.`;
    } catch (caught) {
      if (controller.signal.aborted || generation !== lifecycle) return;
      actionError(caught, `Could not remove your ${label}.`);
    } finally {
      if (generation === lifecycle) busy = false;
    }
  }
</script>

{#if avatarFile}
  <AvatarCropDialog
    file={avatarFile}
    onCancel={() => (avatarFile = null)}
    onSave={(crop) => {
      if (avatarFile) void uploadAsset('avatar', avatarFile, crop);
      avatarFile = null;
    }}
  />
{/if}

<svelte:window
  onbeforeunload={(event) => {
    if (hasUnsavedChanges || savingSettings) {
      event.preventDefault();
      event.returnValue = '';
    }
  }}
/>

<svelte:head>
  {#if !conversationHref}<title>{$t('ui_settings_kaede_chat_80139e41')}</title>{/if}
</svelte:head>

<main class="settings-page personal-settings-page">
  <aside class="settings-nav">
    <a class="settings-back" class:in-call={inCall} href={returnHref}>
      <Icon name="arrow-left" size={18} />
      {#if inCall}
        <div>
          {$t('voice_settings_back')}
          <small class="call-mic">
            <Icon name={micOn ? 'microphone' : 'microphone-off'} size={14} />
            {micOn ? $t('ui_microphone_on_891fd461') : $t('ui_muted_2346f214')}
          </small>
        </div>
      {:else}
        <span>{$t('ui_back_to_kaede_e13fc875')}</span>
      {/if}
    </a>
    <div class="settings-account-mini">
      <span class="avatar avatar-small">
        {#if profileAvatarPreview}
          <img src={profileAvatarPreview} alt="" />
        {:else if profile?.avatar_hash}
          <img src={assetUrl(profile.avatar_hash, 'thumbnail_128')} alt="" />
        {:else}
          {profile?.username.slice(0, 1).toUpperCase() ?? 'K'}
        {/if}
      </span>
      <span>
        <strong>{profile?.display_name ?? profile?.username ?? $t('ui_loading_ba3bbbe1')}</strong>
        <small>{profile?.handle ?? $t('ui_your_account_dbb5f637')}</small>
      </span>
    </div>
    <SettingsNavigation
      label={$t('ui_settings_sections_e26d51d3')}
      ready={loaded}
      groups={[
        {
          title: $t('ui_preferences_66962f72'),
          links: [
            { href: '#profile', icon: 'user', label: $t('ui_profile_d696a35b') },
            { href: '#appearance', icon: 'palette', label: $t('ui_appearance_3907fa7f') },
            { href: '#accessibility', icon: 'volume', label: $t('ui_accessibility_d3368cbf') },
            { href: '#notifications', icon: 'bell', label: $t('ui_notifications_78801183') },
            {
              href: '#voice-devices',
              icon: 'headphones',
              label: $t('ui_voice_devices_48691508'),
              visible: isNativeDesktop()
            }
          ]
        },
        {
          title: $t('ui_account_7e1b0d56'),
          links: [
            { href: '#privacy', icon: 'lock', label: $t('ui_privacy_54a57c31') },
            { href: '#public-posts', icon: 'globe', label: $t('public_posts_title') },
            { href: '#authorized-apps', icon: 'grid', label: $t('ui_authorized_apps_c3ecd1b4') },
            { href: '#security', icon: 'shield', label: $t('ui_security_8f6fb4eb') },
            { href: resolve('reports'), icon: 'inbox', label: $t('ui_my_reports_cc6e3f45') }
          ]
        },
        {
          title: $t('ui_build_and_operate_06e611b9'),
          links: [
            { href: '#advanced', icon: 'settings', label: $t('ui_advanced_9f088dbe') },
            {
              href: '#desktop-app',
              icon: 'screen',
              label: $t('ui_desktop_app_71028420'),
              visible: isNativeDesktop()
            },
            {
              href: '#diagnostics',
              icon: 'focus',
              label: $t('diagnostics_nav'),
              visible: isNativeDesktop()
            },
            {
              href: resolve('developers'),
              icon: 'server',
              label: $t('ui_developer_portal_1eb68022')
            },
            {
              href: resolve('administration'),
              icon: 'shield',
              label: $t('ui_administration_4b42c669'),
              visible: administrationAvailable
            }
          ]
        }
      ]}
    />
    <button
      class="settings-signout"
      type="button"
      disabled={busy || hasUnsavedChanges}
      title={hasUnsavedChanges ? $t('settings_before_leaving') : undefined}
      onclick={logout}
    >
      <Icon name="logout" size={18} />
      <span>{$t('ui_sign_out_48f0d3d3')}</span>
    </button>
  </aside>

  <section class="settings-content">
    <header class="settings-page-heading">
      <h1>{$t('ui_settings_74a883a0')}</h1>
      <a
        class="icon-button settings-close"
        href={returnHref}
        aria-label={$t('ui_close_settings_0ccfef82')}><Icon name="x" /></a
      >
    </header>

    {#if error && !hasUnsavedChanges}
      <div class="notice-banner error-banner" role="alert">{error}</div>
    {/if}
    <Toast message={notice} onDismiss={() => (notice = '')} />

    {#if !loaded}
      {#if !error}
        <div class="settings-loading" aria-label={$t('ui_loading_personal_settings_6a01e198')}>
          <span></span><span></span><span></span>
        </div>
      {:else}
        <section class="empty-state">
          <span><Icon name="user" size={28} /></span>
          <h2>{$t('ui_settings_are_unavailable_3197fb24')}</h2>
          <p>{$t('ui_return_to_kaede_and_try_opening_your_settings_7fcbbe13')}</p>
          <a class="primary-button" href={returnHref}>{$t('ui_back_to_kaede_e13fc875')}</a>
        </section>
      {/if}
    {:else}
      <section id="profile" class="settings-section">
        <div class="settings-section-heading">
          <span class="section-icon"><Icon name="user" /></span>
          <div>
            <h2>{$t('ui_profile_d696a35b')}</h2>
            <p>{$t('settings_profile_description')}</p>
          </div>
        </div>

        <div class="profile-layout">
          <div class="profile-card">
            <div class="profile-banner">
              {#if profileBannerPreview}<img
                  src={profileBannerPreview}
                  alt=""
                />{:else if profile?.banner_hash}<img
                  src={assetUrl(profile.banner_hash, 'original')}
                  alt=""
                />{:else}<span aria-hidden="true"></span>{/if}
              <button
                type="button"
                class="profile-banner-trigger"
                disabled={busy || bannerUploading || !loaded}
                aria-label={$t('ui_change_banner_6ca19843')}
                title={$t('ui_change_banner_6ca19843')}
                onclick={() => {
                  if (!busy && !bannerUploading && loaded) bannerInput?.click();
                }}
              >
                <span class="profile-media-overlay" aria-hidden="true">
                  <Icon name="image" size={16} />
                  <span>{$t('ui_change_banner_6ca19843')}</span>
                </span>
              </button>
            </div>
            <div class="profile-card-body">
              {#if profile}<ProfileIntro
                  user={{
                    ...profile,
                    display_name: displayName,
                    bio,
                    custom_status: customStatus,
                    custom_status_expires_at: null
                  }}
                  presence={presenceControl.state?.effective_status ?? 'online'}
                  disabled={busy || avatarUploading || !loaded}
                  onEditAvatar={() => {
                    if (!busy && !avatarUploading && loaded) avatarInput?.click();
                  }}
                />{/if}
            </div>
            <div class="profile-media-actions">
              <label class="secondary-button">
                <Icon name="user" size={16} />{$t('ui_change_avatar_732392ee')}
                <input
                  bind:this={avatarInput}
                  class="visually-hidden"
                  type="file"
                  accept="image/png,image/jpeg,image/gif,image/webp"
                  disabled={busy || avatarUploading || !loaded}
                  onchange={(event) => {
                    const file = event.currentTarget.files?.[0];
                    if (file && !busy && !avatarUploading && loaded) avatarFile = file;
                    event.currentTarget.value = '';
                  }}
                />
              </label>
              {#if profile?.avatar_hash}
                <button
                  class="secondary-button"
                  type="button"
                  disabled={busy || avatarUploading}
                  onclick={() => void removeAsset('avatar')}
                >
                  <Icon name="trash" size={16} />{$t('ui_remove_avatar_5ae2a862')}
                </button>
              {/if}
              <label class="secondary-button">
                <Icon name="image" size={16} />{$t('ui_change_banner_6ca19843')}
                <input
                  bind:this={bannerInput}
                  class="visually-hidden"
                  type="file"
                  accept="image/png,image/jpeg,image/gif,image/webp"
                  disabled={busy || bannerUploading || !loaded}
                  onchange={(event) => {
                    const file = event.currentTarget.files?.[0];
                    if (file && !busy && !bannerUploading && loaded)
                      void uploadAsset('banner', file);
                    event.currentTarget.value = '';
                  }}
                />
              </label>
              {#if profile?.banner_hash}
                <button
                  class="secondary-button"
                  type="button"
                  disabled={busy || bannerUploading}
                  onclick={() => void removeAsset('banner')}
                >
                  <Icon name="trash" size={16} />{$t('ui_remove_banner_0f667465')}
                </button>
              {/if}
            </div>
            {#if activeProfileUploads.length > 0}
              <div class="upload-progress" aria-live="polite">
                {#each activeProfileUploads as task (task.key)}
                  <UploadProgress
                    progress={task.progress}
                    stage={task.stage}
                    stageLabel={task.stage === 'preparing'
                      ? `Preparing ${task.label.toLowerCase()}…`
                      : task.stage === 'uploading'
                        ? `Uploading ${task.label.toLowerCase()}…`
                        : task.stage === 'scanning'
                          ? `Scanning ${task.label.toLowerCase()}…`
                          : `Applying ${task.label.toLowerCase()}…`}
                    label={`${task.label} upload`}
                  />
                {/each}
              </div>
            {/if}
          </div>
          <div class="settings-card profile-controls">
            <form
              autocomplete="off"
              onsubmit={(event) => {
                event.preventDefault();
                void saveAllSettings();
              }}
            >
              <label class="form-field compact-field"
                ><span>{$t('ui_display_name_2b7f6a84')}</span>
                <input
                  autocomplete="off"
                  bind:value={displayName}
                  maxlength="100"
                  disabled={busy}
                  placeholder={profile?.username}
                /></label
              >
              <StatusField
                bind:value={() => customStatus, setStatusDraft}
                bind:minutes={duration}
                bind:invalidReason={statusDurationError}
                expires={savedStatus ? profile?.custom_status_expires_at : null}
                disabled={busy}
              />
              <BioField bind:value={bio} disabled={busy} />
            </form>
          </div>
        </div>
      </section>
      <section id="appearance" class="settings-section">
        <div class="settings-section-heading">
          <span class="section-icon"><Icon name="palette" /></span>
          <div>
            <h2>{$t('ui_appearance_3907fa7f')}</h2>
            <p>{$t('settings_appearance_description')}</p>
          </div>
        </div>
        <div class="settings-card preference-rows">
          {#if isNativeDesktop()}<NativeThemeSettings
              bind:selected={desktopThemeDraft}
              disabled={busy}
            />{/if}
          {#if !isNativeDesktop() || !desktopThemeDraft}
            <fieldset class="theme-picker">
              <legend>{$t('ui_theme_efb52e71')}</legend>
              <label>
                <input type="radio" bind:group={settings.theme} value="system" disabled={busy} />
                <span class="theme-preview system-preview"><i></i><i></i></span>
                <strong>{$t('ui_system_6725e7bb')}</strong>
                <small>{$t('ui_match_this_device_5ac32633')}</small>
              </label>
              <label>
                <input type="radio" bind:group={settings.theme} value="light" disabled={busy} />
                <span class="theme-preview light-preview"><i></i><i></i></span>
                <strong>{$t('ui_light_dbcd5e7b')}</strong>
                <small>{$t('ui_bright_and_calm_c8bfa8e4')}</small>
              </label>
              <label>
                <input type="radio" bind:group={settings.theme} value="dark" disabled={busy} />
                <span class="theme-preview dark-preview"><i></i><i></i></span>
                <strong>{$t('ui_dark_60acc53f')}</strong>
                <small>{$t('ui_easy_on_the_eyes_826a7461')}</small>
              </label>
            </fieldset>
          {/if}
          <label class="form-field">
            <span>{$t('language_settings')}</span>
            <small>{$t('language_description')}</small>
            <select bind:value={settings.locale} disabled={busy}>
              <option value="system">{$t('language_system')}</option>
              {#each languages as language (language.code)}
                <option value={language.code}>{language.name}</option>
              {/each}
            </select>
            <a href="https://weblate.kaede.chat/" target="_blank" rel="noreferrer"
              >{$t('language_contribute')}</a
            >
          </label>
          <label class="form-field">
            <span>{$t('spoilerVisibility')}</span>
            <select name="spoiler-visibility" bind:value={spoilerDraft} disabled={busy}>
              <option value="click">{$t('spoilerClick')}</option>
              <option value="moderated">{$t('spoilerModerated')}</option>
              <option value="always">{$t('spoilerAlways')}</option>
            </select>
          </label>
          <label class="toggle-row">
            <span>
              <strong>{$t('appearance_always_play_guild_icons')}</strong>
              <small>{$t('appearance_always_play_guild_icons_description')}</small>
            </span>
            <input
              type="checkbox"
              name="always_play_animated_guild_icons"
              bind:checked={alwaysPlayGuildIconsDraft}
              disabled={busy}
            />
          </label>
          <label class="toggle-row">
            <span>
              <strong>{$t('appearance_always_play_avatars')}</strong>
              <small>{$t('appearance_always_play_avatars_description')}</small>
            </span>
            <input
              type="checkbox"
              name="always_play_animated_avatars"
              bind:checked={alwaysPlayAvatarsDraft}
              disabled={busy}
            />
          </label>
        </div>
      </section>

      <section id="accessibility" class="settings-section">
        <div class="settings-section-heading">
          <span class="section-icon"><Icon name="volume" /></span>
          <div>
            <h2>{$t('ui_accessibility_d3368cbf')}</h2>
            <p>{$t('ui_control_text_to_speech_playback_and_reading_s_32b9041f')}</p>
          </div>
        </div>
        <div class="settings-card preference-rows">
          <label class="toggle-row">
            <span>
              <strong>{$t('ui_allow_playback_and_usage_of_tts_command_34fc8872')}</strong>
              <small> {$t('ui_when_off_kaede_will_not_send_or_speak_text_to_f313f19f')} </small>
            </span>
            <input type="checkbox" bind:checked={ttsEnabledDraft} disabled={busy} />
          </label>
          <label class="form-field">
            <span>{$t('ui_text_to_speech_06a2701c')}</span>
            <small>{$t('ui_choose_which_incoming_tts_messages_this_devic_a22ac30b')}</small>
            <select bind:value={ttsPlaybackDraft} disabled={busy || !ttsEnabledDraft}>
              <option value="all">{$t('ui_for_all_channels_19334702')}</option>
              <option value="current">{$t('ui_for_current_selected_channel_667ad617')}</option>
              <option value="never">{$t('ui_never_6300ef80')}</option>
            </select>
          </label>
          <label class="form-field">
            <span
              >{$t('ui_text_to_speech_rate_value0_1486f1a9', {
                value0: String(ttsRateDraft.toFixed(1))
              })}</span
            >
            <input
              type="range"
              min="0.5"
              max="2"
              step="0.1"
              bind:value={ttsRateDraft}
              disabled={busy || !ttsEnabledDraft}
            />
          </label>
        </div>
      </section>

      <section id="notifications" class="settings-section">
        <div class="settings-section-heading">
          <span class="section-icon"><Icon name="bell" /></span>
          <div>
            <h2>{$t('ui_notifications_78801183')}</h2>
            <p>{$t('ui_choose_when_kaede_may_get_your_attention_outs_558c1c4f')}</p>
          </div>
        </div>
        <div class="settings-card preference-rows">
          <label class="toggle-row">
            <span>
              <strong
                >{isNativeDesktop()
                  ? $t('ui_desktop_notifications_04c55b31')
                  : $t('ui_browser_notifications_7761b572')}</strong
              >
              <small>
                {#if isNativeDesktop()}{$t(
                    'ui_show_operating_system_notifications_for_direc_a6842ff8'
                  )}{:else}{$t('ui_notify_you_about_direct_messages_and_messages_5fae53f0')}{/if}
              </small>
            </span>
            <input
              type="checkbox"
              bind:checked={browserNotificationsDraft}
              disabled={busy ||
                (!browserNotificationsDraft &&
                  (!browserNotifications.supported ||
                    (!isNativeDesktop() && browserNotifications.permission === 'denied')))}
            />
          </label>
          {#if !browserNotifications.supported}
            <p class="settings-helper">
              {$t('ui_this_browser_does_not_support_system_notifica_2b042d5d')}
            </p>
          {:else if !isNativeDesktop() && browserNotifications.permission === 'denied'}
            <p class="settings-helper">
              {$t('ui_notifications_are_blocked_in_your_browser_all_bfd725b6')}
            </p>
          {/if}
          <label class="toggle-row">
            <span>
              <strong>{$t('settings_notification_popups')}</strong>
              <small>{$t('settings_notification_popups_description')}</small>
            </span>
            <input type="checkbox" bind:checked={desktopNotificationPopupsDraft} disabled={busy} />
          </label>
          {#if isNativeDesktop() && developerModeDraft}
            <div class="native-device-actions">
              <button
                type="button"
                class="secondary-button"
                disabled={testingNotification ||
                  !browserNotificationsDraft ||
                  !desktopNotificationPopupsDraft}
                onclick={() => void testDesktopNotification()}
              >
                {testingNotification
                  ? $t('ui_sending_b8ed5279')
                  : $t('ui_send_test_notification_d0ef86e2')}
              </button>
            </div>
            <p class="settings-helper">
              {$t('ui_regular_message_notifications_are_intentional_024b521c')}
            </p>
          {/if}
          <label class="form-field">
            <span>{$t('call_ringtone')}</span>
            <select
              value={ringtoneDraft}
              disabled={busy || !loaded}
              onchange={(event) => {
                const tone = ringtoneFromSetting(event.currentTarget.value);
                ringtoneDraft = tone;
                if (tone !== 'silent') playCallSound(tone);
              }}
            >
              <option value="chime">{$t('call_chime')}</option>
              <option value="marimba">{$t('call_marimba')}</option>
              <option value="silent">{$t('call_silent')}</option>
            </select>
          </label>
        </div>
        <details class="settings-card presence-schedules" inert={savingSettings}>
          <summary>
            <Icon name="clock" size={18} />
            <span
              >{$t('settings_presence_schedules')}<small
                >{$t('settings_schedules_description')}</small
              ></span
            >
            <Icon name="chevron-down" size={18} />
          </summary>
          <PresenceSchedulesPanel bind:this={schedules} onSaveChanges={saveAllSettings} />
        </details>
      </section>

      <NativeVoiceSettings bind:this={voiceSettings} disabled={busy} />

      <section id="privacy" class="settings-section">
        <div class="settings-section-heading">
          <span class="section-icon"><Icon name="lock" /></span>
          <div>
            <h2>{$t('ui_privacy_54a57c31')}</h2>
            <p>{$t('privacy_description')}</p>
          </div>
        </div>
        <div class="settings-card preference-rows">
          <label class="form-field">
            <span>{$t('ui_direct_messages_95e66705')}</span>
            <small> {$t('ui_this_rule_is_enforced_by_the_server_where_you_9c7816f6')} </small>
            <select bind:value={settings.dm_privacy} disabled={busy}>
              <option value="everyone">{$t('ui_anyone_on_a_known_instance_809b95a5')}</option>
              <option value="shared_guild"
                >{$t('ui_friends_and_people_who_share_a_guild_with_me_80479275')}</option
              >
              <option value="friends">{$t('ui_friends_only_9f75521f')}</option>
            </select>
          </label>
          <label class="toggle-row">
            <span>
              <strong>{$t('privacy_default_guild_dms_label')}</strong>
              <small>{$t('privacy_default_guild_dms_description')}</small>
            </span>
            <input
              type="checkbox"
              name="default_guild_dms"
              checked={settings.default_guild_dms}
              disabled={busy || savingDefaultGuildDms}
              onchange={promptDefaultGuildDmsChange}
            />
          </label>
          <label class="toggle-row">
            <span>
              <strong>{$t('ui_age_restricted_commands_in_direct_messages_be070e4c')}</strong>
              <small>
                {profile?.age_assurance_state === 'adult'
                  ? $t('ui_allow_age_restricted_application_commands_in__2421c956')
                  : profile?.age_assurance_state === 'minor'
                    ? $t('ui_unavailable_because_this_account_is_age_assur_6427553e')
                    : $t('ui_unavailable_until_your_instance_has_completed_5179d18f')}
              </small>
            </span>
            <input
              type="checkbox"
              name="age_restricted_dm_commands_enabled"
              bind:checked={settings.age_restricted_dm_commands_enabled}
              disabled={busy || profile?.age_assurance_state !== 'adult'}
            />
          </label>
          <label class="toggle-row">
            <span>
              <strong>{$t('share_locale_with_bots')}</strong>
              <small>{$t('share_locale_with_bots_description')}</small>
            </span>
            <input type="checkbox" bind:checked={settings.share_locale_with_bots} disabled={busy} />
          </label>
          {#if shopping.state.available || shopping.state.mode !== 'disabled'}
            <ShoppingOptions
              mode={shoppingModeDraft}
              disabled={busy || shopping.busy}
              onchange={(mode) => {
                shoppingDraftTouched = mode !== shopping.state.mode;
                shoppingModeDraft = mode;
              }}
            />
          {/if}
        </div>
      </section>

      <MyPublicPosts />

      <UserApplicationInstallations />

      <section id="security" class="settings-section">
        <div class="settings-section-heading">
          <span class="section-icon"><Icon name="shield" /></span>
          <div>
            <h2>{$t('ui_security_8f6fb4eb')}</h2>
            <p>{$t('ui_protect_access_to_your_account_and_recovery_d_8eecbc8e')}</p>
          </div>
        </div>

        <div class="settings-card security-card">
          <div class="settings-card-row">
            <div class="security-label">
              <span class="status-dot" class:enabled={profile?.mfa_enabled}></span>
              <div>
                <strong>{$t('ui_two_factor_authentication_b6824cc8')}</strong>
                <p>
                  {profile?.mfa_enabled
                    ? $t('ui_an_authenticator_is_required_when_you_sign_in_17635594')
                    : $t('ui_add_an_authenticator_app_and_one_time_recover_7781d8d4')}
                </p>
              </div>
            </div>
            <span class:positive-chip={profile?.mfa_enabled} class="status-chip">
              {profile?.mfa_enabled ? $t('ui_enabled_92c1cdfd') : $t('ui_not_enabled_2b0e8048')}
            </span>
          </div>

          {#if recoveryCodes.length}
            <div class="security-flow recovery-panel">
              <div>
                <strong>{$t('ui_save_these_recovery_codes_now_1f23ad39')}</strong>
                <p>{$t('ui_each_code_works_once_they_will_not_be_shown_a_8f995c76')}</p>
              </div>
              <div class="recovery-grid">
                {#each recoveryCodes as code (code)}<code>{code}</code>{/each}
              </div>
              <button
                class="secondary-button"
                type="button"
                onclick={() => copyValue(recoveryCodes.join('\n'), 'Recovery codes')}
              >
                <Icon name="copy" size={16} />{$t('ui_copy_all_codes_17220f23')}
              </button>
            </div>
          {:else if mfaSetup}
            <form
              class="security-flow"
              onsubmit={(event) => {
                event.preventDefault();
                void enableMfa();
              }}
            >
              <div>
                <strong>{$t('ui_connect_your_authenticator_9513a621')}</strong>
                <p>{$t('ui_enter_this_secret_manually_then_verify_the_si_628077c4')}</p>
              </div>
              <div class="secret-value">
                <code>{mfaSetup.secret}</code>
                <button
                  class="icon-button"
                  type="button"
                  aria-label={$t('ui_copy_authenticator_secret_21bc8873')}
                  onclick={() => copyValue(mfaSetup?.secret ?? '', 'Authenticator secret')}
                >
                  <Icon name="copy" size={17} />
                </button>
              </div>
              <label class="form-field compact-field">
                <span>{$t('ui_verification_code_3ee75029')}</span>
                <input
                  bind:value={mfaCode}
                  inputmode="numeric"
                  autocomplete="one-time-code"
                  minlength="6"
                  maxlength="32"
                  required
                />
              </label>
              <div class="form-actions">
                <button
                  class="secondary-button"
                  type="button"
                  onclick={() => {
                    mfaSetup = null;
                    mfaCode = '';
                  }}>{$t('ui_cancel_19766ed6')}</button
                >
                <button class="primary-button" disabled={busy || mfaCode.trim().length < 6}
                  >{$t('ui_enable_authenticator_0e248002')}</button
                >
              </div>
            </form>
          {:else if profile?.mfa_enabled}
            <form
              class="security-flow"
              onsubmit={(event) => {
                event.preventDefault();
                void startMfaSetup();
              }}
            >
              <div>
                <strong>{$t('ui_replace_your_authenticator_4a8203ad')}</strong>
                <p>{$t('ui_confirm_your_password_and_current_factor_befo_42b719e7')}</p>
              </div>
              <div class="two-column-fields">
                <label class="form-field compact-field">
                  <span>{$t('ui_password_e7cf3ef4')}</span>
                  <input
                    bind:value={mfaPassword}
                    type="password"
                    autocomplete="current-password"
                    maxlength="256"
                    required
                  />
                </label>
                <label class="form-field compact-field">
                  <span>{$t('ui_current_authenticator_or_recovery_code_8221220e')}</span>
                  <input
                    bind:value={mfaCurrentCode}
                    autocomplete="one-time-code"
                    minlength="6"
                    maxlength="32"
                    required
                  />
                </label>
              </div>
              <div class="form-actions">
                <button
                  class="secondary-button"
                  disabled={busy || !mfaPassword || mfaCurrentCode.trim().length < 6}
                >
                  <Icon name="key" size={16} />{$t('ui_replace_authenticator_acf97cbe')}
                </button>
              </div>
            </form>
            <form
              class="security-flow"
              onsubmit={(event) => {
                event.preventDefault();
                void disableMfa();
              }}
            >
              <div>
                <strong>{$t('ui_disable_two_factor_authentication_c2d5063d')}</strong>
                <p>{$t('ui_this_requires_your_password_and_a_current_aut_e5c6b70a')}</p>
              </div>
              <div class="two-column-fields">
                <label class="form-field compact-field">
                  <span>{$t('ui_password_e7cf3ef4')}</span>
                  <input
                    bind:value={disablePassword}
                    type="password"
                    autocomplete="current-password"
                    maxlength="256"
                    required
                  />
                </label>
                <label class="form-field compact-field">
                  <span>{$t('ui_authenticator_code_eab11173')}</span>
                  <input
                    bind:value={disableCode}
                    autocomplete="one-time-code"
                    minlength="6"
                    maxlength="32"
                    required
                  />
                </label>
              </div>
              <div class="form-actions">
                <button
                  class="danger-button"
                  disabled={busy || !disablePassword || disableCode.trim().length < 6}
                  >{$t('ui_disable_two_factor_authentication_c2d5063d')}</button
                >
              </div>
            </form>
          {:else}
            <form
              class="security-flow"
              onsubmit={(event) => {
                event.preventDefault();
                void startMfaSetup();
              }}
            >
              <label class="form-field compact-field">
                <span>{$t('ui_confirm_your_password_bfd8c343')}</span>
                <input
                  bind:value={mfaPassword}
                  type="password"
                  autocomplete="current-password"
                  maxlength="256"
                  required
                />
              </label>
              <div class="form-actions">
                <button class="primary-button" disabled={busy || !mfaPassword}>
                  <Icon name="key" size={16} />{$t('ui_set_up_authenticator_334d116a')}
                </button>
              </div>
            </form>
          {/if}
        </div>

        {#if profile}<E2EESettings user={profile} />{/if}

        {#if emailEnabled}
          <form
            class="settings-card settings-form"
            onsubmit={(event) => {
              event.preventDefault();
              void requestEmailChange();
            }}
          >
            <div class="settings-card-row">
              <div>
                <strong>{$t('ui_email_address_f2488fd4')}</strong>
                <p>
                  {profile?.email ?? $t('ui_no_email_address_f52f60b7')}
                  {#if profile?.email_verified}
                    <span class="verified-label"
                      ><Icon name="check" size={13} />{$t('ui_verified_4f783840')}</span
                    >
                  {/if}
                </p>
              </div>
              <Icon name="mail" />
            </div>
            <div class="two-column-fields">
              <label class="form-field compact-field">
                <span>{$t('ui_new_email_0d25c8b1')}</span>
                <input
                  bind:value={nextEmail}
                  type="email"
                  autocomplete="email"
                  maxlength="320"
                  required
                />
              </label>
              <label class="form-field compact-field">
                <span>{$t('ui_current_password_72ed2bd7')}</span>
                <input
                  bind:value={emailPassword}
                  type="password"
                  autocomplete="current-password"
                  maxlength="256"
                  required
                />
              </label>
            </div>
            <div class="form-actions">
              <button
                class="secondary-button"
                disabled={busy || !nextEmail.trim() || !emailPassword}
                >{$t('ui_send_confirmation_3233612b')}</button
              >
            </div>
          </form>
        {:else if emailEnabled === false}
          <div class="settings-card settings-card-row">
            <div>
              <strong>{$t('ui_email_free_account_1283de56')}</strong>
              <p>{$t('ui_this_instance_does_not_require_or_deliver_ema_e40096e9')}</p>
            </div>
            <Icon name="mail" />
          </div>
        {/if}
        {#if profile}
          <AccountDeletion
            handle={profile.handle}
            mfaEnabled={profile.mfa_enabled}
            onDeleted={async () => {
              try {
                await Promise.all([
                  clearActiveE2EEState(),
                  disconnectDeviceCache().catch(() => undefined)
                ]);
              } finally {
                expireBrowserSession();
              }
            }}
          />
        {/if}
      </section>
      <section id="advanced" class="settings-section">
        <div class="settings-section-heading">
          <span class="section-icon"><Icon name="settings" /></span>
          <div>
            <h2>{$t('ui_advanced_9f088dbe')}</h2>
            <p>{$t('ui_optional_tools_for_development_integrations_a_52dff619')}</p>
          </div>
        </div>
        <div class="settings-card preference-rows">
          {#if !isNativeDesktop()}
            <label class="toggle-row">
              <span>
                <strong>{$t('ui_opus_discontinuous_transmission_d7a0e7e0')}</strong>
                <small>{$t('ui_reduce_outgoing_bandwidth_while_you_are_not_s_6f63c701')}</small>
              </span>
              <input type="checkbox" bind:checked={opusDtxDraft} disabled={busy} />
            </label>
          {/if}
          <label class="toggle-row">
            <span>
              <strong>{$t('ui_developer_mode_b044b8b0')}</strong>
              <small> {$t('ui_show_technical_user_channel_and_message_ids_i_ed8ff2ba')} </small>
            </span>
            <input type="checkbox" bind:checked={developerModeDraft} disabled={busy} />
          </label>
          <MediaCacheSettings {busy} />
        </div>
      </section>

      {#if isNativeDesktop()}<NativeDesktopSettings />{/if}
      {#if isNativeDesktop()}<NativeDiagnosticsSettings />{/if}
    {/if}

    <UnsavedChangesBar
      visible={hasUnsavedChanges || savingSettings}
      attention={leaveAttempted}
      {attentionNonce}
      saving={savingSettings}
      canSave={!invalidReason}
      {invalidReason}
      {error}
      placement="corner"
      disabled={busy || (shoppingDirty && shopping.busy)}
      message={$t('ui_unsaved_changes_a710c2b9')}
      attentionMessage={$t('settings_before_leaving')}
      saveLabel={$t('ui_save_changes_dd0ae7a5')}
      savingLabel={$t('ui_saving_23e39291')}
      discardLabel={leaveAttempted ? $t('settings_discard_leave') : $t('settings_discard')}
      onSave={saveAllSettings}
      onDiscard={discardAllSettings}
    />

    <footer class="settings-footer">
      <span>{$t('ui_kaede_chat_8f3c1776')}</span>
      <span
        >{$t('ui_your_handle_never_changes_value0_2d185933', {
          value0: String(profile?.handle ?? '—')
        })}</span
      >
    </footer>
  </section>
</main>

<dialog
  {@attach dismissOnBackdrop}
  bind:this={defaultGuildDmsDialog}
  class="default-guild-dms-dialog"
  aria-labelledby="default-guild-dms-dialog-title"
  onclose={() => {
    if (!savingDefaultGuildDms) {
      pendingDefaultGuildDms = null;
      defaultGuildDmsError = '';
    }
  }}
  oncancel={(event) => {
    if (savingDefaultGuildDms) event.preventDefault();
  }}
>
  {#if pendingDefaultGuildDms !== null}
    <div class="default-guild-dms-shell">
      <h2 id="default-guild-dms-dialog-title">{$t('privacy_default_guild_dms_prompt_title')}</h2>
      <p>{$t('privacy_default_guild_dms_prompt_body')}</p>
      {#if defaultGuildDmsError}
        <div class="notice-banner error-banner" role="alert">{defaultGuildDmsError}</div>
      {/if}
      <div class="default-guild-dms-actions">
        <button
          type="button"
          class="secondary-button"
          disabled={savingDefaultGuildDms}
          onclick={() => closeDefaultGuildDmsPrompt()}
        >
          {$t('ui_cancel_19766ed6')}
        </button>
        <button
          type="button"
          class="secondary-button"
          disabled={savingDefaultGuildDms}
          onclick={() => void applyDefaultGuildDmsChoice(false)}
        >
          {$t('privacy_default_guild_dms_only_new')}
        </button>
        <button
          type="button"
          class="primary-button"
          disabled={savingDefaultGuildDms}
          onclick={() => void applyDefaultGuildDmsChoice(true)}
        >
          {savingDefaultGuildDms
            ? $t('ui_updating_dfe40efe')
            : $t('privacy_default_guild_dms_apply_existing')}
        </button>
      </div>
    </div>
  {/if}
</dialog>

<style>
  .default-guild-dms-dialog {
    width: min(460px, calc(100% - 24px));
    max-height: calc(100dvh - 32px);
    margin: auto;
    padding: clamp(18px, 4vw, 24px);
    border: 1px solid var(--line);
    border-radius: 20px;
    background: var(--surface);
    color: var(--text);
    box-shadow: var(--shadow-lg);
  }

  .default-guild-dms-dialog::backdrop {
    background: rgb(0 0 0 / 62%);
  }

  .default-guild-dms-shell {
    display: grid;
    gap: 14px;
  }

  .default-guild-dms-shell h2 {
    margin: 0;
    font-size: 1.15rem;
    line-height: 1.3;
  }

  .default-guild-dms-shell p {
    margin: 0;
    color: var(--text-muted);
    font-size: var(--text-sm);
    line-height: 1.5;
  }

  .default-guild-dms-actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 8px;
    margin-top: 4px;
  }

  .default-guild-dms-actions > button:first-child {
    margin-right: auto;
  }

  @media (max-width: 480px) {
    .default-guild-dms-actions {
      flex-direction: column-reverse;
    }

    .default-guild-dms-actions > button,
    .default-guild-dms-actions > button:first-child {
      width: 100%;
      margin-right: 0;
    }
  }
  .call-mic {
    display: flex;
    align-items: center;
    gap: 0.25rem;
    color: var(--text-muted);
    font-size: 0.75rem;
    font-weight: var(--weight-medium);
  }

  @media (max-width: 600px) {
    .settings-nav .settings-back.in-call {
      width: auto;
      gap: 0.35rem;
      padding-inline: 0.5rem;
    }
  }
</style>
