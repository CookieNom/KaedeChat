import { entityKey } from '$lib/chat/refs';
import { SvelteSet } from 'svelte/reactivity';
import type {
  Channel,
  Guild,
  GuildMemberSummary,
  Message,
  ReadStateStatus,
  Relationship,
  PresenceStatus,
  UserSummary
} from '$lib/chat/types';

type Keyed = { id: string; origin_domain: string };

export class NormalizedCollection<T> {
  records = $state<Record<string, T>>({});
  order = $state<string[]>([]);

  constructor(private readonly keyOf: (item: T) => string) {}

  get values(): T[] {
    return this.order.flatMap((key) => (this.records[key] ? [this.records[key]] : []));
  }

  get(key: string): T | undefined {
    return this.records[key];
  }

  replace(items: T[]): void {
    const records: Record<string, T> = {};
    const order: string[] = [];
    for (const item of items) {
      const key = this.keyOf(item);
      if (!(key in records)) order.push(key);
      records[key] = item;
    }
    this.records = records;
    this.order = order;
  }

  replaceWhere(items: T[], predicate: (item: T) => boolean): void {
    const retained = this.values.filter((item) => !predicate(item));
    this.replace([...retained, ...items]);
  }

  upsert(item: T, options: { append?: boolean } = {}): void {
    const key = this.keyOf(item);
    const existing = this.records[key];
    this.records = { ...this.records, [key]: existing ? { ...existing, ...item } : item };
    if (options.append === false) {
      this.order = [key, ...this.order.filter((itemKey) => itemKey !== key)];
    } else if (!this.order.includes(key)) {
      this.order = [...this.order, key];
    }
  }

  upsertMany(items: T[]): void {
    for (const item of items) this.upsert(item);
  }

  update(key: string, transform: (item: T) => T): void {
    const current = this.records[key];
    if (current) this.records = { ...this.records, [key]: transform(current) };
  }

  remove(key: string): void {
    if (!(key in this.records)) return;
    const records = { ...this.records };
    delete records[key];
    this.records = records;
    this.order = this.order.filter((item) => item !== key);
  }

  clear(): void {
    this.records = {};
    this.order = [];
  }
}

const keyed = (item: Keyed) => entityKey(item);
const readStateKey = (item: ReadStateStatus) => `${item.channel_id}@${item.channel_domain}`;
const memberKey = (item: GuildMemberSummary) =>
  `${item.guild_id}@${item.guild_domain}:${entityKey(item.user)}`;
const relationshipKey = (item: Relationship) => entityKey(item.user);

export class ChatEntityStore {
  guilds = new NormalizedCollection<Guild>(keyed);
  channels = new NormalizedCollection<Channel>(keyed);
  directMessagesLoaded = $state(false);
  users = new NormalizedCollection<UserSummary>(keyed);
  messages = new NormalizedCollection<Message>(keyed);
  readStates = new NormalizedCollection<ReadStateStatus>(readStateKey);
  members = new NormalizedCollection<GuildMemberSummary>(memberKey);
  relationships = new NormalizedCollection<Relationship>(relationshipKey);
  presences = $state<Record<string, PresenceStatus>>({});
  currentUser = $state<UserSummary | null>(null);

  ingestGuilds(guilds: Guild[]): void {
    this.guilds.upsertMany(guilds);
    this.channels.upsertMany(guilds.flatMap((guild) => guild.channels ?? []));
  }

  ingestDirectMessages(channels: Channel[]): void {
    this.directMessagesLoaded = true;
    this.channels.replaceWhere(channels, (channel) => channel.guild_id === null);
    this.users.upsertMany(channels.flatMap((channel) => channel.recipients ?? []));
  }

  upsertGuildChannel(channel: Channel): void {
    this.channels.upsert(channel, { append: channel.guild_id !== null });
    if (!channel.guild_id || !channel.guild_domain) return;
    this.guilds.update(`${channel.guild_id}@${channel.guild_domain}`, (guild) => ({
      ...guild,
      channels: (guild.channels ?? []).some((item) => entityKey(item) === entityKey(channel))
        ? (guild.channels ?? []).map((item) =>
            entityKey(item) === entityKey(channel) ? { ...item, ...channel } : item
          )
        : [...(guild.channels ?? []), channel]
    }));
  }

  updateChannelPermissions(
    channel: Pick<Channel, 'id' | 'origin_domain'>,
    permissions: string
  ): void {
    const key = entityKey(channel);
    this.channels.update(key, (current) => ({ ...current, permissions }));
    this.guilds.replace(
      this.guilds.values.map((guild) => ({
        ...guild,
        channels: (guild.channels ?? []).map((current) =>
          entityKey(current) === key ? { ...current, permissions } : current
        )
      }))
    );
  }

  invalidateGuildPermissionProjection(guildRef: string): void {
    this.guilds.update(guildRef, (guild) => ({
      ...guild,
      permissions: undefined,
      actor_highest_role_id: undefined,
      channels: (guild.channels ?? []).map((channel) => ({
        ...channel,
        permissions: undefined
      }))
    }));
    this.channels.replace(
      this.channels.values.map((channel) =>
        channel.guild_id &&
        channel.guild_domain &&
        `${channel.guild_id}@${channel.guild_domain}` === guildRef
          ? { ...channel, permissions: undefined }
          : channel
      )
    );
  }

