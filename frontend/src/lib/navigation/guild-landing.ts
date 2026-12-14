import { resolve } from '$app/paths';
import { firstNavigableChannel } from '$lib/chat/channels';
import { entityRef, type FederatedIdentity } from '$lib/chat/refs';
import { isThreadChannel } from '$lib/chat/threads';
import type { Channel, Guild } from '$lib/chat/types';
import { guildChannelPath } from './routes';

function channelKey(account: string, guild: FederatedIdentity): string {
  return `kaede.last-guild-channel:${account}:${entityRef(guild)}`;
}

export function rememberGuildChannel(account: string, guild: FederatedIdentity, channel: Channel) {
  if (channel.type === 4 || isThreadChannel(channel)) return;
  try {
    localStorage.setItem(channelKey(account, guild), entityRef(channel));
  } catch {
    // Navigation still works when browser storage is unavailable.
  }
}

export function guildLandingPath(
  guild: Pick<Guild, 'id' | 'origin_domain' | 'channels'>,
  account: string | null
): string {
  let saved: string | null = null;
  if (account) {
    try {
      saved = localStorage.getItem(channelKey(account, guild));
    } catch {
      // Use the default channel.
    }
  }
  const channel =
    guild.channels?.find(
      (item) => entityRef(item) === saved && item.type !== 4 && !isThreadChannel(item)
    ) ?? firstNavigableChannel(guild.channels);
  return channel ? guildChannelPath(guild, channel) : resolve('home');
}
