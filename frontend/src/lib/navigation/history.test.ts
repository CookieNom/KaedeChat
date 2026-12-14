import { describe, expect, it, vi } from 'vitest';
import { guildLandingPath, rememberGuildChannel } from './guild-landing';
import type { Channel } from '$lib/chat/types';
import { lastVisitedChannel, readNavigationHistory, recordNavigation } from './history';

function storage() {
  const values = new Map<string, string>();
  return {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value)
  };
}

describe('channel navigation persistence', () => {
  it('deduplicates recent routes and rejects unrelated paths', () => {
    const target = storage();
    recordNavigation(target, '/g/1/2');
    recordNavigation(target, '/settings');
    recordNavigation(target, '/home/3');
    recordNavigation(target, '/g/1/2');
    expect(readNavigationHistory(target)).toEqual(['/home/3', '/g/1/2']);
    expect(lastVisitedChannel(target)).toBe('/g/1/2');
  });

  it('restores the last available channel independently for each guild and account', () => {
    vi.stubGlobal('localStorage', storage());
    try {
      const first = { id: '2', origin_domain: 'chat.example', type: 0, position: 0 } as Channel;
      const second = { ...first, id: '3', position: 1 };
      const guild = { id: '1', origin_domain: 'chat.example', channels: [first, second] };
      const other = { ...guild, id: '4' };
      const account = '5@chat.example';
      rememberGuildChannel(account, guild, first);
      rememberGuildChannel(account, guild, second);
      rememberGuildChannel(account, other, first);
      expect(guildLandingPath(guild, account)).toBe('/g/1%40chat.example/3%40chat.example');
      expect(guildLandingPath(guild, '6@chat.example')).toBe(
        '/g/1%40chat.example/2%40chat.example'
      );
      expect(guildLandingPath({ ...guild, channels: [first] }, account)).toBe(
        '/g/1%40chat.example/2%40chat.example'
      );
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
