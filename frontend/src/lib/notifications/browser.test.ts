import { afterEach, describe, expect, it, vi } from 'vitest';

import { fetchChannel } from '$lib/chat/threads';
import {
  MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS,
  type Channel,
  type Message,
  type UserSummary
} from '$lib/chat/types';
import { chatEntities } from '$lib/stores/entities.svelte';
import {
  browserNotificationsConfigured,
  browserNotificationsFromSettings,
  BrowserNotifications,
  desktopNotificationPopupsFromSettings,
  guildNotificationPreferenceKey,
  notificationAuthorName,
  resolveNotificationPresence,
  shouldNotifyForMessage,
  shouldOfferBrowserNotificationPrompt
} from './browser.svelte';

vi.mock('$lib/chat/threads', () => ({ fetchChannel: vi.fn() }));

afterEach(() => {
  vi.clearAllMocks();
  chatEntities.clearSession();
  vi.unstubAllGlobals();
});

const currentUser = { id: '1', origin_domain: 'home.test' } as UserSummary;
const message = {
  author_id: '2',
  author_domain: 'remote.test',
  mention_user_refs: []
} as unknown as Message;

describe('browser notification settings', () => {
  it('never exposes an unresolved local placeholder handle in notification titles', () => {
    const title = notificationAuthorName({
      id: '2',
      origin_domain: 'remote.test',
      username: 'history_deadbeef',
      handle: 'history_deadbeef@remote.test',
      display_name: null,
      avatar_hash: null,
      banner_hash: null,
      bio: null,
      custom_status: null,
      profile_version: '1',
      profile_resolved: false
    });
    expect(title).toContain('remote.test');
    expect(title).not.toContain('history_deadbeef');
  });

  it('uses the same normalized key for stored and live guild references', () => {
    expect(
      guildNotificationPreferenceKey({ guild_id: '10', guild_domain: 'Remote.Example ' })
    ).toBe('10@remote.example');
    expect(guildNotificationPreferenceKey({ id: '10', origin_domain: 'remote.example' })).toBe(
      '10@remote.example'
    );
  });

  it('requires an explicit true value', () => {
    expect(browserNotificationsFromSettings({ browser_notifications: true })).toBe(true);
    expect(browserNotificationsFromSettings({ browser_notifications: false })).toBe(false);
    expect(browserNotificationsFromSettings({ browser_notifications: 'true' })).toBe(false);
  });

  it('distinguishes an erased preference from an explicit opt-out', () => {
    expect(browserNotificationsConfigured({})).toBe(false);
    expect(browserNotificationsConfigured({ browser_notifications: false })).toBe(true);
    expect(browserNotificationsConfigured({ browser_notifications: true })).toBe(true);
  });

  it('opt-in eligibility', () => {
    expect(shouldOfferBrowserNotificationPrompt(true, 'default', false, false)).toBe(true);
    expect(shouldOfferBrowserNotificationPrompt(true, 'default', true, false)).toBe(true);
    expect(shouldOfferBrowserNotificationPrompt(true, 'granted', false, false)).toBe(true);
    expect(shouldOfferBrowserNotificationPrompt(true, 'granted', true, false)).toBe(false);
    expect(shouldOfferBrowserNotificationPrompt(true, 'denied', false, false)).toBe(false);
    expect(shouldOfferBrowserNotificationPrompt(true, 'default', false, true)).toBe(false);
    expect(shouldOfferBrowserNotificationPrompt(false, 'default', false, false)).toBe(false);
    expect(shouldOfferBrowserNotificationPrompt(true, 'granted', false, true, false)).toBe(true);
    expect(shouldOfferBrowserNotificationPrompt(true, 'granted', false, true, true)).toBe(false);
  });

  it('keeps Not now for the same account when notification settings are missing', () => {
    const stored = new Map<string, string>();
    vi.stubGlobal('window', {
      localStorage: {
        getItem: (key: string) => stored.get(key) ?? null,
        setItem: (key: string, value: string) => stored.set(key, value)
      }
    });
    const notifications = new BrowserNotifications();
    notifications.apply({});
    notifications.dismissPrompt(currentUser);
    expect(notifications.isPromptDismissed(currentUser)).toBe(true);
    const reload = new BrowserNotifications();
    reload.apply({});
    expect(reload.isPromptDismissed(currentUser)).toBe(true);
    expect(reload.isPromptDismissed({ ...currentUser, origin_domain: 'other.test' })).toBe(false);
    vi.stubGlobal('window', {});
    reload.dismissPrompt(currentUser);
    expect(reload.isPromptDismissed(currentUser)).toBe(true);
  });

  it('notifies for DMs and explicit guild mentions, but never for the sender’s own message', () => {
    expect(shouldNotifyForMessage(message, currentUser, true)).toBe(true);
    expect(shouldNotifyForMessage(message, currentUser, false)).toBe(false);
    expect(
      shouldNotifyForMessage(
        {
          ...message,
          mention_user_refs: [{ id: currentUser.id, origin_domain: currentUser.origin_domain }]
        },
        currentUser,
        false
      )
    ).toBe(true);
    expect(
      shouldNotifyForMessage(
        { ...message, author_id: currentUser.id, author_domain: currentUser.origin_domain },
        currentUser,
        true
      )
    ).toBe(false);
  });

  it('applies the selected guild notification level', () => {
    expect(shouldNotifyForMessage(message, currentUser, false, 'all')).toBe(true);
    expect(shouldNotifyForMessage(message, currentUser, false, 'mentions')).toBe(false);
    expect(shouldNotifyForMessage(message, currentUser, false, 'none')).toBe(false);
    const mention = {
      ...message,
      mention_user_refs: [{ id: currentUser.id, origin_domain: currentUser.origin_domain }]
    };
    expect(shouldNotifyForMessage(mention, currentUser, false, 'mentions')).toBe(true);
    expect(shouldNotifyForMessage(mention, currentUser, false, 'none')).toBe(false);
  });

  it('suppresses every notification while the current user is in do not disturb', () => {
    expect(shouldNotifyForMessage(message, currentUser, true, 'all', 'dnd')).toBe(false);
    expect(
      shouldNotifyForMessage(
        {
          ...message,
          mention_user_refs: [{ id: currentUser.id, origin_domain: currentUser.origin_domain }]
        },
        currentUser,
        false,
        'mentions',
        'dnd'
      )
    ).toBe(false);
  });

  it('presence preference/projection precedence', () => {
    expect(resolveNotificationPresence('dnd', 'online')).toBe('dnd');
    expect(resolveNotificationPresence('online', 'dnd')).toBe('dnd');
    expect(resolveNotificationPresence('invisible', 'online')).toBe('offline');
    expect(resolveNotificationPresence(null, 'dnd')).toBe('dnd');
    expect(resolveNotificationPresence('invalid', 'idle')).toBe('idle');
  });

  it('pings only the mentioned recipient of a focused reply and respects notification settings', () => {
    const play = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal(
      'Audio',
      class {
        play = play;
      }
    );
    vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true });
    chatEntities.ingestCurrentUser(currentUser);
    chatEntities.channels.upsert({
      id: '10',
      origin_domain: 'home.test',
      guild_id: '3',
      guild_domain: 'home.test'
    } as Channel);
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([]);
    const reply = {
      ...message,
      channel_id: '10',
      channel_domain: 'home.test',
      referenced_message_id: '4',
      mention_user_refs: [currentUser]
    };
    notifications.notifyMessage({ ...reply, mention_user_refs: [] });
    notifications.notifyMessage({
      ...reply,
      mention_user_refs: [{ id: '1', origin_domain: 'remote.test' }]
    });
    notifications.notifyMessage({ ...reply, referenced_message_id: null });
    notifications.notifyMessage({ ...reply, author_id: '1', author_domain: 'home.test' });
    expect(play).not.toHaveBeenCalled();
    notifications.notifyMessage(reply);
    expect(play).toHaveBeenCalledTimes(1);
    notifications.setGuildPreference({ id: '3', origin_domain: 'home.test' }, 'none');
    notifications.notifyMessage(reply);
    notifications.applyGuildPreferences([]);
    notifications.apply({ browser_notifications: false });
    notifications.notifyMessage(reply);
    expect(play).toHaveBeenCalledTimes(1);
  });

  it('queues an alert and exposes health guidance when browser permission was revoked', async () => {
    class DeniedNotification {
      static permission: NotificationPermission = 'denied';
    }
    vi.stubGlobal('window', { Notification: DeniedNotification });
    vi.stubGlobal('Notification', DeniedNotification);
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([]);

    notifications.notifyMessage({
      ...message,
      id: '20',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test'
    });
    await Promise.resolve();

    expect(notifications.health.pendingCount).toBe(1);
    expect(notifications.health.message).toContain('blocked');
  });

  it('defaults desktop notification popups to enabled unless explicitly set to false', () => {
    expect(desktopNotificationPopupsFromSettings({})).toBe(true);
    expect(desktopNotificationPopupsFromSettings({ desktop_notification_popups: true })).toBe(true);
    expect(desktopNotificationPopupsFromSettings({ desktop_notification_popups: false })).toBe(
      false
    );
    expect(desktopNotificationPopupsFromSettings({ desktop_notification_popups: 'false' })).toBe(
      true
    );
  });

  it('suppresses background popups when desktop_notification_popups is false while keeping foreground reply sound', async () => {
    const delivered = vi.fn();
    const play = vi.fn().mockResolvedValue(undefined);
    class GrantedNotification {
      constructor() {
        delivered();
      }
      close() {}
      static permission: NotificationPermission = 'granted';
    }
    vi.stubGlobal('window', { Notification: GrantedNotification });
    vi.stubGlobal('Notification', GrantedNotification);
    vi.stubGlobal(
      'Audio',
      class {
        play = play;
      }
    );
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    chatEntities.ingestCurrentUser(currentUser);
    chatEntities.channels.upsert({
      id: '10',
      origin_domain: 'home.test',
      guild_id: null,
      guild_domain: null
    } as Channel);
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true, desktop_notification_popups: false });
    notifications.applyGuildPreferences([]);

    const reply = {
      ...message,
      id: '30',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test',
      referenced_message_id: '4',
      mention_user_refs: [currentUser]
    };
    notifications.notifyMessage(reply);
    await Promise.resolve();

    expect(delivered).not.toHaveBeenCalled();
    expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });

    // Foreground reply sound still plays when popups are disabled.
    vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true });
    notifications.notifyMessage(reply);
    expect(play).toHaveBeenCalledTimes(1);

    // Re-enabling popups restores background popup delivery.
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    notifications.apply({ browser_notifications: true, desktop_notification_popups: true });
    notifications.notifyMessage({ ...reply, id: '31' });
    await Promise.resolve();
    expect(delivered).toHaveBeenCalledTimes(1);
  });

  it('deliberately skips alerts when notifications are disabled without creating a failure', async () => {
    const delivered = vi.fn();
    class GrantedNotification {
      constructor() {
        delivered();
      }
      close() {}
      static permission: NotificationPermission = 'granted';
    }
    vi.stubGlobal('window', { Notification: GrantedNotification });
    vi.stubGlobal('Notification', GrantedNotification);
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    chatEntities.ingestCurrentUser(currentUser);
    chatEntities.channels.upsert({
      id: '10',
      origin_domain: 'home.test',
      guild_id: null,
      guild_domain: null,
      type: 1,
      name: null,
      topic: null,
      position: 0,
      parent_id: null,
      parent_domain: null,
      rate_limit_per_user: 0,
      last_message_id: null,
      last_message_domain: null
    });
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: false });
    notifications.applyGuildPreferences([]);

    notifications.notifyMessage({
      ...message,
      id: '21',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test'
    });
    await Promise.resolve();

    expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });
    expect(delivered).not.toHaveBeenCalled();
  });
  it('pauses delivery after a preference refresh fails instead of using a stale snapshot', async () => {
    const delivered = vi.fn();
    class GrantedNotification {
      constructor() {
        delivered();
      }
      close() {}
      static permission: NotificationPermission = 'granted';
    }
    vi.stubGlobal('window', { Notification: GrantedNotification });
    vi.stubGlobal('Notification', GrantedNotification);
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    chatEntities.ingestCurrentUser(currentUser);
    chatEntities.channels.upsert({
      id: '10',
      origin_domain: 'home.test',
      guild_id: null,
      guild_domain: null,
      type: 1,
      name: null,
      topic: null,
      position: 0,
      parent_id: null,
      parent_domain: null,
      rate_limit_per_user: 0,
      last_message_id: null,
      last_message_domain: null
    });
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([]);
    notifications.reportHealthIssue(
      'guild-preferences',
      'Could not refresh guild notification preferences.'
    );

    notifications.notifyMessage({
      ...message,
      id: '22',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test'
    });

    expect(notifications.health.pendingCount).toBe(1);
    expect(delivered).not.toHaveBeenCalled();
    notifications.applyGuildPreferences([]);
    await Promise.resolve();
    expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });
    expect(delivered).toHaveBeenCalledOnce();
  });
  it('does not retain own-message or do-not-disturb alerts in the retry queue', async () => {
    let delivered = 0;
    class GrantedNotification {
      static permission: NotificationPermission = 'granted';
      onclick: (() => void) | null = null;

      constructor() {
        delivered += 1;
      }

      close() {}
    }
    vi.stubGlobal('window', { Notification: GrantedNotification });
    vi.stubGlobal('Notification', GrantedNotification);
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    chatEntities.ingestCurrentUser(currentUser);
    chatEntities.channels.upsert({
      id: '10',
      origin_domain: 'home.test',
      guild_id: null,
      guild_domain: null,
      type: 1,
      name: null,
      topic: null,
      position: 0,
      parent_id: null,
      parent_domain: null,
      rate_limit_per_user: 0,
      last_message_id: null,
      last_message_domain: null
    });
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([]);

    notifications.notifyMessage({
      ...message,
      id: '23',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test',
      author_id: currentUser.id,
      author_domain: currentUser.origin_domain
    });
    await Promise.resolve();
    chatEntities.setPresence(currentUser, 'dnd');
    notifications.notifyMessage({
      ...message,
      id: '24',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test'
    });
    await Promise.resolve();

    expect(delivered).toBe(0);
    expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });
  });

  it('fetches an uncached channel with permission already granted', async () => {
    const delivered = vi.fn();
    class GrantedNotification {
      static permission = 'granted';
      constructor() {
        delivered();
      }
    }
    vi.stubGlobal('window', { Notification: GrantedNotification });
    vi.stubGlobal('Notification', GrantedNotification);
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    chatEntities.ingestCurrentUser(currentUser);
    vi.mocked(fetchChannel).mockResolvedValue({
      id: '10',
      origin_domain: 'home.test',
      guild_id: null,
      guild_domain: null
    } as Channel);
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([]);
    notifications.notifyMessage({
      ...message,
      id: '26',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test'
    });
    await vi.waitFor(() => expect(delivered).toHaveBeenCalledOnce());
    expect(fetchChannel).toHaveBeenCalledWith('10@home.test');
    expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });
  });

  it('dismisses without disabling delivery and clears stale entity warnings on retry', async () => {
    class GrantedNotification {
      static permission = 'granted';
    }
    vi.stubGlobal('window', { Notification: GrantedNotification });
    vi.stubGlobal('Notification', GrantedNotification);
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([]);
    notifications.notifyMessage({
      ...message,
      id: '27',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test'
    });
    await Promise.resolve();
    expect(notifications.health.message).toContain('details are still loading');
    notifications.dismissHealth();
    notifications.applyGuildPreferences([]);
    await Promise.resolve();
    expect(notifications.dismissedHealthMessage).toBe(notifications.health.message);
    expect(notifications.enabled).toBe(true);
    expect(notifications.health.pendingCount).toBe(1);
    vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true });
    notifications.retryPending();
    expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });
    expect(notifications.dismissedHealthMessage).toBe('');
  });

  it('does not requeue an old-account native notification after disable', async () => {
    let rejectDelivery!: (reason: unknown) => void;
    const invoke = vi.fn(
      () =>
        new Promise<void>((_resolve, reject) => {
          rejectDelivery = reject;
        })
    );
    vi.stubGlobal('window', {
      __TAURI__: { core: { invoke } },
      localStorage: { getItem: () => null },
      location: { origin: 'https://chat.example' }
    });
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    chatEntities.ingestCurrentUser(currentUser);
    chatEntities.channels.upsert({
      id: '10',
      origin_domain: 'home.test',
      guild_id: null,
      guild_domain: null,
      type: 1,
      name: null,
      topic: null,
      position: 0,
      parent_id: null,
      parent_domain: null,
      rate_limit_per_user: 0,
      last_message_id: null,
      last_message_domain: null
    });
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([]);
    notifications.notifyMessage({
      ...message,
      id: '25',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test'
    });
    await Promise.resolve();

    notifications.disable();
    rejectDelivery(new Error('native delivery failed'));
    await Promise.resolve();
    await Promise.resolve();

    expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });
  });

  it('enforces guild mute, suppressions, MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS, and ignores mobile_push on PC', () => {
    const play = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal(
      'Audio',
      class {
        play = play;
      }
    );
    vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true });
    chatEntities.ingestCurrentUser(currentUser);
    chatEntities.channels.upsert({
      id: '10',
      origin_domain: 'home.test',
      guild_id: '3',
      guild_domain: 'home.test'
    } as Channel);

    // Silent flag suppresses notifications even in DMs and 'all' guilds
    expect(
      shouldNotifyForMessage(
        { ...message, flags: MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS },
        currentUser,
        true,
        'all'
      )
    ).toBe(false);

    // Muted guild suppresses even 'all' and direct mentions
    const directMention: Message = {
      ...message,
      mention_user_refs: [currentUser],
      direct_mention_user_refs: [currentUser]
    };
    expect(
      shouldNotifyForMessage(directMention, currentUser, false, 'all', 'online', {
        guildMuted: true
      })
    ).toBe(false);

    // Unmuted 'mentions' with suppress_everyone=true suppresses @everyone but allows direct @user
    const everyoneMention: Message = {
      ...message,
      mention_user_refs: [currentUser],
      direct_mention_user_refs: [],
      mention_everyone: true
    };
    expect(
      shouldNotifyForMessage(everyoneMention, currentUser, false, 'mentions', 'online', {
        suppressEveryone: true
      })
    ).toBe(false);
    expect(
      shouldNotifyForMessage(everyoneMention, currentUser, false, 'all', 'online', {
        suppressEveryone: true
      })
    ).toBe(true);
    expect(
      shouldNotifyForMessage(directMention, currentUser, false, 'mentions', 'online', {
        suppressEveryone: true,
        suppressRoles: true
      })
    ).toBe(true);

    // Muted guild silences foreground reply sound; mobile_push=false does NOT silence PC sound
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([
      {
        guild_id: '3',
        guild_domain: 'home.test',
        level: 'mentions',
        muted: true,
        mute_expires_at: null,
        suppress_everyone: false,
        suppress_roles: false,
        mobile_push: false
      }
    ]);
    const reply = {
      ...directMention,
      channel_id: '10',
      channel_domain: 'home.test',
      referenced_message_id: '4'
    };
    notifications.notifyMessage(reply);
    expect(play).not.toHaveBeenCalled();

    notifications.setGuildPreference({ id: '3', origin_domain: 'home.test' }, { muted: false });
    notifications.notifyMessage(reply);
    expect(play).toHaveBeenCalledTimes(1);
    notifications.disable();
  });

  it('automatically expires timed guild mutes when mute_expires_at elapses', () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date('2026-12-19T08:00:00Z'));
      const notifications = new BrowserNotifications();
      notifications.applyGuildPreferences([
        {
          guild_id: '3',
          guild_domain: 'home.test',
          level: 'mentions',
          muted: true,
          mute_expires_at: '2026-12-19T08:15:00Z',
          suppress_everyone: true,
          suppress_roles: false,
          mobile_push: true
        }
      ]);

      expect(notifications.isGuildMuted({ id: '3', origin_domain: 'home.test' })).toBe(true);

      vi.advanceTimersByTime(15 * 60_000 + 50);

      expect(notifications.isGuildMuted({ id: '3', origin_domain: 'home.test' })).toBe(false);
      expect(notifications.guildSettingsFor({ id: '3', origin_domain: 'home.test' })).toMatchObject(
        {
          muted: false,
          mute_expires_at: null,
          suppress_everyone: true
        }
      );
      notifications.disable();
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not queue pending notifications when disabled or popups are off and guild preferences fail', () => {
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: false });
    notifications.reportHealthIssue(
      'guild-preferences',
      'Kaede lost contact with your instance. Check your connection and try again.'
    );

    notifications.notifyMessage({
      ...message,
      id: '40',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test'
    });
    expect(notifications.health.pendingCount).toBe(0);

    notifications.apply({ browser_notifications: true, desktop_notification_popups: false });
    notifications.notifyMessage({
      ...message,
      id: '41',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test'
    });
    expect(notifications.health.pendingCount).toBe(0);
    notifications.disable();
  });

  it('suppresses lost-contact delivery errors when the app regains focus during channel lookup', async () => {
    let rejectFetch!: (reason: unknown) => void;
    vi.mocked(fetchChannel).mockImplementation(
      () =>
        new Promise<Channel>((_resolve, reject) => {
          rejectFetch = reject;
        })
    );
    class GrantedNotification {
      static permission: NotificationPermission = 'granted';
      close() {}
    }
    vi.stubGlobal('window', { Notification: GrantedNotification });
    vi.stubGlobal('Notification', GrantedNotification);
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    chatEntities.ingestCurrentUser(currentUser);
    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([]);

    notifications.notifyMessage({
      ...message,
      id: '42',
      origin_domain: 'home.test',
      channel_id: '99',
      channel_domain: 'home.test'
    });
    vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true });
    rejectFetch(
      new Error('Kaede lost contact with your instance. Check your connection and try again.')
    );
    await vi.waitFor(() => {
      expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });
    });
    notifications.disable();
  });

  it('recovers and delivers a queued notification after a transient lost-contact channel fetch failure', async () => {
    const delivered = vi.fn();
    class GrantedNotification {
      static permission: NotificationPermission = 'granted';
      constructor() {
        delivered();
      }
      close() {}
    }
    vi.stubGlobal('window', { Notification: GrantedNotification });
    vi.stubGlobal('Notification', GrantedNotification);
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    chatEntities.ingestCurrentUser(currentUser);
    const lostContactError =
      'Kaede lost contact with your instance. Check your connection and try again.';
    vi.mocked(fetchChannel)
      .mockRejectedValueOnce(new Error(lostContactError))
      .mockResolvedValueOnce({
        id: '100',
        origin_domain: 'home.test',
        guild_id: null,
        guild_domain: null
      } as Channel);

    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([]);
    notifications.notifyMessage({
      ...message,
      id: '43',
      origin_domain: 'home.test',
      channel_id: '100',
      channel_domain: 'home.test'
    });

    await vi.waitFor(() => {
      expect(notifications.health).toEqual({
        message: lostContactError,
        retryable: true,
        pendingCount: 1
      });
    });
    expect(delivered).not.toHaveBeenCalled();

    notifications.retryPending();
    await vi.waitFor(() => {
      expect(delivered).toHaveBeenCalledOnce();
      expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });
    });
    notifications.disable();
  });

  it('does not queue own or silent messages while preferences are degraded and triggers recovery', () => {
    const recover = vi.fn();
    vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
    chatEntities.ingestCurrentUser(currentUser);
    const notifications = new BrowserNotifications();
    notifications.setHealthRecoveryHandler(recover);
    notifications.apply({ browser_notifications: true });
    notifications.reportHealthIssue(
      'guild-preferences',
      'Kaede lost contact with your instance. Check your connection and try again.'
    );

    notifications.notifyMessage({
      ...message,
      id: '44',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test',
      author_id: currentUser.id,
      author_domain: currentUser.origin_domain
    });
    notifications.notifyMessage({
      ...message,
      id: '45',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test',
      flags: MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS
    });
    expect(notifications.health.pendingCount).toBe(0);
    expect(recover).not.toHaveBeenCalled();

    notifications.notifyMessage({
      ...message,
      id: '46',
      origin_domain: 'home.test',
      channel_id: '10',
      channel_domain: 'home.test'
    });
    expect(notifications.health.pendingCount).toBe(1);
    expect(recover).toHaveBeenCalledOnce();
    notifications.setHealthRecoveryHandler(null);
    notifications.disable();
  });

  it('clears pending delivery failure when the desktop window regains focus', async () => {
    class GrantedNotification {
      static permission: NotificationPermission = 'granted';
      close() {}
    }
    vi.stubGlobal('window', { Notification: GrantedNotification });
    vi.stubGlobal('Notification', GrantedNotification);
    vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => false });
    chatEntities.ingestCurrentUser(currentUser);
    vi.mocked(fetchChannel).mockRejectedValueOnce(
      new Error('Kaede lost contact with your instance. Check your connection and try again.')
    );

    const notifications = new BrowserNotifications();
    notifications.apply({ browser_notifications: true });
    notifications.applyGuildPreferences([]);
    notifications.notifyMessage({
      ...message,
      id: '47',
      origin_domain: 'home.test',
      channel_id: '101',
      channel_domain: 'home.test'
    });

    await vi.waitFor(() => {
      expect(notifications.health.pendingCount).toBe(1);
    });

    vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true });
    notifications.handleAppActive();
    expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });
    notifications.disable();
  });

  it('retries fetchChannel once on a transient transport error before surfacing lost contact', async () => {
    vi.useFakeTimers();
    try {
      const delivered = vi.fn();
      class GrantedNotification {
        static permission: NotificationPermission = 'granted';
        constructor() {
          delivered();
        }
        close() {}
      }
      vi.stubGlobal('window', { Notification: GrantedNotification });
      vi.stubGlobal('Notification', GrantedNotification);
      vi.stubGlobal('document', { visibilityState: 'hidden', hasFocus: () => false });
      chatEntities.ingestCurrentUser(currentUser);
      vi.mocked(fetchChannel)
        .mockRejectedValueOnce(Object.assign(new Error('Service unavailable'), { status: 503 }))
        .mockResolvedValueOnce({
          id: '102',
          origin_domain: 'home.test',
          guild_id: null,
          guild_domain: null
        } as Channel);

      const notifications = new BrowserNotifications();
      notifications.apply({ browser_notifications: true });
      notifications.applyGuildPreferences([]);
      notifications.notifyMessage({
        ...message,
        id: '48',
        origin_domain: 'home.test',
        channel_id: '102',
        channel_domain: 'home.test'
      });

      await vi.advanceTimersByTimeAsync(450);

      expect(fetchChannel).toHaveBeenCalledTimes(2);
      expect(delivered).toHaveBeenCalledOnce();
      expect(notifications.health).toEqual({ message: '', retryable: false, pendingCount: 0 });
      notifications.disable();
    } finally {
      vi.useRealTimers();
    }
  });
});
