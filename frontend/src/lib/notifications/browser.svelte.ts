import { asset } from '$app/paths';
import {
  isEffectiveMention,
  isPingedReply,
  type EffectiveMentionOptions
} from '$lib/chat/mentions';
import { api, userErrorMessage } from '$lib/api/client';
import { entityKey } from '$lib/chat/refs';
import { fetchChannel } from '$lib/chat/threads';
import {
  MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS,
  type Channel,
  type Message,
  type PresenceStatus,
  type UserSummary
} from '$lib/chat/types';
import { userDisplayName } from '$lib/chat/users';
import { assetUrl } from '$lib/media/assets';
import { directMessagePath, guildChannelPath } from '$lib/navigation/routes';
import { chatEntities } from '$lib/stores/entities.svelte';
import { presenceControl } from '$lib/stores/presence.svelte';
import { isNativeDesktop, nativeError, nativeInvoke } from '$lib/platform/native';
import { SvelteDate, SvelteMap, SvelteSet, SvelteURL } from 'svelte/reactivity';

import { ringtoneFromSetting } from '$lib/voice/call-sounds';
import { messageNotificationBody } from './message-body';

export type GuildNotificationLevel = 'all' | 'mentions' | 'none';

export interface GuildNotificationSettings {
  guild_id: string;
  guild_domain: string;
  level: GuildNotificationLevel;
  muted: boolean;
  mute_expires_at: string | null;
  suppress_everyone: boolean;
  suppress_roles: boolean;
  mobile_push: boolean;
}

export type GuildNotificationPreference = Pick<
  GuildNotificationSettings,
  'guild_id' | 'guild_domain' | 'level'
> &
  Partial<Omit<GuildNotificationSettings, 'guild_id' | 'guild_domain' | 'level'>>;

export interface GuildNotificationSettingsUpdate {
  level?: GuildNotificationLevel;
  muted?: boolean;
  mute_expires_at?: string | null;
  suppress_everyone?: boolean;
  suppress_roles?: boolean;
  mobile_push?: boolean;
}

export type GuildMuteDurationMinutes = 15 | 60 | 180 | 480 | 1440 | null;

export const GUILD_MUTE_DURATION_MINUTES: readonly GuildMuteDurationMinutes[] = [
  15,
  60,
  180,
  480,
  1440,
  null
];

export interface NotificationHealth {
  message: string;
  retryable: boolean;
  pendingCount: number;
}

type GuildLookupRef =
  | { id: string; origin_domain: string }
  | { guild_id: string; guild_domain: string };

export function guildNotificationPreferenceKey(guild: GuildLookupRef): string {
  const id = 'id' in guild ? guild.id : guild.guild_id;
  const domain = 'origin_domain' in guild ? guild.origin_domain : guild.guild_domain;
  return `${id}@${domain.trim().toLowerCase()}`;
}

function guildIdentityParts(guild: GuildLookupRef): { guild_id: string; guild_domain: string } {
  const guild_id = 'id' in guild ? guild.id : guild.guild_id;
  const guild_domain = ('origin_domain' in guild ? guild.origin_domain : guild.guild_domain).trim();
  return { guild_id, guild_domain };
}

export function defaultGuildNotificationSettings(guild: GuildLookupRef): GuildNotificationSettings {
  const { guild_id, guild_domain } = guildIdentityParts(guild);
  return {
    guild_id,
    guild_domain,
    level: 'mentions',
    muted: false,
    mute_expires_at: null,
    suppress_everyone: false,
    suppress_roles: false,
    mobile_push: true
  };
}

export function isGuildNotificationMuted(
  settings: Pick<GuildNotificationSettings, 'muted' | 'mute_expires_at'> | null | undefined,
  nowMs = Date.now()
): boolean {
  if (!settings?.muted) return false;
  if (settings.mute_expires_at === null) return true;
  const expiresMs = Date.parse(settings.mute_expires_at);
  return Number.isFinite(expiresMs) && expiresMs > nowMs;
}

