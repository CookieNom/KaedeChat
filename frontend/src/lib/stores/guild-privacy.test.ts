import { describe, expect, it } from 'vitest';

import { submenuPosition } from '$lib/ui/context-menu';
import {
  defaultGuildDmsFromSettings,
  dmPrivacyFromSettings,
  GuildPrivacyStore
} from './guild-privacy.svelte';

describe('guild privacy store and submenu viewport clamping', () => {
  it('inherits default_guild_dms when no per-guild override exists and clears overrides on bulk reset', () => {
    const store = new GuildPrivacyStore();
    expect(defaultGuildDmsFromSettings({})).toBe(true);
    expect(defaultGuildDmsFromSettings({ default_guild_dms: false })).toBe(false);
    expect(dmPrivacyFromSettings({ dm_privacy: 'friends' })).toBe('friends');
    expect(dmPrivacyFromSettings({})).toBe('shared_guild');

    const guildA = { id: '1', origin_domain: 'Chat.Example' };
    const guildB = { id: '2', origin_domain: 'chat.example' };

    store.applyUserSettings({ default_guild_dms: false, dm_privacy: 'shared_guild' });
    expect(store.allowsDirectMessages(guildA)).toBe(false);
    expect(store.hasOverride(guildA)).toBe(false);

    store.applyOverrides([
      { guild_id: '1', guild_domain: 'chat.example', allow_direct_messages: true }
    ]);
    expect(store.hasOverride(guildA)).toBe(true);
    expect(store.allowsDirectMessages(guildA)).toBe(true);
    expect(store.allowsDirectMessages(guildB)).toBe(false);

    // Retroactive apply_default_guild_dms_to_existing clears overrides so all guilds inherit default
    store.applyUserSettings({ default_guild_dms: true });
    store.clearOverrides();
    expect(store.hasOverride(guildA)).toBe(false);
    expect(store.allowsDirectMessages(guildA)).toBe(true);
    expect(store.allowsDirectMessages(guildB)).toBe(true);
  });

  it('clamps tall submenus to viewport bounds for bottom-rail guilds', () => {
    const pos = submenuPosition({ left: 76, right: 300 }, { top: 680 }, 260, 320, 1280, 760);
    expect(pos.left).toBe(306);
    expect(pos.top).toBe(432); // 760 - 8 - 320

    // Flips to the left when right side overflows viewportWidth
    const flipped = submenuPosition({ left: 900, right: 1120 }, { top: 100 }, 260, 200, 1280, 760);
    expect(flipped.left).toBe(634); // 900 - 6 - 260
    expect(flipped.top).toBe(100);
  });
});
