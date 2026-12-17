import { isNativeDesktop, nativeInvoke } from '$lib/platform/native';

const utf8 = new TextEncoder();
export type CacheHeader = { id: string; root?: CryptoKey };
export type CacheKeys = {
  index: CryptoKey;
  messages: CryptoKey;
  attachments: CryptoKey;
  prepared: CryptoKey;
  digest: CryptoKey;
};

async function importSeed(seed: Uint8Array<ArrayBuffer>) {
  try {
    if (seed.length !== 32) throw new Error('Invalid cache key');
    return await crypto.subtle.importKey('raw', seed, 'HKDF', false, ['deriveKey']);
  } finally {
    seed.fill(0);
  }
}

export async function newCacheHeader(): Promise<CacheHeader> {
  const id = crypto.randomUUID();
  if (isNativeDesktop()) return { id };
  return { id, root: await importSeed(crypto.getRandomValues(new Uint8Array(32))) };
}

// Only the web client persists a non-exportable CryptoKey. Desktop receives
// a per-generation seed, never the vault secret or hardware wrapping key.
export async function cacheKeys(owner: string, header: CacheHeader): Promise<CacheKeys> {
  const native = isNativeDesktop();
  if (native === !!header.root) throw new Error('Cache storage changed');
  const root = native
    ? await importSeed(
        new Uint8Array(
          await nativeInvoke<ArrayBuffer>('native_cache_seed', {
            generation: header.id
          })
        )
      )
    : header.root!;
  const salt = utf8.encode(header.id);
  const derive = (purpose: keyof CacheKeys) =>
    crypto.subtle.deriveKey(
      {
        name: 'HKDF',
        hash: 'SHA-256',
        salt,
        info: utf8.encode(JSON.stringify(['kaede-cache-v2', owner, purpose]))
      },
      root,
      purpose === 'digest'
        ? { name: 'HMAC', hash: 'SHA-256', length: 256 }
        : { name: 'AES-GCM', length: 256 },
      false,
      purpose === 'digest' ? ['sign'] : ['encrypt', 'decrypt']
    );
  const [index, messages, attachments, prepared, digest] = await Promise.all([
    derive('index'),
    derive('messages'),
    derive('attachments'),
    derive('prepared'),
    derive('digest')
  ]);
  return { index, messages, attachments, prepared, digest };
}