export function muteDurationExpiresAt(
  durationMinutes: GuildMuteDurationMinutes,
  nowMs = Date.now()
): string | null {
  if (durationMinutes === null) return null;
  return new SvelteDate(nowMs + durationMinutes * 60_000).toISOString();
}

export function normalizeGuildNotificationSettings(
  preference: GuildNotificationPreference,
  nowMs = Date.now()
): GuildNotificationSettings {
  const level: GuildNotificationLevel =
    preference.level === 'all' || preference.level === 'none' ? preference.level : 'mentions';
  const candidateExpiresAt =
    typeof preference.mute_expires_at === 'string' && preference.mute_expires_at.trim()
      ? preference.mute_expires_at
      : null;
  const activeMute = isGuildNotificationMuted(
    { muted: preference.muted === true, mute_expires_at: candidateExpiresAt },
    nowMs
  );
  return {
    guild_id: preference.guild_id,
    guild_domain: preference.guild_domain.trim(),
    level,
    muted: activeMute,
    mute_expires_at: activeMute ? candidateExpiresAt : null,
    suppress_everyone: preference.suppress_everyone === true,
    suppress_roles: preference.suppress_roles === true,
    mobile_push: typeof preference.mobile_push === 'boolean' ? preference.mobile_push : true
  };
}

export function browserNotificationsFromSettings(settings: Record<string, unknown>): boolean {
  return settings.browser_notifications === true;
}

export function browserNotificationsConfigured(settings: Record<string, unknown>): boolean {
  return typeof settings.browser_notifications === 'boolean';
}

export function desktopNotificationPopupsFromSettings(settings: Record<string, unknown>): boolean {
  return settings.desktop_notification_popups !== false;
}

export function resolveNotificationPresence(
  storedPreference: string | null,
  projectedPresence: PresenceStatus
): PresenceStatus {
  if (storedPreference === 'dnd' || projectedPresence === 'dnd') return 'dnd';
  if (storedPreference === 'online' || storedPreference === 'idle') {
    return storedPreference;
  }
  if (storedPreference === 'invisible') return 'offline';
  return projectedPresence;
}

export function shouldOfferBrowserNotificationPrompt(
  supported: boolean,
  permission: NotificationPermission,
  enabled: boolean,
  promptHandled: boolean,
  configured = true
): boolean {
  if (!supported || permission === 'denied') return false;
  // Account data can be restored or reset independently of browser storage.
  // In that case an old local "handled" flag must not hide the only route to
  // recreate the missing account-level notification preference.
  if (!configured) return true;
  if (promptHandled) return false;
  return permission === 'default' || !enabled;
}

export interface MessageNotificationPolicyOptions extends EffectiveMentionOptions {
  guildMuted?: boolean;
}

export function shouldNotifyForMessage(
  message: Message,
  currentUser: UserSummary,
  isDirectMessage: boolean,
  guildLevel: GuildNotificationLevel = 'mentions',
  currentPresence: PresenceStatus = 'online',
  options: MessageNotificationPolicyOptions = {}
): boolean {
  if (currentPresence === 'dnd') return false;
  if (((message.flags ?? 0) & MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS) !== 0) return false;
  if (message.author_id === currentUser.id && message.author_domain === currentUser.origin_domain) {
    return false;
  }
  if (isDirectMessage) return true;
  if (options.guildMuted) return false;
  if (guildLevel === 'none') return false;
  if (guildLevel === 'all') return true;
  return isEffectiveMention(message, currentUser, {
    suppressEveryone: options.suppressEveryone,
    suppressRoles: options.suppressRoles,
    memberRoleIds: options.memberRoleIds,
    localDomain: options.localDomain ?? currentUser.origin_domain
  });
}

export function notificationAuthorName(author: UserSummary | null | undefined): string {
  return author ? userDisplayName(author) : 'Someone';
}

