import { describe, expect, it } from 'vitest';

import {
  detectImageFileContentType,
  scrubImageMetadata,
  scrubImageMetadataBytes
} from './privacy-metadata';

const encoder = new TextEncoder();
const decoder = new TextDecoder();

function jpegWithPrivateExif(): Uint8Array {
  const privateText = encoder.encode('GPS:51.5007,-0.1246;Owner:Alice');
  const exif = new Uint8Array(6 + 26 + privateText.length);
  exif.set([69, 120, 105, 102, 0, 0, 73, 73, 42, 0, 8, 0, 0, 0, 1, 0]);
  const view = new DataView(exif.buffer);
  view.setUint16(16, 0x0112, true);
  view.setUint16(18, 3, true);
  view.setUint32(20, 1, true);
  view.setUint16(24, 6, true);
  exif.set(privateText, 32);
  const length = exif.length + 2;
  return Uint8Array.from([
    0xff,
    0xd8,
    0xff,
    0xe1,
    length >> 8,
    length & 0xff,
    ...exif,
    0xff,
    0xda,
    0,
    2,
    11,
    22,
    33,
    0xff,
    0xd9
  ]);
}

function pngChunk(type: string, data: Uint8Array): Uint8Array {
  const out = new Uint8Array(12 + data.length);
  const view = new DataView(out.buffer);
  view.setUint32(0, data.length);
  out.set(encoder.encode(type), 4);
  out.set(data, 8);
  return out;
}

function webpChunk(type: string, data: Uint8Array, pad = true): Uint8Array {
  const padding = pad && (data.length & 1) === 1 ? 1 : 0;
  const out = new Uint8Array(8 + data.length + padding);
  const view = new DataView(out.buffer);
  out.set(encoder.encode(type), 0);
  view.setUint32(4, data.length, true);
  out.set(data, 8);
  return out;
}

function concatBytes(...parts: Uint8Array[]): Uint8Array {
  const total = parts.reduce((sum, part) => sum + part.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.length;
  }
  return out;
}

