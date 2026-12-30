import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '$lib/api/client';
import { checkMediaAccess, versionMatches } from './device-cache';
import {
  guildHistoryBoundary,
  initialGuildHistory,
  loadMessageHistory,
  newerMessagePath
} from './message-history';
import type { Message } from './types';

const message = (id: string) => ({ id, origin_domain: 'chat.example' }) as Message;

describe('message history newer boundary', () => {
  it('catches up past the last confirmed row when a local send is still queued or failed', () => {
    const local = [
      { ...message('pending-2'), queued: true },
      { ...message('pending-3'), failed: true }
    ];
    expect(newerMessagePath('5@chat.example', [message('10'), ...local])).toBe(
      '/channels/5%40chat.example/messages?after=10%40chat.example'
    );
    expect(newerMessagePath('5@chat.example', local)).toBe('/channels/5%40chat.example/messages');
  });

  it.each([1, 50])(
    'does not offer newer messages when all %i loaded messages reach the end',
    async (size) => {
      const messages = Array.from({ length: size }, (_, index) => message(String(100 - index)));
      const request = vi.fn().mockResolvedValueOnce(messages).mockResolvedValueOnce([]);

      await expect(
        loadMessageHistory('5@chat.example', '75@chat.example', request)
      ).resolves.toEqual({
        messages,
        hasLater: false
      });
      expect(request.mock.calls).toEqual([
        ['/channels/5%40chat.example/messages?around=75%40chat.example'],
        ['/channels/5%40chat.example/messages?after=100%40chat.example&limit=1']
      ]);
    }
  );

  it('offers pagination when messages exist beyond the loaded window', async () => {
    const messages = [message('100'), message('99')];
    const request = vi
      .fn()
      .mockResolvedValueOnce(messages)
      .mockResolvedValueOnce([message('101')]);

    await expect(loadMessageHistory('5@chat.example', '99@chat.example', request)).resolves.toEqual(
      {
        messages,
        hasLater: true
      }
    );
  });

  it.each([
    { around: null, messages: [message('100')] },
    { around: '99@chat.example', messages: [] }
  ])(
    'skips the boundary check for latest or empty history: $around',
    async ({ around, messages }) => {
      const request = vi.fn().mockResolvedValueOnce(messages);

      await expect(loadMessageHistory('5@chat.example', around, request)).resolves.toEqual({
        messages,
        hasLater: false
      });
      expect(request).toHaveBeenCalledTimes(1);
    }
  );

  it('propagates a failed boundary check instead of claiming history is complete', async () => {
    const request = vi
      .fn()
      .mockResolvedValueOnce([message('100')])
      .mockRejectedValueOnce(new Error('offline'));

    await expect(loadMessageHistory('5@chat.example', '99@chat.example', request)).rejects.toThrow(
      'offline'
    );
  });
});

it('invalidates cached history on a missing replica, edit or detached federated file', () => {
  const version = { ref: '15@peer.example', edited: null, attachments: ['22@files.example'] };
  const row = { edited: null, attachments: ['22@files.example'] };
  expect(versionMatches(version, { [version.ref]: row })).toBe(true);
  expect(versionMatches(version, { '15@home.example': row })).toBe(false);
  expect(
    versionMatches(version, { [version.ref]: { ...row, edited: '2026-09-06T12:00:00Z' } })
  ).toBe(false);
  expect(
    versionMatches(version, { [version.ref]: { ...row, attachments: ['22@peer.example'] } })
  ).toBe(false);
});

it('batches concurrent media checks and grants only exact authorized paths', async () => {
  const paths = Array.from(
    { length: 33 },
    (_, i) => '/media/peer.example/' + (i + 1) + '/original'
  );
  const request = vi.fn().mockImplementation(async (_path, options) => ({
    available: JSON.parse(options.body).slice(0, 1)
  }));
  const results = await Promise.all(
    [paths[0], ...paths].map((path) => checkMediaAccess(path, request))
  );
  expect(request).toHaveBeenCalledTimes(2);
  expect(request.mock.calls.map(([, options]) => JSON.parse(options.body).length)).toEqual([32, 1]);
  expect(results.filter(Boolean)).toHaveLength(3);
  expect(await checkMediaAccess(paths[0], request)).toBe(true);
  expect(request).toHaveBeenCalledTimes(3);
});

describe('remote guild history boundary', () => {
  it('allows retrying a short page with a gap and respects an explicit end', () => {
    const tail = message('12');
    expect(guildHistoryBoundary([tail]).hasEarlier).toBe(false);
    tail.history_page_complete = false;
    expect(guildHistoryBoundary([tail]).hasEarlier).toBe(true);
    tail.history_page_error_code = 'FEDERATED_GUILD_HISTORY_UNAVAILABLE';
    expect(guildHistoryBoundary([message('13'), tail])).toEqual({
      unavailable: true,
      hasEarlier: true
    });
    expect(
      guildHistoryBoundary([{ ...message('1'), history_page_complete: true }], true).hasEarlier
    ).toBe(false);
  });
});

it('retries a busy local history reader once after the advertised delay', async () => {
  vi.useFakeTimers();
  try {
    const busy = new ApiError('FEDERATED_GUILD_HISTORY_UNAVAILABLE', 'Busy', 503, {
      reason: 'local_busy',
      retry_after_ms: 1000
    });
    const request = vi
      .fn()
      .mockRejectedValue(busy)
      .mockRejectedValueOnce(busy)
      .mockResolvedValueOnce([message('10')]);
    const page = initialGuildHistory('5@chat.example', null, request);
    await vi.advanceTimersByTimeAsync(999);
    expect(request).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    await expect(page).resolves.toEqual({ messages: [message('10')], hasLater: false });
    const stillBusy = initialGuildHistory('5@chat.example', null, request);
    await vi.advanceTimersByTimeAsync(2000);
    expect(request).toHaveBeenCalledTimes(4);
    await expect(stillBusy).resolves.toMatchObject({ unavailable: true });
  } finally {
    vi.useRealTimers();
  }
});

it('opens an empty guild replica during an outage but propagates a lost grant', async () => {
  const request = vi
    .fn()
    .mockRejectedValueOnce(new ApiError('FEDERATED_GUILD_HISTORY_UNAVAILABLE', 'Offline', 503))
    .mockRejectedValueOnce(new ApiError('CHANNEL_NOT_FOUND', 'Revoked', 404));
  await expect(initialGuildHistory('5@chat.example', null, request)).resolves.toEqual({
    messages: [],
    hasLater: false,
    unavailable: true
  });
  await expect(initialGuildHistory('5@chat.example', null, request)).rejects.toThrow('Revoked');
});