  removeChannel(channel: Pick<Channel, 'id' | 'origin_domain'>): void {
    const key = entityKey(channel);
    this.channels.remove(key);
    this.messages.replaceWhere(
      [],
      (message) =>
        message.channel_id === channel.id && message.channel_domain === channel.origin_domain
    );
    this.readStates.remove(key);
    this.guilds.replace(
      this.guilds.values.map((guild) => ({
        ...guild,
        channels: (guild.channels ?? []).filter((item) => entityKey(item) !== key)
      }))
    );
  }

  removeGuild(guild: Pick<Guild, 'id' | 'origin_domain'>): void {
    const guildRef = entityKey(guild);
    const belongsToGuild = (guildId: string | null, guildDomain: string | null) =>
      guildId === guild.id && guildDomain === guild.origin_domain;
    const channelKeys = new SvelteSet(
      [
        ...this.channels.values.filter((channel) =>
          belongsToGuild(channel.guild_id, channel.guild_domain)
        ),
        ...(this.guilds.get(guildRef)?.channels ?? [])
      ].map(entityKey)
    );

    this.guilds.remove(guildRef);
    this.channels.replaceWhere([], (channel) =>
      belongsToGuild(channel.guild_id, channel.guild_domain)
    );
    this.messages.replaceWhere([], (message) =>
      channelKeys.has(`${message.channel_id}@${message.channel_domain}`)
    );
    this.readStates.replaceWhere(
      [],
      (state) =>
        belongsToGuild(state.guild_id, state.guild_domain) ||
        channelKeys.has(`${state.channel_id}@${state.channel_domain}`)
    );
    this.members.replaceWhere([], (member) => belongsToGuild(member.guild_id, member.guild_domain));
  }

  ingestCurrentUser(user: UserSummary): void {
    this.currentUser = user;
    this.users.upsert(user);
  }

  applyUserProfile(user: UserSummary): void {
    const key = entityKey(user);
    this.users.upsert(user);
    this.messages.replace(
      this.messages.values.map((message) =>
        message.author_id === user.id && message.author_domain === user.origin_domain
          ? { ...message, author: { ...(message.author ?? user), ...user } }
          : message
      )
    );
    this.members.replace(
      this.members.values.map((member) =>
        entityKey(member.user) === key ? { ...member, user: { ...member.user, ...user } } : member
      )
    );
    this.channels.replace(
      this.channels.values.map((channel) => ({
        ...channel,
        recipients: channel.recipients?.map((recipient) =>
          entityKey(recipient) === key ? { ...recipient, ...user } : recipient
        )
      }))
    );
    this.relationships.replace(
      this.relationships.values.map((relationship) =>
        entityKey(relationship.user) === key
          ? { ...relationship, user: { ...relationship.user, ...user } }
          : relationship
      )
    );
    if (this.currentUser && entityKey(this.currentUser) === key) {
      this.currentUser = { ...this.currentUser, ...user };
    }
  }

  setPresence(user: Pick<UserSummary, 'id' | 'origin_domain'>, status: PresenceStatus): void {
    this.presences = { ...this.presences, [entityKey(user)]: status };
  }

  ingestPresences(
    presences: Array<{
      user_id: string;
      user_domain: string;
      status: PresenceStatus;
    }>
  ): void {
    for (const presence of presences) {
      this.setPresence(
        { id: presence.user_id, origin_domain: presence.user_domain },
        presence.status
      );
    }
  }

  presenceFor(user: Pick<UserSummary, 'id' | 'origin_domain'>): PresenceStatus {
    return this.presences[entityKey(user)] ?? 'offline';
  }

  ingestMembers(members: GuildMemberSummary[]): void {
    this.members.replace(members);
    for (const member of members) {
      this.users.upsert(member.user);
      if (member.presence) this.setPresence(member.user, member.presence);
    }
  }

  isBlocked(user: Pick<UserSummary, 'id' | 'origin_domain'> | null | undefined): boolean {
    return !!user && this.relationships.get(entityKey(user))?.type === 'blocked';
  }

  isMessageBlocked(message: Message | null | undefined): boolean {
    return (
      !!message && this.isBlocked({ id: message.author_id, origin_domain: message.author_domain })
    );
  }

  messagesFor(channelId: string, channelDomain: string): Message[] {
    return this.messages.values.filter(
      (message) => message.channel_id === channelId && message.channel_domain === channelDomain
    );
  }

  beginGatewaySession(user: UserSummary): void {
    const sameAccount = Boolean(
      this.currentUser && entityKey(this.currentUser) === entityKey(user)
    );
    this.clearSession({ preserveMembers: sameAccount, preserveMessages: sameAccount });
    this.ingestCurrentUser(user);
  }

  clearSession(options: { preserveMembers?: boolean; preserveMessages?: boolean } = {}): void {
    this.guilds.clear();
    this.channels.clear();
    this.directMessagesLoaded = false;
    this.users.clear();
    // HTTP history can arrive before the initial gateway READY for this account.
    if (!options.preserveMessages) this.messages.clear();
    this.readStates.clear();
    if (!options.preserveMembers) this.members.clear();
    this.relationships.clear();
    this.presences = {};
    this.currentUser = null;
  }
}

export const chatEntities = new ChatEntityStore();