describe('image privacy metadata', () => {
  it('preserves JPEG scan bytes, size, and orientation while clearing private EXIF', () => {
    const source = jpegWithPrivateExif();
    const result = scrubImageMetadataBytes(source, 'image/jpeg');

    expect(result).toHaveLength(source.length);
    expect(result.slice(-6)).toEqual(source.slice(-6));
    expect(decoder.decode(result)).not.toContain('Alice');
    expect(new DataView(result.buffer).getUint16(30, true)).toBe(6);
    expect(decoder.decode(result)).not.toContain('51.5007');
    expect(decoder.decode(result)).not.toContain('-0.1246');
  });

  it('scrubs JPEG APP11/MPF/JFIF-thumbnail, inter-scan COM, and trailing EOI payloads while keeping ICC', () => {
    const segment = (marker: number, payload: Uint8Array) =>
      Uint8Array.from([
        0xff,
        marker,
        (payload.length + 2) >> 8,
        (payload.length + 2) & 0xff,
        ...payload
      ]);
    const jfifWithThumb = concatBytes(
      encoder.encode('JFIF\0'),
      Uint8Array.from([1, 1, 0, 0, 1, 0, 1, 1, 1]),
      encoder.encode('THM')
    );
    const icc = concatBytes(
      encoder.encode('ICC_PROFILE\0'),
      Uint8Array.from([1, 1]),
      encoder.encode('DisplayP3')
    );
    const mpf = concatBytes(encoder.encode('MPF\0'), encoder.encode('SECOND_IMAGE'));
    const c2pa = encoder.encode('C2PA_CREDENTIAL_ALICE');
    const interScanCom = encoder.encode('INTERSCAN_SECRET');
    const motionTrailer = encoder.encode('ftypmp42MOTION_VIDEO');

    const source = concatBytes(
      Uint8Array.from([0xff, 0xd8]),
      segment(0xe0, jfifWithThumb),
      segment(0xe2, icc),
      segment(0xe2, mpf),
      segment(0xeb, c2pa),
      Uint8Array.from([0xff, 0xda, 0, 2, 0xaa, 0xff, 0x00, 0xbb, 0xff, 0xd0, 0xcc]),
      segment(0xfe, interScanCom),
      Uint8Array.from([0xff, 0xda, 0, 2, 0xdd, 0xee, 0xff, 0xd9]),
      motionTrailer
    );

    const result = scrubImageMetadataBytes(source, 'image/jpeg');
    const decoded = decoder.decode(result);

    expect(result).toHaveLength(source.length);
    expect(decoded).toContain('DisplayP3');
    expect(decoded).not.toContain('THM');
    expect(decoded).not.toContain('SECOND_IMAGE');
    expect(decoded).not.toContain('C2PA_CREDENTIAL_ALICE');
    expect(decoded).not.toContain('INTERSCAN_SECRET');
    expect(decoded).not.toContain('MOTION_VIDEO');
    expect(Array.from(result.slice(-motionTrailer.length))).toEqual(
      new Array(motionTrailer.length).fill(0)
    );
  });

  it('rejects JPEG truncated on trailing 0xFF padding without throwing RangeError', () => {
    const truncated = Uint8Array.from([0xff, 0xd8, 0xff, 0xff]);
    expect(() => scrubImageMetadataBytes(truncated, 'image/jpeg')).toThrow(
      'The selected image format could not be prepared safely.'
    );
  });

  it('scrubs non-allowlisted PNG chunks, invalid eXIf, and trailing bytes after IEND', () => {
    const pngSig = Uint8Array.from([137, 80, 78, 71, 13, 10, 26, 10]);
    const ihdr = pngChunk('IHDR', new Uint8Array(13));
    const actl = pngChunk('acTL', Uint8Array.from([0, 0, 0, 2, 0, 0, 0, 0]));
    const cabx = pngChunk('caBX', encoder.encode('C2PA_PNG_SECRET'));
    const tinyExif = pngChunk('eXIf', encoder.encode('BAD'));
    const privPreview = pngChunk('prVW', encoder.encode('THUMB_SECRET'));
    const idat = pngChunk('IDAT', Uint8Array.from([1, 2, 3, 4]));
    const iend = pngChunk('IEND', new Uint8Array(0));
    const acropalypse = encoder.encode('CROPPED_PRIVATE_PIXELS');

    const source = concatBytes(
      pngSig,
      ihdr,
      actl,
      cabx,
      tinyExif,
      privPreview,
      idat,
      iend,
      acropalypse
    );
    const result = scrubImageMetadataBytes(source, 'image/png');
    const decoded = decoder.decode(result);

    expect(result).toHaveLength(source.length);
    expect(decoded).toContain('acTL');
    expect(decoded).not.toContain('caBX');
    expect(decoded).not.toContain('eXIf');
    expect(decoded).not.toContain('prVW');
    expect(decoded).not.toContain('C2PA_PNG_SECRET');
    expect(decoded).not.toContain('THUMB_SECRET');
    expect(decoded).not.toContain('CROPPED_PRIVATE_PIXELS');
    expect(Array.from(result.slice(-acropalypse.length))).toEqual(
      new Array(acropalypse.length).fill(0)
    );
  });

  it('rejects PNG files with unknown critical chunks', () => {
    const source = concatBytes(
      Uint8Array.from([137, 80, 78, 71, 13, 10, 26, 10]),
      pngChunk('IHDR', new Uint8Array(13)),
      pngChunk('ABCD', Uint8Array.from([1, 2])),
      pngChunk('IDAT', Uint8Array.from([1])),
      pngChunk('IEND', new Uint8Array(0))
    );
    expect(() => scrubImageMetadataBytes(source, 'image/png')).toThrow(
      'The selected image format could not be prepared safely.'
    );
  });

  it('scrubs WebP C2PA/XMP/ANMF nested metadata and trailing bytes while tolerating odd final chunk', () => {
    const vp8xPayload = new Uint8Array(10);
    vp8xPayload[0] = 0x0e; // ANIM + EXIF + XMP
    const anmfHeader = new Uint8Array(16);
    const anmfPayload = concatBytes(
      anmfHeader,
      webpChunk('SMGL', encoder.encode('NESTED_SECRET')),
      webpChunk('VP8 ', Uint8Array.from([1, 2, 3]), false)
    );
    const body = concatBytes(
      encoder.encode('WEBP'),
      webpChunk('VP8X', vp8xPayload),
      webpChunk('C2PA', encoder.encode('WEBP_C2PA_SECRET')),
      webpChunk('XMP ', encoder.encode('WEBP_XMP_SECRET')),
      webpChunk('ANMF', anmfPayload, false)
    );
    const header = new Uint8Array(8);
    header.set(encoder.encode('RIFF'), 0);
    new DataView(header.buffer).setUint32(4, body.length, true);
    const trailing = encoder.encode('WEBP_TRAILING_LEAK');
    const source = concatBytes(header, body, trailing);

    const result = scrubImageMetadataBytes(source, 'image/webp');
    const decoded = decoder.decode(result);

    expect(result).toHaveLength(source.length);
    expect(result[20] & 0x0c).toBe(0);
    expect(decoded).not.toContain('NESTED_SECRET');
    expect(decoded).not.toContain('WEBP_C2PA_SECRET');
    expect(decoded).not.toContain('WEBP_XMP_SECRET');
    expect(decoded).not.toContain('WEBP_TRAILING_LEAK');
    expect(Array.from(result.slice(-trailing.length))).toEqual(new Array(trailing.length).fill(0));
  });

  it('does not touch non-image uploads', () => {
    const source = Uint8Array.from([1, 2, 3]);
    expect(scrubImageMetadataBytes(source, 'application/octet-stream')).toEqual(source);
  });

  it('scrubs images detected from bytes when the picker has no MIME type', () => {
    const source = jpegWithPrivateExif();
    const result = scrubImageMetadataBytes(source, 'application/octet-stream');

    expect(decoder.decode(result)).not.toContain('Alice');
    expect(new DataView(result.buffer).getUint16(30, true)).toBe(6);
  });

  it('scrubs GIF comments, XMP magic trailers, unknown app extensions, and trailing bytes', () => {
    const xmpMagicTrailer = new Uint8Array(258);
    xmpMagicTrailer[0] = 0x01;
    for (let i = 1; i <= 255; i++) xmpMagicTrailer[i] = 256 - i;
    xmpMagicTrailer[256] = 0x00;
    xmpMagicTrailer[257] = 0x00;

    const gif = Uint8Array.from([
      ...encoder.encode('GIF89a'),
      1,
      0,
      1,
      0,
      0x00,
      0,
      0,
      0x21,
      0xff,
      11,
      ...encoder.encode('NETSCAPE2.0'),
      3,
      1,
      0,
      0,
      6,
      ...encoder.encode('SMUGGL'),
      0x00,
      0x21,
      0xff,
      11,
      ...encoder.encode('XMP DataXMP'),
      ...encoder.encode('<?xpacket?><Owner>Alice</Owner>'),
      ...xmpMagicTrailer,
      0x21,
      0xff,
      11,
      ...encoder.encode('CUSTOMAPP01'),
      5,
      ...encoder.encode('TRACK'),
      0x00,
      0x21,
      0xfe,
      0x00,
      0x21,
      0xfe,
      5,
      ...encoder.encode('Alice'),
      0x00,
      0x2c,
      0,
      0,
      0,
      0,
      1,
      0,
      1,
      0,
      0,
      2,
      2,
      0x4c,
      0x01,
      0x00,
      0x3b,
      ...encoder.encode('SECRET'),
      0x00,
      0x00
    ]);

    const result = scrubImageMetadataBytes(gif, 'image/gif');
    const decoded = decoder.decode(result);

    expect(result).toHaveLength(gif.length);
    expect(decoded).toContain('NETSCAPE2.0');
    expect(decoded).not.toContain('SMUGGL');
    expect(decoded).not.toContain('XMP DataXMP');
    expect(decoded).not.toContain('xpacket');
    expect(decoded).not.toContain('CUSTOMAPP01');
    expect(decoded).not.toContain('TRACK');
    expect(decoded).not.toContain('Alice');
    expect(decoded).not.toContain('SECRET');
    expect(Array.from(result.slice(-8))).toEqual([0, 0, 0, 0, 0, 0, 0, 0]);
    // Ensure canonical zero-filled sub-blocks remain idempotent on a second scrub pass.
    expect(scrubImageMetadataBytes(result, 'image/gif')).toEqual(result);
  });

  it('accepts GIFs without a trailing 0x3b byte', () => {
    const gif = Uint8Array.from([
      ...encoder.encode('GIF89a'),
      1,
      0,
      1,
      0,
      0x00,
      0,
      0,
      0x2c,
      0,
      0,
      0,
      0,
      1,
      0,
      1,
      0,
      0,
      2,
      2,
      0x4c,
      0x01,
      0x00
    ]);

    expect(scrubImageMetadataBytes(gif, 'image/gif')).toEqual(gif);
  });

  it('uses detected magic bytes when the claimed image MIME type disagrees', async () => {
    const source = jpegWithPrivateExif();
    const result = scrubImageMetadataBytes(source, 'image/gif');

    expect(decoder.decode(result)).not.toContain('Alice');
    const misnamed = new File([source.buffer as ArrayBuffer], 'reaction.gif', {
      type: 'image/gif'
    });
    expect(await detectImageFileContentType(misnamed)).toBe('image/jpeg');
  });

  it('rejects animated GIFs longer than 30 seconds with a clear message', () => {
    const frame = [
      0x21,
      0xf9,
      4,
      0,
      0x08,
      0x04,
      0,
      0, // 1032 cs = 10.32 seconds per frame
      0x2c,
      0,
      0,
      0,
      0,
      1,
      0,
      1,
      0,
      0,
      2,
      2,
      0x4c,
      0x01,
      0x00
    ];
    const gif = Uint8Array.from([
      ...encoder.encode('GIF89a'),
      1,
      0,
      1,
      0,
      0x00,
      0,
      0,
      ...frame,
      ...frame,
      ...frame,
      0x3b
    ]);

    expect(() => scrubImageMetadataBytes(gif, 'image/gif')).toThrow(
      'Animated images can be at most 30 seconds long.'
    );
  });
});

