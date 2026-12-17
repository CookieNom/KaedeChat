import { expect, it, vi } from 'vitest';
import { mediaBudget, mediaPreferences, MiB } from './media-budget';

it('bounds automatic growth by reclaimable space and the platform ceiling', () => {
  const GiB = 1024 * MiB;
  expect(mediaBudget(true, 99 * GiB, GiB, -1).bytes).toBe(2 * GiB);
  expect(mediaBudget(true, 800 * GiB, 0, -1).bytes).toBe(8 * GiB);
  expect(mediaBudget(false, 9 * GiB, GiB, -1).bytes).toBe(512 * MiB);
  expect(mediaBudget(false, 100 * GiB, 0, -1).bytes).toBe(GiB);
  expect(mediaBudget(false, undefined, 0, -1)).toMatchObject({
    bytes: 128 * MiB,
    speculate: false
  });
});

it('protects space even for fixed limits, with a recovery margin before resuming', () => {
  expect(mediaBudget(true, 9000 * MiB, 0, 8192).speculate).toBe(false);
  expect(mediaBudget(true, 4500 * MiB, 0, 8192).paused).toBe(true);
  expect(mediaBudget(true, 5500 * MiB, 0, 8192, true).paused).toBe(true);
  expect(mediaBudget(true, 6500 * MiB, 0, 8192, true).paused).toBe(false);
  expect(mediaBudget(true, 1900 * MiB, 300 * MiB, 8192).bytes).toBe(0);
  expect(mediaBudget(false, 50 * MiB, 100 * MiB, 1024).bytes).toBe(0);
});

it('keeps existing explicit cache settings including off, with automatic for new installs', () => {
  const getItem = vi
    .fn()
    .mockReturnValueOnce(null)
    .mockReturnValueOnce('{"limit":256,"days":7}')
    .mockReturnValueOnce('{"limit":0,"days":0,"vvc":true}');
  vi.stubGlobal('localStorage', { getItem });
  try {
    expect(mediaPreferences()).toMatchObject({ limit: -1, vvc: false });
    expect(mediaPreferences()).toMatchObject({ limit: 256, days: 7, vvc: false });
    expect(mediaPreferences()).toMatchObject({ limit: 0, vvc: true });
  } finally {
    vi.unstubAllGlobals();
  }
});