export class BrowserNotifications {
  enabled = $state(false);
  configured = $state(false);
  popupsEnabled = $state(true);
  ringtone = $state<ReturnType<typeof ringtoneFromSetting>>('chime');
  permission = $state<NotificationPermission>('default');
  permissionError = $state('');
  promptHandled = $state(false);
  health = $state<NotificationHealth>({ message: '', retryable: false, pendingCount: 0 });
  dismissedHealthMessage = $state('');
  #now = $state(Date.now());
  #muteExpiryTimer: ReturnType<typeof setTimeout> | null = null;
  #settingsLoaded = false;
  #guildPreferencesLoaded = false;
  #guildSettings = new SvelteMap<string, GuildNotificationSettings>();
  #pendingMessages = new SvelteMap<string, Message>();
  #deliveryInFlight = new SvelteSet<string>();
  #deliveryFailures = new SvelteSet<string>();
  #dismissedPrompts = new SvelteSet<string>();
  #healthIssues = new SvelteMap<string, string>();
  #generation = 0;
  #onHealthRecoveryNeeded: (() => void) | null = null;
  #lastRecoveryTriggerAt = 0;

  get supported(): boolean {
    return isNativeDesktop() || (typeof window !== 'undefined' && 'Notification' in window);
  }

  get now(): number {
    return this.#now;
  }

  apply(settings: Record<string, unknown>): void {
    this.ringtone = ringtoneFromSetting(settings.call_ringtone);
    this.configured = browserNotificationsConfigured(settings);
    this.enabled = browserNotificationsFromSettings(settings);
    this.popupsEnabled = desktopNotificationPopupsFromSettings(settings);
    this.#settingsLoaded = true;
    this.clearHealthIssue('settings');
    this.refreshPermission();
    this.#flushPending();
  }