it('separates ISO images from phone videos despite incorrect extensions', async () => {
  for (const [brands, expected] of [
    ['mif1    heic', 'image/heic'],
    ['mif1    avif', 'image/avif'],
    ['hevx    msf1', 'image/heif'],
    ['qt      qt  ', 'video/quicktime'],
    ['isom    hevc', 'video/mp4'],
    ['3gp6    isom', 'video/3gpp']
  ]) {
    const file = new File([new Uint8Array([0, 0, 0, 20]), 'ftyp', brands], 'wrong.png', {
      type: 'image/png'
    });
    expect(await detectImageFileContentType(file)).toBe(expected);
    if (expected.startsWith('video/')) {
      const prepared = await scrubImageMetadata(file);
      expect(prepared.type).toBe(expected);
      expect(prepared.name).toBe(file.name);
      expect(await prepared.arrayBuffer()).toEqual(await file.arrayBuffer());
    } else {
      // Only the brand is present. Incomplete image containers must fail closed.
      await expect(scrubImageMetadata(file)).rejects.toThrow(/safely/);
    }
  }
});
it('rejects GPS pointers in TIFF before encryption', () => {
  const tiff = Uint8Array.from([
    73, 73, 42, 0, 8, 0, 0, 0, 1, 0, 37, 136, 4, 0, 1, 0, 0, 0, 26, 0, 0, 0, 0, 0, 0, 0
  ]);
  expect(() => scrubImageMetadataBytes(tiff, 'image/tiff')).toThrow(/safely/);
});

it('scrubs JPEG XL box metadata while retaining the codestream and upload size', () => {
  const box = (type: string, data: Uint8Array) => [
    0,
    0,
    0,
    data.length + 8,
    ...encoder.encode(type),
    ...data
  ];
  const stream = Uint8Array.from([255, 10, 65, 0, 0]);
  const bytes = Uint8Array.from([
    ...box('JXL ', Uint8Array.from([13, 10, 135, 10])),
    ...box('Exif', encoder.encode('private location')),
    ...box('jxlc', stream)
  ]);
  expect(() =>
    scrubImageMetadataBytes(Uint8Array.from([...stream, ...encoder.encode('gps')]), 'image/jxl')
  ).toThrow();
  const result = scrubImageMetadataBytes(bytes, 'application/octet-stream');
  expect(result.length).toBe(bytes.length);
  expect(result.slice(-stream.length)).toEqual(stream);
  expect(decoder.decode(result)).not.toContain('private location');
  expect(() => scrubImageMetadataBytes(bytes.slice(0, -1), 'image/jxl')).toThrow();
});
