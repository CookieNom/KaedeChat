import { entityKey } from '$lib/chat/refs';
import { isThreadChannel } from '$lib/chat/threads';
import type { Guild, ReadStateStatus } from '$lib/chat/types';

export interface ChannelUnreadPresentation {
  unread: boolean;
  mentionCount: number;
  showUnreadDot: boolean;
}

function isChannelUnread(state: ReadStateStatus | undefined): boolean {
  return state?.unread === true && state.can_read_history !== false;
}

export function channelUnreadPresentation(
  state: ReadStateStatus | undefined
): ChannelUnreadPresentation {
  const unread = isChannelUnread(state);
  const mentionCount = unread ? Math.max(0, state?.mention_count ?? 0) : 0;
  return {
    unread,
    mentionCount,
    showUnreadDot: unread && mentionCount === 0
  };
}

export function guildMentionCount(
  readStates: ReadStateStatus[],
  guild: Pick<Guild, 'id' | 'origin_domain'>
): number {
  return readStates
    .filter(
      (state) =>
        state.guild_id === guild.id &&
        state.guild_domain === guild.origin_domain &&
        isChannelUnread(state)
    )
    .reduce((total, state) => total + state.mention_count, 0);
}

/** Only channels with their own unread indicator contribute to the guild dot. */
export function guildHasUnread(
  readStates: ReadStateStatus[],
  guild: Pick<Guild, 'id' | 'origin_domain' | 'channels'>,
  guildMuted?: boolean
): boolean {
  if (guildMuted || !guild.channels?.length) return false;
  // Read states include forum posts and threads. The open guild may also have threads
  // merged into its channels, but only regular channel rows display unread dots.
  const channelKeys = new Set(
    guild.channels
      .filter((channel) => channel.type !== 4 && !isThreadChannel(channel))
      .map(entityKey)
  );
  return readStates.some(
    (state) =>
      state.guild_id === guild.id &&
      state.guild_domain === guild.origin_domain &&
      isChannelUnread(state) &&
      !(guildMuted ?? state.muted) &&
      channelKeys.has(`${state.channel_id}@${state.channel_domain}`)
  );
}

/**
 * Whether a guild has any unread channels or pending mentions at all (regardless of mute),
 * used to enable/disable the 'Mark Server Read' action.
 */
export function guildHasAnyUnreadOrMention(
  readStates: ReadStateStatus[],
  guild: Pick<Guild, 'id' | 'origin_domain'>
): boolean {
  return readStates.some(
    (state) =>
      state.guild_id === guild.id &&
      state.guild_domain === guild.origin_domain &&
      state.can_read_history !== false &&
      (state.unread || state.mention_count > 0)
  );
}

export function directMessageUnreadCount(readStates: ReadStateStatus[]): number {
  return readStates
    .filter((state) => state.guild_id === null && state.unread)
    .reduce((total, state) => total + Math.max(1, state.mention_count), 0);
}

export function taskbarUnreadCount(readStates: ReadStateStatus[]): number {
  return (
    directMessageUnreadCount(readStates) +
    readStates.reduce(
      (total, state) =>
        total +
        (state.guild_id !== null && isChannelUnread(state) ? Math.max(0, state.mention_count) : 0),
      0
    )
  );
}

export function compactBadgeCount(count: number): string {
  return count > 99 ? '99+' : String(Math.max(0, count));
}
