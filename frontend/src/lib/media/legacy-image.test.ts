import { describe, expect, it } from 'vitest';
import { scrubBmp } from './legacy-image';

function bitmap(header = 40) {
  const data = new Uint8Array(14 + header + 36);
  const view = new DataView(data.buffer);
  const pixels = 14 + header + 16;
  data.set([66, 77]);
  view.setUint32(2, data.length, true);
  view.setUint32(10, pixels, true);
  view.setUint32(14, header, true);
  view.setUint32(18, 1, true);
  view.setInt32(22, -2, true);
  view.setUint16(26, 1, true);
  view.setUint16(28, 24, true);
  data.fill(42, 6, 10);
  data.fill(42, 14 + header);
  data.set([1, 2, 3, 42, 4, 5, 6, 42], pixels);
  return { data, pixels, view };
}

describe('BMP privacy', () => {
  it('scrubs reserved bytes, gaps, row padding and trailing bytes in top-down bitmaps', () => {
    const { data, pixels } = bitmap();
    expect(scrubBmp(data)).toBe(true);
    expect(data).not.toContain(42);
    expect([...data.slice(pixels, pixels + 8)]).toEqual([1, 2, 3, 0, 4, 5, 6, 0]);
  });

  it('removes a V5 linked profile filename and reference', () => {
    const { data, view } = bitmap(124);
    view.setUint32(70, 0x4c494e4b, true);
    view.setUint32(126, 124, true);
    view.setUint32(130, 16, true);
    expect(scrubBmp(data)).toBe(true);
    expect(data).not.toContain(42);
    expect(view.getUint32(70, true)).toBe(0x73524742);
    expect(view.getUint32(126, true)).toBe(0);
  });

  it('rejects compressed or incomplete data without modifying it', () => {
    const { data, view } = bitmap();
    view.setUint32(30, 1, true);
    expect(scrubBmp(data)).toBe(false);
    view.setUint32(30, 0, true);
    view.setUint32(22, 9999, true);
    expect(scrubBmp(data)).toBe(false);
    expect(data[6]).toBe(42);
  });
});
