import { describe, expect, it, vi } from 'vitest';
import { completeScannedMediaResource } from './scanned';

describe('federated scanned media lifecycle', () => {
  it('retrying the supplied commit callback', async () => {
    const commit = vi
      .fn<() => Promise<Record<string, unknown>>>()
      .mockResolvedValueOnce({
        status: 'processing',
        attachment: { id: '7', origin_domain: 'remote.example', scan_status: 'pending' }
      })
      .mockResolvedValueOnce({
        status: 'processing',
        attachment: { id: '7', origin_domain: 'remote.example', scan_status: 'pending' }
      })
      .mockResolvedValueOnce({ application_ref: '9@remote.example', name: 'ready' });

    const onAttempt = vi.fn();
    const result = await completeScannedMediaResource(
      commit,
      (value): value is Record<string, unknown> & { application_ref: string } =>
        typeof value.application_ref === 'string',
      { delayMs: 0, maxAttempts: 10, onAttempt }
    );

    expect(result.application_ref).toBe('9@remote.example');
    expect(commit).toHaveBeenCalledTimes(3);
    expect(onAttempt.mock.calls).toEqual([
      [1, 10],
      [2, 10],
      [3, 10]
    ]);
  });

  it('fails closed on a nested terminal scan response', async () => {
    await expect(
      completeScannedMediaResource(
        async () => ({ attachment: { scan_status: 'infected' } }),
        (value): value is { attachment: { scan_status: string }; complete: true } =>
          'complete' in value && value.complete === true,
        { delayMs: 0 }
      )
    ).rejects.toThrow(/did not pass/u);
  });
});
