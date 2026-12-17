import { describe, expect, it } from 'vitest';

import { minimalExif, orientation } from './exif';
import { scrubIsoImage } from './iso-metadata';

const text = (s: string) => [...new TextEncoder().encode(s)];
const uint = (n: number) => [n >>> 24, (n >>> 16) & 255, (n >>> 8) & 255, n & 255];
const box = (type: string, ...content: number[]) => [
  ...uint(content.length + 8),
  ...text(type),
  ...content
];

function fixture(brand: string, invalidOffset = false) {
  const header = box('ftyp', ...text(brand), ...uint(0), ...text('mif1'));
  const pixels = text('encoded-color+alpha');
  const exif = [...uint(6), ...minimalExif(6, true), ...text('GPS:private')];
  const xml = text('<GPS>private</GPS>');
  const second = brand === 'avis' ? text('next-frame') : [];
  const gap = text('private');
  const data = box('mdat', ...pixels, ...exif, ...xml, ...gap, ...second, ...gap);
  const first = header.length + 8;
  const location = (id: number, offset: number, size: number) => [
    0,
    id,
    0,
    0,
    0,
    1,
    ...uint(offset),
    ...uint(size)
  ];
  const entry = (id: number, type: string) =>
    box('infe', 2, 0, 0, 0, 0, id, 0, 0, ...text(type), ...text('private'), 0);
  const handler = box(
    'hdlr',
    ...uint(0),
    ...uint(0),
    ...text('pict'),
    ...new Array(12).fill(0),
    ...text('private'),
    0
  );
  const meta = box(
    'meta',
    ...uint(0),
    ...handler,
    ...box(
      'iinf',
      ...uint(0),
      0,
      3,
      ...entry(1, brand === 'avis' ? 'av01' : 'hvc1'),
      ...entry(2, 'Exif'),
      ...entry(3, 'mime')
    ),
    ...box(
      'iloc',
      ...uint(0),
      0x44,
      0,
      0,
      3,
      ...location(1, first, pixels.length),
      ...location(2, first + pixels.length, exif.length),
      ...location(3, invalidOffset ? first : first + pixels.length + exif.length, xml.length)
    ),
    ...box(
      'iprp',
      ...box(
        'ipco',
        ...box('irot', 3),
        ...box('udes', ...uint(0), ...text('private')),
        ...box('auxC', ...text('alpha'))
      )
    )
  );
  const secondOffset = first + pixels.length + exif.length + xml.length + gap.length;
  const entryHeader = new Array(78).fill(0);
  entryHeader.splice(42, 7, ...text('private'));
  const samples = box(
    'stbl',
    ...box('stsd', ...uint(0), ...uint(1), ...box('av01', ...entryHeader)),
    ...box('stsc', ...uint(0), ...uint(1), ...uint(1), ...uint(1), ...uint(1)),
    ...box(
      'stsz',
      ...uint(0),
      ...uint(0),
      ...uint(2),
      ...uint(pixels.length),
      ...uint(second.length)
    ),
    ...box('stco', ...uint(0), ...uint(2), ...uint(first), ...uint(secondOffset))
  );
  const movie =
    brand === 'avis'
      ? box(
          'moov',
          ...box('mvhd', ...uint(0), ...text('private!'), ...uint(1000)),
          ...box('trak', ...box('mdia', ...handler, ...box('minf', ...samples))),
          ...box('udta', ...text('private'))
        )
      : [];
  return {
    bytes: new Uint8Array([...header, ...data, ...meta, ...movie]),
    tiff: first + pixels.length + 4
  };
}

describe('ISO image privacy', () => {
  it.each(['heic', 'mif1', 'avis'])(
    'removes EXIF and XMP from %s without shifting image items',
    (brand) => {
      const { bytes, tiff } = fixture(brand);
      const before = bytes.slice();
      expect(scrubIsoImage(bytes)).toBe(true);
      expect(bytes.length).toBe(before.length);
      expect(orientation(bytes, tiff, 26)).toBe(6);
      const decoded = new TextDecoder().decode(bytes);
      expect(decoded).not.toMatch(/private|GPS/);
      expect(decoded).toContain('encoded-color+alpha');
      expect(decoded).toContain('irot\x03');
      expect(decoded).toContain('auxCalpha');
      expect(decoded).toContain('pict');
      if (brand === 'avis') expect(decoded).toContain('next-frame');
      const clean = bytes.slice();
      expect(scrubIsoImage(bytes)).toBe(true);
      expect(bytes).toEqual(clean);
    }
  );
  it('rejects incomplete animation mappings without damaging the file', () => {
    const { bytes } = fixture('avis');
    const table = new TextDecoder('latin1').decode(bytes).indexOf('stsc');
    new DataView(bytes.buffer).setUint32(table + 16, 2);
    const before = bytes.slice();
    expect(scrubIsoImage(bytes)).toBe(false);
    expect(bytes).toEqual(before);
  });
  it('rejects overlapping extents, truncated boxes and non-image containers before any edits', () => {
    const { bytes } = fixture('heic', true);
    const before = bytes.slice();
    expect(scrubIsoImage(bytes)).toBe(false);
    expect(bytes).toEqual(before);
    expect(scrubIsoImage(fixture('heic').bytes.slice(0, -2))).toBe(false);
    expect(scrubIsoImage(fixture('mp42').bytes)).toBe(false);
  });
});
