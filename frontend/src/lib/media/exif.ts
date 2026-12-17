export function ascii(bytes: Uint8Array, offset: number, length: number): string {
  return String.fromCharCode(...bytes.subarray(offset, offset + length));
}

export function orientation(bytes: Uint8Array, offset: number, length: number): number | null {
  let start = offset;
  if (length >= 6 && ascii(bytes, offset, 6) === 'Exif\0\0') start += 6;
  const end = offset + length;
  if (start + 8 > end) return null;
  const little = ascii(bytes, start, 2) === 'II';
  if (!little && ascii(bytes, start, 2) !== 'MM') return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const read16 = (at: number) => view.getUint16(at, little);
  const read32 = (at: number) => view.getUint32(at, little);
  if (read16(start + 2) !== 42) return null;
  const ifdOffset = read32(start + 4);
  if (ifdOffset < 8 || ifdOffset > end - start - 2) return null;
  const ifd = start + ifdOffset;
  const count = read16(ifd);
  if (count * 12 > end - ifd - 2) return null;
  for (let entry = ifd + 2; entry < ifd + 2 + count * 12; entry += 12) {
    if (read16(entry) === 0x0112 && read16(entry + 2) === 3 && read32(entry + 4) === 1) {
      const value = read16(entry + 8);
      return value >= 1 && value <= 8 ? value : null;
    }
  }
  return null;
}

export function minimalExif(value: number, prefix: boolean): Uint8Array {
  const result = new Uint8Array((prefix ? 6 : 0) + 26);
  let offset = 0;
  if (prefix) {
    result.set([69, 120, 105, 102, 0, 0]);
    offset = 6;
  }
  result.set([73, 73, 42, 0, 8, 0, 0, 0, 1, 0], offset);
  const view = new DataView(result.buffer);
  view.setUint16(offset + 10, 0x0112, true);
  view.setUint16(offset + 12, 3, true);
  view.setUint32(offset + 14, 1, true);
  view.setUint16(offset + 18, value, true);
  return result;
}
