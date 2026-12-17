import { readFile } from 'node:fs/promises';
import { expect, it, vi } from 'vitest';
import { loadWasm, decodePacket, type Decoder } from './video-wasm';

async function loadDecoder() {
  const file = await readFile('src/lib/media/video-decoder.wasm');
  const fetch = vi
    .spyOn(globalThis, 'fetch')
    .mockResolvedValueOnce(new Response(new Uint8Array(file)));
  try {
    return await loadWasm<Decoder>('video-decoder.wasm');
  } finally {
    fetch.mockRestore();
  }
}

// One Annex B frame from libx265, 64x48 neutral gray, Main 10 HLG BT.2020.
// The single-thread build used to fail while creating the tone-mapping LUT.
it('decodes an HDR frame to limited-range I420 without threads or a platform decoder', async () => {
  const decoder = await loadDecoder();
  const config = Uint8Array.of(0, 18, 9, 9, 64, 0, 0, 0, 48, 0, 0, 0);
  expect(decodePacket(decoder, config)).toHaveLength(0);
  const encoded = Buffer.from(
    'AAAAAUABDAH//wIgAAADAJAAAAMAAAMAHpWYCQAAAAFCAQECIAAAAwCQAAADAAADAB6gIIMTZZWa5MrwFqEiQSCAAAADAIAAAAMAhAAAAAFEAcFz0IkAAAFOAZMBEoAAAAEoAa8TgPeRx/490W/fBQZg',
    'base64'
  );
  const packet = new Uint8Array(8 + encoded.length);
  new DataView(packet.buffer).setBigInt64(0, 12345n, true);
  packet.set(encoded, 8);
  let frame = decodePacket(decoder, packet);
  if (!frame.length) frame = decodePacket(decoder, new Uint8Array());
  expect(frame.length).toBe(16 + 64 * 48 * 1.5);
  const header = new DataView(frame.buffer);
  expect(header.getUint32(0, true)).toBe(64);
  expect(header.getUint32(4, true)).toBe(48);
  expect(header.getBigInt64(8, true)).toBe(12345n);
  expect(frame[16]).toBeGreaterThan(40);
  expect(frame[16]).toBeLessThan(225);
  expect(Math.abs(frame[16 + 64 * 48] - 128)).toBeLessThan(4);
  expect(Math.abs(frame.at(-1)! - 128)).toBeLessThan(4);
  // A sink can visit a second GOP after draining the first one.
  expect(decodePacket(decoder, new Uint8Array())).toHaveLength(0);
  let replay = decodePacket(decoder, packet);
  if (!replay.length) replay = decodePacket(decoder, new Uint8Array());
  expect(replay).toEqual(frame);
  expect(decoder.reserve_packet((16 << 20) + 1)).toBe(0);
});

it('decodes an H.266 Main 10 frame with the bundled software decoder', async () => {
  const decoder = await loadDecoder();
  const config = Uint8Array.of(25, 1, 1, 1, 128, 0, 0, 0, 128, 0, 0, 0);
  expect(decodePacket(decoder, config)).toHaveLength(0);
  // One solid red 128x128 Annex B access unit generated with libvvenc.
  const encoded = Buffer.from(
    'AAAAAQChiAAAAAEAeQCrAhCAAACAQICBGoAc3/6whNlYwQIJwAygxYQhgxEIGSINSHo9WpLySakskRaiLxEmoiRSREmSIk1GWSELUIXhC9WpLyXqGUGLEAxYgIEIEBAqECAgaQgQECxAgIEQQECyCAgSEBBkCBEIECyECBIgQaCBJBBwgyBFoQSQhxDQlyOVDMEZxQAAAwABAAADABkYgAAAAAEAgQAAIEBAiJB9BAAAAQA5xADA6l7ykf//5zPs+v/9S/9f/nQZdKEiu/64',
    'base64'
  );
  const packet = new Uint8Array(8 + encoded.length);
  packet.set(encoded, 8);
  let frame = decodePacket(decoder, packet);
  if (!frame.length) frame = decodePacket(decoder, new Uint8Array());
  const area = 128 * 128;
  expect(frame.length).toBe(16 + area * 1.5);
  expect(frame[16 + area * 1.25]).toBeGreaterThan(220);
});

it('drains multiple MP3 frames in one packet and keeps their sample timestamps', async () => {
  const decoder = await loadDecoder();
  const config = new Uint8Array(12);
  config[0] = 18;
  const header = new DataView(config.buffer);
  header.setUint32(4, 48000, true);
  header.setUint32(8, 1, true);
  decodePacket(decoder, config);
  // Three 32 kbps, 48 kHz mono frames with empty bit reservoirs (silence).
  const packet = new Uint8Array(8 + 3 * 96);
  for (let i = 0; i < 3; i++) packet.set([0xff, 0xfb, 0x14, 0xc4], 8 + i * 96);
  for (const pts of [0n, 24000n, 48000n]) {
    const frame = decodePacket(decoder, pts ? Uint8Array.of(0) : packet);
    expect(frame.byteLength).toBe(16 + 1152 * 4);
    expect(new DataView(frame.buffer).getBigInt64(8, true)).toBe(pts);
  }
  expect(decodePacket(decoder, Uint8Array.of(0))).toHaveLength(0);
});
