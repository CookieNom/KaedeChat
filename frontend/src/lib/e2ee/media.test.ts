import { webcrypto } from 'node:crypto';
import { beforeAll, describe, expect, it, vi } from 'vitest';

import * as cache from '$lib/chat/device-cache';
import {
  decryptEncryptedAttachment,
  decryptFile,
  downloadEncryptedFile,
  encryptFile,
  encryptedManifestDigest
} from './media';
import { fromBase64url } from './encoding';
import fileVector from '../../../static/protocol/kaede-file-v1.json';

beforeAll(() => {
  Object.defineProperty(globalThis, 'crypto', { value: webcrypto, configurable: true });
});

describe('encrypted attachments', () => {
  it('saves decrypted desktop attachments through the native Save As dialog', async () => {
    const invoke = vi
      .fn()
      .mockResolvedValueOnce(fromBase64url(fileVector.ciphertext_base64url))
      .mockResolvedValueOnce(undefined);
    vi.stubGlobal('window', { __TAURI__: { core: { invoke } } });
    try {
      await downloadEncryptedFile({
        ...(fileVector.manifest as Parameters<typeof downloadEncryptedFile>[0]),
        attachment_id: '60',
        attachment_domain: 'chat.example'
      });
      const call = invoke.mock.calls[1] as [string, Uint8Array];
      expect(call[0]).toBe('native_save_attachment');
      const length = new DataView(call[1].buffer).getUint32(0, true);
      expect(new TextDecoder().decode(call[1].slice(4, 4 + length))).toBe(
        fileVector.manifest.filename
      );
      expect(call[1].slice(4 + length)).toEqual(fromBase64url(fileVector.plaintext_base64url));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('saves only verified ciphertext and can retry a corrupt download', async () => {
    const saved = vi.fn();
    const file = fromBase64url(fileVector.ciphertext_base64url);
    const corrupt = file.slice();
    corrupt[corrupt.length - 1] ^= 1;
    const manifest = {
      ...(fileVector.manifest as Parameters<typeof decryptEncryptedAttachment>[0]),
      attachment_id: '62',
      attachment_domain: 'chat.example'
    };
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(new Response(corrupt))
      .mockResolvedValueOnce(new Response(file));
    const spy = vi.spyOn(cache, 'mediaCache').mockReturnValue({
      read: async () => undefined,
      key: () => 'fixture',
      save: saved
    } as unknown as NonNullable<ReturnType<typeof cache.mediaCache>>);
    vi.stubGlobal('fetch', fetcher);
    try {
      await expect(decryptEncryptedAttachment(manifest)).rejects.toThrow('modified');
      expect(saved).not.toHaveBeenCalled();
      const plaintext = await decryptEncryptedAttachment(manifest);
      expect(new Uint8Array(await plaintext.arrayBuffer())).toEqual(
        fromBase64url(fileVector.plaintext_base64url)
      );
      expect(new Uint8Array(saved.mock.calls[0][0])).toEqual(file);
    } finally {
      spy.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it('round trips a multi-chunk file without exposing its metadata in ciphertext', async () => {
    const contents = new Uint8Array(180_000);
    for (let offset = 0; offset < contents.length; offset += 65_536)
      webcrypto.getRandomValues(
        contents.subarray(offset, Math.min(contents.length, offset + 65_536))
      );
    contents.set([
      137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13, 73, 72, 68, 82, 0, 0, 0, 1, 0, 0, 0, 1, 8, 2, 0,
      0, 0, 144, 119, 83, 222
    ]);
    const idatOffset = 33;
    const imageDataLength = contents.length - idatOffset - 24;
    const view = new DataView(contents.buffer);
    view.setUint32(idatOffset, imageDataLength);
    contents.set([73, 68, 65, 84], idatOffset + 4);
    const end = idatOffset + 12 + imageDataLength;
    contents.set([0, 0, 0, 0, 73, 69, 78, 68, 174, 66, 96, 130], end);
    const file = Object.assign(new Blob([contents], { type: 'image/png' }), {
      name: 'private-photo.png'
    });
    const { ciphertext, manifest } = await encryptFile(file, 64 * 1024);

    expect(await ciphertext.text()).not.toContain('private-photo.png');
    expect(await ciphertext.text()).not.toContain('image/png');
    const restored = new Uint8Array(await (await decryptFile(ciphertext, manifest)).arrayBuffer());
    expect(restored).toEqual(contents);
    expect(manifest.plaintext_sha256).toMatch(/^[A-Za-z0-9_-]{43}$/u);
  });

  it('decrypts the shared cross-client vector and verifies its plaintext commitment', async () => {
    const ciphertext = new Blob([fromBase64url(fileVector.ciphertext_base64url)], {
      type: 'application/octet-stream'
    });
    const restored = new Uint8Array(
      await (
        await decryptFile(ciphertext, fileVector.manifest as Parameters<typeof decryptFile>[1])
      ).arrayBuffer()
    );
    expect(restored).toEqual(fromBase64url(fileVector.plaintext_base64url));
    await expect(
      decryptFile(ciphertext, {
        ...(fileVector.manifest as Parameters<typeof decryptFile>[1]),
        plaintext_sha256: 'A'.repeat(43)
      })
    ).rejects.toThrow(/plaintext/u);
  });

  it('rejects tampering, truncation, and unauthenticated manifest changes', async () => {
    const file = Object.assign(new Blob([new Uint8Array(90_000).fill(7)], { type: 'text/plain' }), {
      name: 'proof.txt'
    });
    const { ciphertext, manifest } = await encryptFile(file, 64 * 1024);
    const changed = new Uint8Array(await ciphertext.arrayBuffer());
    changed[changed.length - 1] ^= 1;
    await expect(
      decryptFile(new Blob([changed], { type: 'application/octet-stream' }), manifest)
    ).rejects.toThrow('modified');
    await expect(decryptFile(ciphertext.slice(0, -1), manifest)).rejects.toThrow('size');
    await expect(decryptFile(ciphertext, { ...manifest, plaintext_size: 1 })).rejects.toThrow(
      'header'
    );
    // Filename is bound by the MLS-authenticated manifest digest, not the binary file header.
    expect(await encryptedManifestDigest([{ ...manifest, filename: 'changed.txt' }])).not.toBe(
      await encryptedManifestDigest([manifest])
    );
  });

  it('binds attachment ordering and keys into the MLS envelope digest', async () => {
    const first = (
      await encryptFile(
        Object.assign(new Blob(['one'], { type: 'text/plain' }), { name: 'one.txt' })
      )
    ).manifest;
    const second = (
      await encryptFile(
        Object.assign(new Blob(['two'], { type: 'text/plain' }), { name: 'two.txt' })
      )
    ).manifest;
    expect(await encryptedManifestDigest([first, second])).not.toBe(
      await encryptedManifestDigest([second, first])
    );
    expect(await encryptedManifestDigest([first])).not.toBe(
      await encryptedManifestDigest([{ ...first, key: second.key }])
    );
  });

  it('clears the generated raw file key when key import fails', async () => {
    let imported: Uint8Array | null = null;
    const failingCrypto = {
      getRandomValues: webcrypto.getRandomValues.bind(webcrypto),
      subtle: {
        importKey: async (
          _format: string,
          keyData: ArrayBuffer | ArrayBufferView
        ): Promise<CryptoKey> => {
          imported = keyData as Uint8Array;
          throw new Error('import failed');
        }
      }
    };
    Object.defineProperty(globalThis, 'crypto', { value: failingCrypto, configurable: true });
    try {
      const file = Object.assign(new Blob(['secret'], { type: 'text/plain' }), {
        name: 'secret.txt'
      });
      await expect(encryptFile(file)).rejects.toThrow('import failed');
      expect(imported).not.toBeNull();
      expect([...imported!]).toEqual(new Array(32).fill(0));
    } finally {
      Object.defineProperty(globalThis, 'crypto', { value: webcrypto, configurable: true });
    }
  });
});
