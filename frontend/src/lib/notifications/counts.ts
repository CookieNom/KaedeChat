import type { Guild, ReadStateStatus } from '$lib/chat/types';

export interface ChannelUnreadPresentation {
  unread: boolean;
  mentionCount: number;
  showUnreadDot: boolean;
}

export function channelUnreadPresentation(
  state: ReadStateStatus | undefined
): ChannelUnreadPresentation {
  const unread = state?.unread === true;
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
        state.guild_id === guild.id && state.guild_domain === guild.origin_domain && state.unread
    )
    .reduce((total, state) => total + state.mention_count, 0);
}

/**
 * Whether a guild should display the white left-edge unread pill on the guild rail.
 * Per Discord UX: shown when the guild has any unread channel and is NOT muted
 * (even when notification level is 'none'); hidden completely when muted.
 */
export function guildHasUnread(
  readStates: ReadStateStatus[],
  guild: Pick<Guild, 'id' | 'origin_domain'>,
  guildMuted?: boolean
): boolean {
  if (guildMuted === true) return false;
  return readStates.some(
    (state) =>
      state.guild_id === guild.id &&
      state.guild_domain === guild.origin_domain &&
      state.unread &&
      (guildMuted === false ? true : state.muted !== true)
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
        total + (state.guild_id !== null && state.unread ? Math.max(0, state.mention_count) : 0),
      0
    )
  );
}

export function compactBadgeCount(count: number): string {
  return count > 99 ? '99+' : String(Math.max(0, count));
}