  applyGuildPreferences(preferences: GuildNotificationPreference[]): void {
    const nowMs = Date.now();
    this.#now = nowMs;
    this.#guildSettings = new SvelteMap(
      preferences.map((preference) => [
        guildNotificationPreferenceKey(preference),
        normalizeGuildNotificationSettings(preference, nowMs)
      ])
    );
    this.#guildPreferencesLoaded = true;
    this.#scheduleNextMuteExpiry();
    this.clearHealthIssue('guild-preferences');
    this.#flushPending();
  }

  upsertGuildSettings(preference: GuildNotificationPreference): GuildNotificationSettings {
    const nowMs = Date.now();
    this.#now = nowMs;
    const key = guildNotificationPreferenceKey(preference);
    const existing = this.#guildSettings.get(key);
    const merged: GuildNotificationPreference = existing
      ? { ...existing, ...preference }
      : preference;
    const normalized = normalizeGuildNotificationSettings(merged, nowMs);
    this.#guildSettings.set(key, normalized);
    this.#scheduleNextMuteExpiry();
    this.#flushPending();
    return normalized;
  }

  setGuildPreference(
    guild: { id: string; origin_domain: string },
    levelOrPatch:
      | GuildNotificationLevel
      | Partial<Omit<GuildNotificationSettings, 'guild_id' | 'guild_domain'>>
  ): void {
    const key = guildNotificationPreferenceKey(guild);
    const existing = this.#guildSettings.get(key) ?? defaultGuildNotificationSettings(guild);
    const next: GuildNotificationPreference =
      typeof levelOrPatch === 'string'
        ? { ...existing, level: levelOrPatch }
        : { ...existing, ...levelOrPatch };
    this.upsertGuildSettings(next);
  }

  guildSettingsFor(guild: GuildLookupRef): GuildNotificationSettings {
    const nowMs = this.#now;
    const stored = this.#guildSettings.get(guildNotificationPreferenceKey(guild));
    if (!stored) return defaultGuildNotificationSettings(guild);
    if (!isGuildNotificationMuted(stored, nowMs) && (stored.muted || stored.mute_expires_at)) {
      return { ...stored, muted: false, mute_expires_at: null };
    }
    return stored;
  }

  isGuildMuted(guild: GuildLookupRef, nowMs = this.#now): boolean {
    return isGuildNotificationMuted(
      this.#guildSettings.get(guildNotificationPreferenceKey(guild)),
      nowMs
    );
  }

  async fetchGuildSettings(
    guild: GuildLookupRef,
    signal?: AbortSignal
  ): Promise<GuildNotificationSettings> {
    const { guild_id, guild_domain } = guildIdentityParts(guild);
    const loaded = await api<GuildNotificationSettings>(
      `/guilds/${encodeURIComponent(`${guild_id}@${guild_domain}`)}/notification-settings`,
      { signal }
    );
    return this.upsertGuildSettings(loaded);
  }

  async updateGuildSettings(
    guild: GuildLookupRef,
    patch: GuildNotificationSettingsUpdate,
    signal?: AbortSignal
  ): Promise<GuildNotificationSettings> {
    const { guild_id, guild_domain } = guildIdentityParts(guild);
    const updated = await api<GuildNotificationSettings>(
      `/guilds/${encodeURIComponent(`${guild_id}@${guild_domain}`)}/notification-settings`,
      {
        method: 'PUT',
        signal,
        body: JSON.stringify(patch)
      }
    );
    return this.upsertGuildSettings(updated);
  }

  refreshNow(nowMs = Date.now()): void {
    this.#expireDueMutes(nowMs);
  }

  #clearMuteExpiryTimer(): void {
    if (this.#muteExpiryTimer !== null) {
      clearTimeout(this.#muteExpiryTimer);
      this.#muteExpiryTimer = null;
    }
  }

  #expireDueMutes(nowMs = Date.now()): void {
    this.#now = nowMs;
    for (const [key, entry] of this.#guildSettings) {
      if (
        entry.muted &&
        entry.mute_expires_at !== null &&
        !isGuildNotificationMuted(entry, nowMs)
      ) {
        this.#guildSettings.set(key, { ...entry, muted: false, mute_expires_at: null });
      }
    }
    this.#scheduleNextMuteExpiry();
  }

  #scheduleNextMuteExpiry(): void {
    this.#clearMuteExpiryTimer();
    const nowMs = Date.now();
    let earliestExpiresMs: number | null = null;
    for (const [key, entry] of this.#guildSettings) {
      if (!entry.muted || entry.mute_expires_at === null) continue;
      const expiresMs = Date.parse(entry.mute_expires_at);
      if (!Number.isFinite(expiresMs) || expiresMs <= nowMs) {
        this.#guildSettings.set(key, { ...entry, muted: false, mute_expires_at: null });
        continue;
      }
      if (earliestExpiresMs === null || expiresMs < earliestExpiresMs) {
        earliestExpiresMs = expiresMs;
      }
    }
    if (earliestExpiresMs === null || typeof setTimeout !== 'function') return;
    const delayMs = Math.min(2_147_483_647, Math.max(10, earliestExpiresMs - nowMs + 20));
    const timer = setTimeout(() => {
      this.#expireDueMutes(Date.now());
    }, delayMs);
    if (typeof timer === 'object' && timer !== null && 'unref' in timer) {
      (timer as { unref?: () => void }).unref?.();
    }
    this.#muteExpiryTimer = timer;
  }

  refreshPermission(): void {
    this.permission = isNativeDesktop()
      ? 'granted'
      : this.supported
        ? Notification.permission
        : 'denied';
  }

  refreshPromptPreference(): void {
    if (typeof window === 'undefined') return;
    try {
      this.promptHandled = window.localStorage.getItem('kaede:notification-prompt') === 'handled';
    } catch {
      this.promptHandled = false;
    }
  }

  markPromptHandled(): void {
    this.promptHandled = true;
    if (typeof window === 'undefined') return;
    try {
      window.localStorage.setItem('kaede:notification-prompt', 'handled');
    } catch {
      // Private browsing modes can make localStorage unavailable. The in-memory
      // flag still prevents the prompt from repeating during this page load.
    }
  }

  isPromptDismissed(user: UserSummary): boolean {
    const key = `kaede:notification-prompt:${entityKey(user)}`;
    if (this.#dismissedPrompts.has(key)) return true;
    try {
      return window.localStorage.getItem(key) === 'dismissed';
    } catch {
      return false;
    }
  }

  dismissPrompt(user: UserSummary): void {
    const key = `kaede:notification-prompt:${entityKey(user)}`;
    this.#dismissedPrompts.add(key);
    try {
      window.localStorage.setItem(key, 'dismissed');
    } catch {
      // Keep the account's decision in memory when browser storage is unavailable.
    }
  }

  async requestPermission(): Promise<NotificationPermission> {
    this.permissionError = '';
    if (isNativeDesktop()) {
      try {
        await nativeInvoke('native_notifications_prepare');
        this.permission = 'granted';
      } catch (caught) {
        this.permissionError = userErrorMessage(
          nativeError(caught),
          'Could not enable desktop notifications. Check system notification settings and try again.'
        );
        this.permission = 'denied';
      }
      return this.permission;
    }
    if (!this.supported) {
      this.permission = 'denied';
      return this.permission;
    }
    try {
      this.permission = await Notification.requestPermission();
    } catch (caught) {
      this.permissionError = userErrorMessage(
        caught,
        'The browser could not request notification permission. Check site settings and try again.'
      );
      this.permission = 'denied';
    }
    return this.permission;
  }

  disable(): void {
    this.#generation += 1;
    this.#clearMuteExpiryTimer();
    this.enabled = false;
    this.configured = false;
    this.popupsEnabled = true;
    this.promptHandled = false;
    this.#settingsLoaded = false;
    this.#guildPreferencesLoaded = false;
    this.#guildSettings.clear();
    this.#pendingMessages.clear();
    this.#deliveryInFlight.clear();
    this.#deliveryFailures.clear();
    this.#healthIssues.clear();
    this.dismissedHealthMessage = '';
    this.#lastRecoveryTriggerAt = 0;
    this.#syncHealth();
  }

  mentionOptionsForChannel(
    channel: Pick<Channel, 'guild_id' | 'guild_domain'> | null | undefined,
    currentUser: UserSummary | null | undefined,
    memberRoleIdsOverride?: readonly string[] | null
  ): EffectiveMentionOptions {
    if (!currentUser) return {};
    if (!channel?.guild_id || !channel.guild_domain) {
      return { localDomain: currentUser.origin_domain };
    }
    const guildSettings = this.guildSettingsFor({
      guild_id: channel.guild_id,
      guild_domain: channel.guild_domain
    });
    const selfMember =
      memberRoleIdsOverride !== undefined
        ? null
        : chatEntities.members.get(
            `${channel.guild_id}@${channel.guild_domain}:${entityKey(currentUser)}`
          );
    return {
      suppressEveryone: guildSettings.suppress_everyone,
      suppressRoles: guildSettings.suppress_roles,
      memberRoleIds: memberRoleIdsOverride ?? selfMember?.role_ids ?? null,
      localDomain: currentUser.origin_domain
    };
  }

  #mentionOptionsForChannel(
    channel: Pick<Channel, 'guild_id' | 'guild_domain'>,
    currentUser: UserSummary
  ): MessageNotificationPolicyOptions {
    if (!channel.guild_id || !channel.guild_domain) {
      return { localDomain: currentUser.origin_domain };
    }
    const guildSettings = this.guildSettingsFor({
      guild_id: channel.guild_id,
      guild_domain: channel.guild_domain
    });
    const selfMember = chatEntities.members.get(
      `${channel.guild_id}@${channel.guild_domain}:${entityKey(currentUser)}`
    );
    return {
      guildMuted: isGuildNotificationMuted(guildSettings, Date.now()),
      suppressEveryone: guildSettings.suppress_everyone,
      suppressRoles: guildSettings.suppress_roles,
      memberRoleIds: selfMember?.role_ids ?? null,
      localDomain: currentUser.origin_domain
    };
  }

  #effectiveGuildLevel(channel: Channel): GuildNotificationLevel {
    const threadLevel = channel.member?.notification_level;
    if (threadLevel && threadLevel !== 'inherit') {
      return threadLevel;
    }
    if (channel.guild_id && channel.guild_domain) {
      return this.guildSettingsFor({
        guild_id: channel.guild_id,
        guild_domain: channel.guild_domain
      }).level;
    }
    return 'mentions';
  }

  #allowsNotification(message: Message, currentUser: UserSummary, channel: Channel): boolean {
    const projectedPresence = chatEntities.presenceFor(currentUser);
    if (presenceControl.state?.suppress_notifications) return false;
    const currentPresence = resolveNotificationPresence(
      presenceControl.state?.effective_status ?? null,
      projectedPresence
    );
    const isDirectMessage = channel.guild_id === null;
    const effectiveLevel = this.#effectiveGuildLevel(channel);
    const options = this.#mentionOptionsForChannel(channel, currentUser);
    return shouldNotifyForMessage(
      message,
      currentUser,
      isDirectMessage,
      effectiveLevel,
      currentPresence,
      options
    );
  }

  notifyMessage(message: Message): void {
    if (document.visibilityState === 'visible' && document.hasFocus()) {
      const user = chatEntities.currentUser;
      if (
        !this.enabled ||
        !this.#settingsLoaded ||
        !this.#guildPreferencesLoaded ||
        !user ||
        !isPingedReply(message, user) ||
        typeof Audio === 'undefined'
      )
        return;
      const channel = chatEntities.channels.get(`${message.channel_id}@${message.channel_domain}`);
      if (!channel) return;
      const mentionOptions = this.#mentionOptionsForChannel(channel, user);
      const effectiveReplyMention =
        channel.guild_id === null || isEffectiveMention(message, user, mentionOptions);
      if (
        effectiveReplyMention &&
        channel.member?.notification_level !== 'none' &&
        this.#allowsNotification(message, user, channel)
      ) {
        // Autoplay may be blocked until the first interaction with the app.
        void new Audio(asset('sounds/reply.wav')).play().catch(() => {});
      }
      return;
    }
    if (this.#settingsLoaded && (!this.enabled || !this.popupsEnabled)) {
      return;
    }
    if (((message.flags ?? 0) & MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS) !== 0) {
      return;
    }
    const currentUser = chatEntities.currentUser;
    if (
      currentUser &&
      message.author_id === currentUser.id &&
      message.author_domain === currentUser.origin_domain
    ) {
      return;
    }
    if (!this.#settingsLoaded || !this.#guildPreferencesLoaded) {
      if (this.#healthIssues.has('settings') || this.#healthIssues.has('guild-preferences')) {
        this.#triggerHealthRecovery();
      }
      this.#queuePending(message);
      return;
    }
    void this.#attemptDelivery(message, this.#generation);
  }

  hasHealthIssue(key: 'settings' | 'guild-preferences'): boolean {
    return this.#healthIssues.has(key);
  }

  setHealthRecoveryHandler(handler: (() => void) | null): void {
    this.#onHealthRecoveryNeeded = handler;
  }

  handleAppActive(): void {
    if (document.visibilityState !== 'visible' || !document.hasFocus()) return;
    if (!this.#pendingMessages.size && !this.#deliveryFailures.size) return;
    this.#pendingMessages.clear();
    this.#deliveryFailures.clear();
    this.#healthIssues.delete('delivery');
    this.#healthIssues.delete('entities');
    this.#syncHealth();
  }

  #triggerHealthRecovery(): void {
    if (!this.#onHealthRecoveryNeeded) return;
    const now = Date.now();
    if (now - this.#lastRecoveryTriggerAt < 5_000) return;
    this.#lastRecoveryTriggerAt = now;
    this.#onHealthRecoveryNeeded();
  }

  reportHealthIssue(key: 'settings' | 'guild-preferences', message: string): void {
    if (key === 'settings') this.#settingsLoaded = false;
    if (key === 'guild-preferences') this.#guildPreferencesLoaded = false;
    this.#healthIssues.set(key, message);
    this.#syncHealth();
  }

  clearHealthIssue(key: 'settings' | 'guild-preferences'): void {
    this.#healthIssues.delete(key);
    this.#syncHealth();
  }

  retryPending(): void {
    this.refreshPermission();
    this.#healthIssues.delete('queue');
    this.#flushPending();
  }

  dismissHealth(): void {
    this.dismissedHealthMessage = this.health.message;
  }

  async #attemptDelivery(message: Message, generation: number): Promise<void> {
    if (generation !== this.#generation) return;
    const key = entityKey(message);
    const inFlightKey = `${generation}:${key}`;
    if (this.#deliveryInFlight.has(inFlightKey)) return;
    this.#deliveryInFlight.add(inFlightKey);
    try {
      const delivered = await this.#deliver(message, generation);
      if (generation !== this.#generation) return;
      if (delivered) {
        this.#pendingMessages.delete(key);
        if (!this.#pendingMessages.size) this.#healthIssues.delete('entities');
        this.#deliveryFailures.delete(key);
        if (!this.#deliveryFailures.size) this.#healthIssues.delete('delivery');
      } else {
        this.#queuePending(message);
      }
    } finally {
      this.#deliveryInFlight.delete(inFlightKey);
      this.#syncHealth();
    }
  }

  async #deliver(message: Message, generation: number): Promise<boolean> {
    if (!this.enabled || !this.popupsEnabled) return true;
    if (!this.supported) {
      this.#deliveryFailed(
        message,
        'This browser cannot show system notifications. Use a supported browser or the Kaede desktop app.'
      );
      return false;
    }
    if (!isNativeDesktop() && Notification.permission !== 'granted') {
      this.refreshPermission();
      this.#deliveryFailed(
        message,
        this.permission === 'denied'
          ? 'Browser notifications are blocked. Allow them in this site’s settings, then retry.'
          : 'Browser notification permission is required. Retry and allow notifications when prompted.'
      );
      return false;
    }

    const currentUser = chatEntities.currentUser;
    if (!currentUser) {
      this.#healthIssues.set(
        'entities',
        'Notification details are still loading. Kaede is holding the alert until they are available.'
      );
      this.#syncHealth();
      return false;
    }
    const channelRef = `${message.channel_id}@${message.channel_domain}`;
    let channel: Channel | null | undefined = chatEntities.channels.get(channelRef);
    if (!channel) {
      try {
        channel = await this.#fetchChannelWithRetry(channelRef, generation);
        if (!channel) return true;
        if (generation !== this.#generation) return true;
        chatEntities.channels.upsert(channel);
      } catch (caught) {
        if (generation !== this.#generation) return true;
        if (document.visibilityState === 'visible' && document.hasFocus()) return true;
        this.#deliveryFailed(
          message,
          userErrorMessage(
            caught,
            'Could not load the channel for this notification. Retry to load it again.'
          )
        );
        return false;
      }
      if (document.visibilityState === 'visible' && document.hasFocus()) return true;
    }
    if (!this.enabled || !this.popupsEnabled) return true;
    this.#healthIssues.delete('entities');
    if (!this.#allowsNotification(message, currentUser, channel)) return true;
    const isDirectMessage = channel.guild_id === null;

    const author =
      message.author ?? chatEntities.users.get(`${message.author_id}@${message.author_domain}`);
    const authorName = notificationAuthorName(author);
    const guild =
      channel.guild_id && channel.guild_domain
        ? chatEntities.guilds.get(`${channel.guild_id}@${channel.guild_domain}`)
        : undefined;
    const title = isDirectMessage
      ? authorName
      : `${authorName} in #${channel.name ?? 'channel'}${guild ? ` · ${guild.name}` : ''}`;
    const body = messageNotificationBody(message);
    const icon = author?.avatar_hash
      ? new SvelteURL(assetUrl(author.avatar_hash, 'thumbnail_128', author), window.location.origin)
          .href
      : undefined;
    if (isNativeDesktop()) {
      try {
        await nativeInvoke('native_notify', {
          title,
          body,
          sensitive: false,
          deepLink: guild ? guildChannelPath(guild, channel) : directMessagePath(channel)
        });
        return true;
      } catch (caught) {
        if (generation === this.#generation) {
          this.#deliveryFailed(
            message,
            userErrorMessage(
              nativeError(caught),
              'Desktop notification delivery failed. Check system notification settings and try again.'
            )
          );
        }
        return false;
      }
    }
    try {
      const notification = new Notification(title, {
        body,
        icon,
        tag: `message:${entityKey(message)}`
      });
      notification.onclick = () => {
        window.focus();
        const destination = guild ? guildChannelPath(guild, channel) : directMessagePath(channel);
        window.location.assign(destination);
        notification.close();
      };
    } catch (caught) {
      // Notification permission can be revoked between the permission check and construction.
      this.refreshPermission();
      this.#deliveryFailed(
        message,
        this.permission === 'denied'
          ? 'Browser notifications are now blocked. Allow them in this site’s settings, then retry.'
          : userErrorMessage(
              caught,
              'The browser could not show a notification. Check browser and system notification settings, then retry.'
            )
      );
      return false;
    }
    return true;
  }

  async #fetchChannelWithRetry(channelRef: string, generation: number): Promise<Channel | null> {
    try {
      return await fetchChannel(channelRef);
    } catch (caught) {
      if (generation !== this.#generation) return null;
      if (document.visibilityState === 'visible' && document.hasFocus()) return null;
      if (!this.#isTransientFetchError(caught)) throw caught;
      await new Promise((resolve) => setTimeout(resolve, 400));
      if (generation !== this.#generation) return null;
      if (document.visibilityState === 'visible' && document.hasFocus()) return null;
      return fetchChannel(channelRef);
    }
  }

  #isTransientFetchError(caught: unknown): boolean {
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

  #deliveryFailed(message: Message, detail: string): void {
    this.#deliveryFailures.add(entityKey(message));
    this.#healthIssues.set('delivery', detail);
    this.#syncHealth();
  }

  #queuePending(message: Message): void {
    this.#pendingMessages.set(entityKey(message), message);
    if (this.#pendingMessages.size > 50) {
      const oldest = this.#pendingMessages.keys().next().value as string | undefined;
      if (oldest) {
        this.#pendingMessages.delete(oldest);
        this.#deliveryFailures.delete(oldest);
        this.#healthIssues.set(
          'queue',
          'Some system notifications could not be queued. Review Kaede’s unread badges for messages you may have missed.'
        );
      }
    }
    this.#syncHealth();
  }

  #flushPending(): void {
    if (!this.#settingsLoaded || !this.#guildPreferencesLoaded) return;
    const appIsActive = document.visibilityState === 'visible' && document.hasFocus();
    for (const [key, message] of this.#pendingMessages) {
      if (appIsActive) {
        this.#pendingMessages.delete(key);
        this.#deliveryFailures.delete(key);
      } else {
        void this.#attemptDelivery(message, this.#generation);
      }
    }
    if (!this.#deliveryFailures.size) this.#healthIssues.delete('delivery');
    if (!this.#pendingMessages.size) this.#healthIssues.delete('entities');
    this.#syncHealth();
  }

  #syncHealth(): void {
    const message = this.#healthIssues.values().next().value ?? '';
    if (!message) this.dismissedHealthMessage = '';
    this.health = {
      message,
      retryable: this.#healthIssues.size > 0,
      pendingCount: this.#pendingMessages.size
    };
  }
}

export const browserNotifications = new BrowserNotifications();

export function guildMentionOptionsForChannel(
  channel: Pick<Channel, 'guild_id' | 'guild_domain'> | null | undefined,
  currentUser: UserSummary | null | undefined,
  memberRoleIdsOverride?: readonly string[] | null
): EffectiveMentionOptions {
  if (!currentUser) return {};
  if (!channel?.guild_id || !channel.guild_domain) {
    return { localDomain: currentUser.origin_domain };
  }
  const guildSettings = browserNotifications.guildSettingsFor({
    guild_id: channel.guild_id,
    guild_domain: channel.guild_domain
  });
  const selfMember =
    memberRoleIdsOverride !== undefined
      ? null
      : chatEntities.members.get(
          `${channel.guild_id}@${channel.guild_domain}:${entityKey(currentUser)}`
        );
  return {
    suppressEveryone: guildSettings.suppress_everyone,
    suppressRoles: guildSettings.suppress_roles,
    memberRoleIds: memberRoleIdsOverride ?? selfMember?.role_ids ?? null,
    localDomain: currentUser.origin_domain
  };
}
