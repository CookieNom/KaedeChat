import { afterEach, expect, it, vi } from 'vitest';
import { VoiceRecovery, VoiceResume } from './recovery';

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('coalesces disconnects, backs off and caps repeated short-lived connections', () => {
  vi.useFakeTimers();
  const recovery = new VoiceRecovery();
  const reconnect = vi.fn();
  for (const delay of [1000, 2000, 4000]) {
    expect(recovery.schedule(reconnect)).toBe(true);
    recovery.schedule(reconnect);
    vi.advanceTimersByTime(delay - 1);
    expect(reconnect).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(reconnect).toHaveBeenCalledOnce();
    reconnect.mockClear();
  }
  expect(recovery.schedule(reconnect)).toBe(false);
  vi.advanceTimersByTime(61_000);
  expect(recovery.schedule(reconnect, 5000)).toBe(true);
  vi.advanceTimersByTime(4000);
  recovery.cancel();
  vi.runAllTimers();
  expect(reconnect).not.toHaveBeenCalled();
});

it('keeps an active browser tab separate and reclaims only a matching abandoned call', async () => {
  const data = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    setItem: (key: string, value: string) => data.set(key, value),
    getItem: (key: string) => data.get(key),
    removeItem: (key: string) => data.delete(key)
  });
  let busy = true;
  vi.stubGlobal('navigator', {
    locks: {
      request: (_name: string, options: unknown, callback?: (lock: object | null) => unknown) =>
        callback ? Promise.resolve(callback(busy ? null : {})) : (options as () => Promise<void>)()
    }
  });
  const first = new VoiceResume();
  const next = new VoiceResume();
  const id = 'a'.repeat(43);
  first.remember('account/call', id);
  expect(await first.previous('account/call')).toBe(id);
  expect(await next.previous('account/call')).toBeUndefined();
  busy = false;
  expect(await next.previous('different/call')).toBeUndefined();
  expect(await next.previous('account/call')).toBe(id);
  next.remember('account/call', 'b'.repeat(43));
  first.clear();
  expect(await new VoiceResume().previous('account/call')).toBe('b'.repeat(43));
  next.clear();
  expect(data.size).toBe(0);
});
