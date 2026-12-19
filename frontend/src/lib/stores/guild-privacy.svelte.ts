import { api } from '$lib/api/client';
import { SvelteMap } from 'svelte/reactivity';

function guildPrivacyKey(
  guild: { id: string; origin_domain: string } | { guild_id: string; guild_domain: string }
): string {
  const id = 'id' in guild ? guild.id : guild.guild_id;
  const domain = 'origin_domain' in guild ? guild.origin_domain : guild.guild_domain;
  return `${id}@${domain.trim().toLowerCase()}`;
}

export type DmPrivacyMode = 'everyone' | 'shared_guild' | 'friends';

export interface GuildPrivacySettings {
  guild_id: string;
  guild_domain: string;
  allow_direct_messages: boolean;
}

export function defaultGuildDmsFromSettings(settings: Record<string, unknown>): boolean {
  return typeof settings.default_guild_dms === 'boolean' ? settings.default_guild_dms : true;
}

export function dmPrivacyFromSettings(settings: Record<string, unknown>): DmPrivacyMode {
  return settings.dm_privacy === 'everyone' ||
    settings.dm_privacy === 'friends' ||
    settings.dm_privacy === 'shared_guild'
    ? settings.dm_privacy
    : 'shared_guild';
}

type GuildLookupRef =
  | { id: string; origin_domain: string }
  | { guild_id: string; guild_domain: string };

function guildApiRef(guild: GuildLookupRef): string {
  const id = 'id' in guild ? guild.id : guild.guild_id;
  const domain = 'origin_domain' in guild ? guild.origin_domain : guild.guild_domain;
  return `${id}@${domain.trim()}`;
}

export class GuildPrivacyStore {
  defaultGuildDms = $state(true);
  dmPrivacy = $state<DmPrivacyMode>('shared_guild');
  loaded = $state(false);
  #overrides = new SvelteMap<string, boolean>();

  applyUserSettings(settings: Record<string, unknown>): void {
    if ('default_guild_dms' in settings || !this.loaded) {
      this.defaultGuildDms = defaultGuildDmsFromSettings(settings);
    }
    if ('dm_privacy' in settings || !this.loaded) {
      this.dmPrivacy = dmPrivacyFromSettings(settings);
    }
  }

  applyOverrides(items: GuildPrivacySettings[]): void {
    this.#overrides = new SvelteMap(
      items.map((item) => [guildPrivacyKey(item), item.allow_direct_messages])
    );
    this.loaded = true;
  }

  upsertOverride(item: GuildPrivacySettings): void {
    if (
      !item ||
      typeof item.guild_id !== 'string' ||
      typeof item.guild_domain !== 'string' ||
      typeof item.allow_direct_messages !== 'boolean'
    ) {
      return;
    }
    this.#overrides.set(guildPrivacyKey(item), item.allow_direct_messages);
  }

  clearOverrides(): void {
    this.#overrides.clear();
  }

  hasOverride(guild: GuildLookupRef): boolean {
    return this.#overrides.has(guildPrivacyKey(guild));
  }

  allowsDirectMessages(guild: GuildLookupRef): boolean {
    const key = guildPrivacyKey(guild);
    return this.#overrides.get(key) ?? this.defaultGuildDms;
  }

  async fetchGuildPrivacy(
    guild: GuildLookupRef,
    signal?: AbortSignal
  ): Promise<GuildPrivacySettings> {
    const ref = guildApiRef(guild);
    const loaded = await api<GuildPrivacySettings>(
      `/guilds/${encodeURIComponent(ref)}/privacy-settings`,
      { signal }
    );
    this.upsertOverride(loaded);
    return loaded;
  }

  async updateGuildPrivacy(
    guild: GuildLookupRef,
    allowDirectMessages: boolean,
    signal?: AbortSignal
  ): Promise<GuildPrivacySettings> {
    const ref = guildApiRef(guild);
    const updated = await api<GuildPrivacySettings>(
      `/guilds/${encodeURIComponent(ref)}/privacy-settings`,
      {
        method: 'PUT',
        signal,
        body: JSON.stringify({ allow_direct_messages: allowDirectMessages })
      }
    );
    this.upsertOverride(updated);
    return updated;
  }

  async updateGlobalDmPrivacy(nextMode: DmPrivacyMode, signal?: AbortSignal): Promise<void> {
    const updated = await api<Record<string, unknown>>('/users/@me/settings', {
      method: 'PATCH',
      signal,
      body: JSON.stringify({ dm_privacy: nextMode })
    });
    this.applyUserSettings(updated);
  }

  reset(): void {
    this.defaultGuildDms = true;
    this.dmPrivacy = 'shared_guild';
    this.loaded = false;
    this.#overrides.clear();
  }
}

export const guildPrivacy = new GuildPrivacyStore();
