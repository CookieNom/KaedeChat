// Keep the original offsets (the upload ticket is size bound). Refuse TIFF
// metadata trees that require a complete rewrite, including embedded RAW.
export function safeTiff(bytes: Uint8Array) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const little = bytes[0] === 73;
  if (bytes.length < 8 || view.getUint16(2, little) !== 42) return false;
  const offset = view.getUint32(4, little);
  if (offset < 8 || offset > bytes.length - 2) return false;
  const count = view.getUint16(offset, little);
  const end = offset + 2 + 12 * count;
  if (end + 4 > bytes.length || view.getUint32(end, little) !== 0) return false;
  const safe = new Set([
    254, 255, 256, 257, 258, 259, 262, 263, 264, 265, 266, 273, 274, 277, 278, 279, 280, 281, 282,
    283, 284, 290, 291, 292, 293, 296, 301, 317, 318, 319, 320, 322, 323, 324, 325, 338, 339, 347,
    529, 530, 531, 532, 34675
  ]);
  for (let i = offset + 2; i < end; i += 12) {
    const tag = view.getUint16(i, little);
    if (safe.has(tag)) continue;
    if (
      ![269, 270, 271, 272, 285, 305, 306, 315, 316, 33432].includes(tag) ||
      view.getUint16(i + 2, little) !== 2
    )
      return false;
    const length = view.getUint32(i + 4, little);
    const at = length <= 4 ? i + 8 : view.getUint32(i + 8, little);
    if (at + length > bytes.length) return false;
    bytes.fill(0, at, at + length);
  }
  return true;
}

// Some TIFF-based camera files carry a separate JPEG thumbnail in IFD1.
// Never decode the raw sensor data or follow offsets outside the local file.
export function cameraPreview(bytes: Uint8Array) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (bytes.length < 8 || bytes[0] !== bytes[1] || ![73, 77].includes(bytes[0])) return;
  const little = bytes[0] === 73;
  if (view.getUint16(2, little) !== 42) return;
  let pos = view.getUint32(4, little);
  for (let page = 0; page < 8 && pos >= 8 && pos + 2 <= bytes.length; page++) {
    const count = view.getUint16(pos, little);
    const end = pos + 2 + 12 * count;
    if (count > 2048 || end + 4 > bytes.length) return;
    let start = 0,
      length = 0;
    for (let i = pos + 2; i < end; i += 12) {
      if (view.getUint16(i + 2, little) !== 4 || view.getUint32(i + 4, little) !== 1) continue;
      const tag = view.getUint16(i, little);
      if (tag === 513) start = view.getUint32(i + 8, little);
      if (tag === 514) length = view.getUint32(i + 8, little);
    }
    if (
      start > 0 &&
      length > 10 &&
      length <= 4 * 1024 * 1024 &&
      start + length <= bytes.length &&
      view.getUint16(start) === 0xffd8
    ) {
      let i = start + 2;
      while (i + 9 < start + length && bytes[i] === 255) {
        const marker = bytes[i + 1],
          size = view.getUint16(i + 2);
        if (size < 2 || i + 2 + size > start + length) return;
        if (marker === 0xc0 || marker === 0xc2) {
          const w = view.getUint16(i + 7),
            h = view.getUint16(i + 5);
          if (!w || !h || w * h > 8000000) return;
          return new Blob([bytes.slice(start, start + length)], { type: 'image/jpeg' });
        }
        i += size + 2;
      }
    }
    pos = view.getUint32(end, little);
  }
}

// Keep the ticket-bound length but clear unused bytes, including scanline padding.
// Compressed BMP data cannot be bounded by its dimensions alone.
export function scrubBmp(bytes: Uint8Array): boolean {
  if (bytes.length < 26 || bytes[0] !== 66 || bytes[1] !== 77) return false;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const u32 = (at: number) => view.getUint32(at, true);
  const u16 = (at: number) => view.getUint16(at, true);
  const size = u32(2);
  const start = u32(10);
  const header = u32(14);
  if (
    ![12, 40, 52, 56, 108, 124].includes(header) ||
    14 + header > start ||
    start > size ||
    size > bytes.length
  )
    return false;
  const core = header === 12;
  const width = core ? u16(18) : view.getInt32(18, true);
  const height = core ? u16(20) : Math.abs(view.getInt32(22, true));
  const bits = u16(core ? 24 : 28);
  const compression = core ? 0 : u32(30);
  if (width <= 0 || !height || u16(core ? 22 : 26) !== 1 || ![1, 4, 8, 16, 24, 32].includes(bits))
    return false;
  if (compression && (![3, 6].includes(compression) || ![16, 32].includes(bits))) return false;
  const masks = header === 40 && compression ? (compression === 6 ? 16 : 12) : 0;
  const palette = 14 + header + masks;
  const colors = (core ? 0 : u32(46)) || (bits <= 8 ? 1 << bits : 0);
  const paletteEnd = palette + colors * (core ? 3 : 4);
  const row = Math.ceil((width * bits) / 8);
  const stride = Math.ceil(row / 4) * 4;
  const end = start + stride * height;
  if (colors > (bits <= 8 ? 1 << bits : 256) || paletteEnd > start || end > size) return false;
  if (!core && u32(34) && u32(34) !== end - start) return false;

  // A V5 linked profile is a local filename, not portable colour information.
  // Keep an embedded profile only when wholly outside the bitmap and header.
  let profile = size;
  let profileEnd = size;
  if (header === 124 && u32(70) === 0x4d424544) {
    profile = 14 + u32(126);
    profileEnd = profile + u32(130);
    if (
      profile < paletteEnd ||
      profileEnd > size ||
      (profile < end && profileEnd > start) ||
      u32(130) < 128 ||
      view.getUint32(profile) !== u32(130) ||
      view.getUint32(profile + 36) !== 0x61637370
    )
      return false;
  }
  if (header === 124 && profile === size) {
    if (u32(70) === 0x4c494e4b) view.setUint32(70, 0x73524742, true);
    bytes.fill(0, 126, 134);
  }
  if (header === 124) bytes.fill(0, 134, 138);
  bytes.fill(0, 6, 10);
  if (!core) for (let i = palette + 3; i < paletteEnd; i += 4) bytes[i] = 0;
  bytes.fill(0, paletteEnd, Math.min(profile, start));
  if (profileEnd <= start) bytes.fill(0, profileEnd, start);
  bytes.fill(0, end, Math.max(profile, end));
  bytes.fill(0, Math.max(profileEnd, end));
  const spareBits = (8 - ((width * bits) % 8)) % 8;
  if (spareBits || row !== stride) {
    for (let offset = start; offset < end; offset += stride) {
      if (spareBits) bytes[offset + row - 1] &= 255 << spareBits;
      bytes.fill(0, offset + row, offset + stride);
    }
  }
  return true;
}
