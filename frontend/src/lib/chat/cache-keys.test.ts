import { afterEach, expect, it, vi } from 'vitest';
import { cacheKeys, newCacheHeader } from './cache-keys';

afterEach(() => vi.unstubAllGlobals());

it('keeps web keys non-exportable and separates accounts, media and messages', async () => {
  const header = await newCacheHeader();
  expect(header.root?.extractable).toBe(false);
  const first = await cacheKeys('alice', header);
  const restored = await cacheKeys('alice', structuredClone(header));
  const other = await cacheKeys('bob', header);
  const params = { name: 'AES-GCM', iv: crypto.getRandomValues(new Uint8Array(12)) };
  const ciphertext = await crypto.subtle.encrypt(params, first.messages, Uint8Array.of(42));
  expect(
    new Uint8Array(await crypto.subtle.decrypt(params, restored.messages, ciphertext))
  ).toEqual(Uint8Array.of(42));
  for (const key of [other.messages, first.attachments, first.prepared, first.index]) {
    expect(key.extractable).toBe(false);
    await expect(crypto.subtle.decrypt(params, key, ciphertext)).rejects.toThrow();
  }
});

it('never puts a desktop seed in the cache header or falls back when the vault is locked', async () => {
  const invoke = vi
    .fn()
    .mockRejectedValueOnce(new Error('locked'))
    .mockResolvedValueOnce(new Uint8Array(32).fill(7).buffer);
  vi.stubGlobal('window', { __TAURI__: { core: { invoke } } });
  const header = await newCacheHeader();
  expect(Object.keys(header)).toEqual(['id']);
  await expect(cacheKeys('alice', header)).rejects.toThrow('locked');
  const keys = await cacheKeys('alice', header);
  expect(keys.attachments.extractable).toBe(false);
  expect(invoke).toHaveBeenCalledWith('native_cache_seed', { generation: header.id });
  expect(Object.keys(header)).toEqual(['id']);
});
