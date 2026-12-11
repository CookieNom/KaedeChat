const PNG_SIGNATURE = [137, 80, 78, 71, 13, 10, 26, 10];
const IMAGE_TYPES = ['image/jpeg', 'image/png', 'image/webp', 'image/gif'];
const MAX_ANIMATION_FRAMES = 900;
const MAX_ANIMATION_DURATION_MS = 30_000;

const PNG_SAFE_CHUNKS = new Set([
  'IHDR',
  'PLTE',
  'IDAT',
  'IEND',
  'tRNS',
  'gAMA',
  'cHRM',
  'sRGB',
  'iCCP',
  'cICP',
  'mDCV',
  'cLLI',
  'sBIT',
  'bKGD',
  'pHYs',
  'sPLT',
  'hIST',
  'acTL',
  'fcTL',
  'fdAT'
]);

const WEBP_SAFE_CHUNKS = new Set(['VP8 ', 'VP8L', 'VP8X', 'ALPH', 'ANIM', 'ANMF', 'ICCP']);
const WEBP_ANMF_SAFE_SUB_CHUNKS = new Set(['ALPH', 'VP8 ', 'VP8L']);

function normalizeContentType(contentType: string): string {
  return contentType.split(';', 1)[0].trim().toLowerCase();
}

function ascii(bytes: Uint8Array, offset: number, length: number): string {
  return String.fromCharCode(...bytes.subarray(offset, offset + length));
}

function detectedImageType(bytes: Uint8Array): string | null {
  if (bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff)
    return 'image/jpeg';
  if (bytes.length >= 8 && PNG_SIGNATURE.every((value, index) => bytes[index] === value))
    return 'image/png';
  if (bytes.length >= 12 && ascii(bytes, 0, 4) === 'RIFF' && ascii(bytes, 8, 4) === 'WEBP')
    return 'image/webp';
  if (bytes.length >= 6 && ['GIF87a', 'GIF89a'].includes(ascii(bytes, 0, 6))) return 'image/gif';
  return null;
}

function orientation(bytes: Uint8Array, offset: number, length: number): number | null {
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

function minimalExif(value: number, prefix: boolean): Uint8Array {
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

function replaceExif(
  bytes: Uint8Array,
  offset: number,
  length: number,
  prefix: boolean,
  allowKeep: boolean
): boolean {
  const value = allowKeep ? orientation(bytes, offset, length) : null;
  bytes.fill(0, offset, offset + length);
  if (value === null || value === 1) return false;
  const replacement = minimalExif(value, prefix);
  if (replacement.length > length) return false;
  bytes.set(replacement, offset);
  return true;
}

function scrubJpeg(bytes: Uint8Array): boolean {
  if (bytes.length < 4 || bytes[0] !== 0xff || bytes[1] !== 0xd8) return false;
  let offset = 2;
  let seenScan = false;
  let keptExif = false;
  while (offset < bytes.length) {
    if (bytes[offset] !== 0xff) return false;
    while (offset < bytes.length && bytes[offset] === 0xff) offset++;
    if (offset >= bytes.length) return false;
    const marker = bytes[offset++];
    if (marker === 0xd9) {
      // Wipe any trailing payload after EOI (Motion Photos, MPF, polyglots).
      bytes.fill(0, offset, bytes.length);
      return seenScan;
    }
    if (marker === 0x00 || marker === 0x01 || (marker >= 0xd0 && marker <= 0xd7)) continue;
    if (offset + 2 > bytes.length) return false;
    const length = (bytes[offset] << 8) | bytes[offset + 1];
    if (length < 2 || offset + length > bytes.length) return false;
    const dataOffset = offset + 2;
    const dataLength = length - 2;
    if (marker === 0xda) {
      seenScan = true;
      offset += length;
      while (offset < bytes.length) {
        if (bytes[offset] !== 0xff) {
          offset++;
          continue;
        }
        const markerStart = offset;
        while (offset < bytes.length && bytes[offset] === 0xff) offset++;
        if (offset >= bytes.length) return true;
        const next = bytes[offset];
        if (next === 0x00 || (next >= 0xd0 && next <= 0xd7)) {
          offset++;
          continue;
        }
        offset = markerStart;
        break;
      }
      continue;
    }
    if (marker === 0xe0) {
      const cleanJfif =
        dataLength === 14 &&
        ascii(bytes, dataOffset, 5) === 'JFIF\0' &&
        bytes[dataOffset + 12] === 0 &&
        bytes[dataOffset + 13] === 0;
      if (!cleanJfif) bytes.fill(0, dataOffset, dataOffset + dataLength);
    } else if (marker === 0xe1) {
      if (dataLength >= 6 && ascii(bytes, dataOffset, 6) === 'Exif\0\0') {
        if (replaceExif(bytes, dataOffset, dataLength, true, !keptExif)) {
          keptExif = true;
        }
      } else {
        bytes.fill(0, dataOffset, dataOffset + dataLength);
      }
    } else if (marker === 0xe2) {
      const validIcc =
        dataLength >= 14 &&
        ascii(bytes, dataOffset, 12) === 'ICC_PROFILE\0' &&
        bytes[dataOffset + 12] >= 1 &&
        bytes[dataOffset + 13] >= bytes[dataOffset + 12];
      if (!validIcc) bytes.fill(0, dataOffset, dataOffset + dataLength);
    } else if (marker === 0xee) {
      const validAdobe = dataLength === 12 && ascii(bytes, dataOffset, 5) === 'Adobe';
      if (!validAdobe) bytes.fill(0, dataOffset, dataOffset + dataLength);
    } else if ((marker >= 0xe3 && marker <= 0xef) || (marker >= 0xf0 && marker <= 0xfe)) {
      bytes.fill(0, dataOffset, dataOffset + dataLength);
    }
    offset += length;
  }
  return seenScan;
}

let crcTable: Uint32Array | undefined;
function crc32(bytes: Uint8Array, offset: number, length: number): number {
  crcTable ??= Uint32Array.from({ length: 256 }, (_, index) => {
    let value = index;
    for (let bit = 0; bit < 8; bit++) value = value & 1 ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
    return value >>> 0;
  });
  let crc = 0xffffffff;
  for (let index = offset; index < offset + length; index++) {
    crc = crcTable[(crc ^ bytes[index]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function scrubPng(bytes: Uint8Array): boolean {
  if (bytes.length < 12 || !PNG_SIGNATURE.every((value, index) => bytes[index] === value))
    return false;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let offset = 8;
  let seenIhdr = false;
  let seenIdat = false;
  let keptExif = false;
  while (offset + 12 <= bytes.length) {
    const length = view.getUint32(offset);
    if (length > 0x7fffffff) return false;
    const end = offset + 12 + length;
    if (end > bytes.length) return false;
    const type = ascii(bytes, offset + 4, 4);
    const dataOffset = offset + 8;
    if (!seenIhdr) {
      if (type !== 'IHDR' || length !== 13) return false;
      seenIhdr = true;
    } else if (type === 'IDAT') {
      seenIdat = true;
    } else if (type === 'IEND') {
      if (length !== 0) return false;
      // Wipe any trailing bytes after IEND (e.g. aCropalypse / editor padding).
      bytes.fill(0, end, bytes.length);
      return seenIdat;
    } else if (type === 'eXIf') {
      const kept = replaceExif(bytes, dataOffset, length, false, !keptExif);
      if (kept) {
        keptExif = true;
      } else {
        bytes.set([112, 114, 73, 86], offset + 4);
      }
      view.setUint32(offset + 8 + length, crc32(bytes, offset + 4, length + 4));
    } else if (!PNG_SAFE_CHUNKS.has(type)) {
      // Reject unknown critical chunks; scrub all non-allowlisted ancillary chunks.
      if ((bytes[offset + 4] & 0x20) === 0) return false;
      bytes.set([112, 114, 73, 86], offset + 4);
      bytes.fill(0, dataOffset, dataOffset + length);
      view.setUint32(offset + 8 + length, crc32(bytes, offset + 4, length + 4));
    }
    offset = end;
  }
  return false;
}

function scrubWebpAnmf(bytes: Uint8Array, view: DataView, start: number, end: number): boolean {
  if (end - start < 16) return false;
  let offset = start + 16;
  let seenFrameImage = false;
  while (offset + 8 <= end) {
    const type = ascii(bytes, offset, 4);
    const length = view.getUint32(offset + 4, true);
    const dataEnd = offset + 8 + length;
    if (dataEnd > end) return false;
    const pad = (length & 1) === 1 && dataEnd < end ? 1 : 0;
    if (type === 'VP8 ' || type === 'VP8L') seenFrameImage = true;
    if (!WEBP_ANMF_SAFE_SUB_CHUNKS.has(type)) {
      bytes.set([74, 85, 78, 75], offset);
      bytes.fill(0, offset + 8, dataEnd + pad);
    } else if (pad === 1) {
      bytes[dataEnd] = 0;
    }
    offset = dataEnd + pad;
  }
  return seenFrameImage && offset === end;
}

function scrubWebp(bytes: Uint8Array): boolean {
  if (bytes.length < 12 || ascii(bytes, 0, 4) !== 'RIFF' || ascii(bytes, 8, 4) !== 'WEBP')
    return false;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const riffSize = view.getUint32(4, true);
  const riffEnd = 8 + riffSize;
  if (riffSize < 4 || riffEnd > bytes.length) return false;
  let offset = 12;
  let keptExif = false;
  let seenImage = false;
  let anmfFrames = 0;
  let anmfDurationMs = 0;
  let flagsOffset = -1;
  while (offset + 8 <= riffEnd) {
    const type = ascii(bytes, offset, 4);
    const length = view.getUint32(offset + 4, true);
    const dataEnd = offset + 8 + length;
    if (dataEnd > riffEnd) return false;
    const pad = (length & 1) === 1 && dataEnd < riffEnd ? 1 : 0;
    const end = dataEnd + pad;
    if (type === 'VP8X' && length >= 1) flagsOffset = offset + 8;
    if (type === 'VP8 ' || type === 'VP8L') {
      seenImage = true;
      if (pad === 1) bytes[dataEnd] = 0;
    } else if (type === 'ANMF') {
      if (!scrubWebpAnmf(bytes, view, offset + 8, dataEnd)) return false;
      anmfFrames += 1;
      if (anmfFrames > MAX_ANIMATION_FRAMES) {
        throw new Error('Animated images can have at most 900 frames.');
      }
      const rawDuration =
        bytes[offset + 20] | (bytes[offset + 21] << 8) | (bytes[offset + 22] << 16);
      anmfDurationMs += rawDuration > 0 ? rawDuration : 100;
      if (anmfFrames > 1 && anmfDurationMs > MAX_ANIMATION_DURATION_MS) {
        throw new Error('Animated images can be at most 30 seconds long.');
      }
      seenImage = true;
      if (pad === 1) bytes[dataEnd] = 0;
    } else if (type === 'EXIF') {
      const kept = replaceExif(
        bytes,
        offset + 8,
        length,
        length >= 6 && ascii(bytes, offset + 8, 6) === 'Exif\0\0',
        !keptExif
      );
      if (kept) {
        keptExif = true;
      } else {
        bytes.set([74, 85, 78, 75], offset);
      }
      if (pad === 1) bytes[dataEnd] = 0;
    } else if (WEBP_SAFE_CHUNKS.has(type)) {
      if (pad === 1) bytes[dataEnd] = 0;
    } else {
      bytes.set([74, 85, 78, 75], offset);
      bytes.fill(0, offset + 8, end);
    }
    offset = end;
  }
  if (!seenImage || offset !== riffEnd) return false;
  if (flagsOffset >= 0) bytes[flagsOffset] = (bytes[flagsOffset] & ~0x0c) | (keptExif ? 0x08 : 0);
  // Wipe any trailing bytes after the RIFF container.
  bytes.fill(0, riffEnd, bytes.length);
  return true;
}

function fillZeroSubBlocks(bytes: Uint8Array, start: number, end: number): void {
  let cursor = start;
  let remaining = end - start;
  while (remaining > 0) {
    let blockData: number;
    if (remaining >= 258 || remaining === 256) {
      blockData = 255;
    } else if (remaining === 257) {
      blockData = 254;
    } else {
      blockData = remaining - 1;
    }
    bytes[cursor] = blockData;
    bytes.fill(0, cursor + 1, cursor + 1 + blockData);
    cursor += 1 + blockData;
    remaining -= 1 + blockData;
  }
  bytes[end] = 0;
}

function scrubGif(bytes: Uint8Array): boolean {
  if (bytes.length < 13 || !['GIF87a', 'GIF89a'].includes(ascii(bytes, 0, 6))) return false;
  let offset = 13 + (bytes[10] & 0x80 ? 3 * (1 << ((bytes[10] & 7) + 1)) : 0);
  if (offset > bytes.length) return false;
  let frameCount = 0;
  let totalDurationMs = 0;
  let pendingDelayMs = 100;
  while (offset < bytes.length) {
    const marker = bytes[offset++];
    if (marker === 0x3b) {
      bytes.fill(0, offset, bytes.length);
      return true;
    }
    if (marker === 0x00) continue;
    if (marker === 0x2c) {
      if (offset + 9 > bytes.length) return false;
      const packed = bytes[offset + 8];
      offset += 9 + (packed & 0x80 ? 3 * (1 << ((packed & 7) + 1)) : 0);
      if (offset >= bytes.length) return false;
      offset++;
      while (offset < bytes.length && bytes[offset] !== 0) offset += 1 + bytes[offset];
      if (offset >= bytes.length) return false;
      offset++;
      frameCount += 1;
      if (frameCount > MAX_ANIMATION_FRAMES) {
        throw new Error('Animated images can have at most 900 frames.');
      }
      totalDurationMs += pendingDelayMs;
      pendingDelayMs = 100;
      if (frameCount > 1 && totalDurationMs > MAX_ANIMATION_DURATION_MS) {
        throw new Error('Animated images can be at most 30 seconds long.');
      }
      continue;
    }
    if (marker !== 0x21 || offset >= bytes.length) return false;
    const label = bytes[offset++];
    if (label === 0xfe) {
      const subStart = offset;
      while (offset < bytes.length && bytes[offset] !== 0) {
        const length = bytes[offset++];
        if (offset + length > bytes.length) return false;
        offset += length;
      }
      if (offset >= bytes.length) return false;
      fillZeroSubBlocks(bytes, subStart, offset);
      offset++;
      continue;
    }
    if (offset >= bytes.length) return false;
    const headerLength = bytes[offset++];
    if (offset + headerLength > bytes.length) return false;
    const headerStart = offset;
    offset += headerLength;
    const subStart = offset;
    while (offset < bytes.length && bytes[offset] !== 0) {
      const length = bytes[offset++];
      if (offset + length > bytes.length) return false;
      offset += length;
    }
    if (offset >= bytes.length) return false;
    const subEnd = offset;
    if (label === 0xf9) {
      if (headerLength >= 4) {
        const delayCs = bytes[headerStart + 1] | (bytes[headerStart + 2] << 8);
        pendingDelayMs = delayCs > 0 ? delayCs * 10 : 100;
      }
      if (subEnd > subStart) {
        fillZeroSubBlocks(bytes, subStart, subEnd);
      }
    } else if (label === 0x01) {
      // Plain Text Extension is rendered content; leave intact.
    } else if (label === 0xff) {
      const appId = headerLength === 11 ? ascii(bytes, headerStart, 11) : '';
      if (appId === 'NETSCAPE2.0' || appId === 'ANIMEXTS1.0') {
        if (subStart < subEnd) {
          const firstLen = bytes[subStart];
          const firstEnd = subStart + 1 + firstLen;
          if (firstLen <= 4 && firstEnd <= subEnd) {
            if (firstEnd < subEnd) {
              fillZeroSubBlocks(bytes, firstEnd, subEnd);
            }
          } else {
            fillZeroSubBlocks(bytes, subStart, subEnd);
          }
        }
      } else if (appId !== 'ICCRGBG1012') {
        bytes.fill(0, headerStart, headerStart + headerLength);
        fillZeroSubBlocks(bytes, subStart, subEnd);
      }
    } else {
      bytes.fill(0, headerStart, headerStart + headerLength);
      fillZeroSubBlocks(bytes, subStart, subEnd);
    }
    offset = subEnd + 1;
  }
  return frameCount > 0;
}

export function scrubImageMetadataBytes(source: Uint8Array, contentType: string): Uint8Array {
  const normalized = normalizeContentType(contentType);
  const effectiveType = detectedImageType(source) ?? normalized;
  if (!IMAGE_TYPES.includes(effectiveType)) return source;
  const result = source.slice();
  const recognized =
    effectiveType === 'image/jpeg'
      ? scrubJpeg(result)
      : effectiveType === 'image/png'
        ? scrubPng(result)
        : effectiveType === 'image/webp'
          ? scrubWebp(result)
          : scrubGif(result);
  if (!recognized) throw new Error('The selected image format could not be prepared safely.');
  return result;
}

export async function detectImageFileContentType(file: Blob & { type: string }): Promise<string> {
  const normalized = normalizeContentType(file.type);
  const detected = detectedImageType(new Uint8Array(await file.slice(0, 12).arrayBuffer()));
  return detected ?? (normalized || 'application/octet-stream');
}

export async function scrubImageMetadata(
  file: Blob & { name?: string; type: string }
): Promise<File> {
  const normalized = normalizeContentType(file.type);
  const detected = detectedImageType(new Uint8Array(await file.slice(0, 12).arrayBuffer()));
  const contentType = detected ?? (IMAGE_TYPES.includes(normalized) ? normalized : null);
  if (contentType === null) {
    return file instanceof File
      ? file
      : new File([file], file.name ?? 'upload', { type: file.type });
  }
  const bytes = scrubImageMetadataBytes(new Uint8Array(await file.arrayBuffer()), contentType);
  return new File([bytes.buffer as ArrayBuffer], file.name ?? 'upload', {
    type: contentType,
    lastModified: file instanceof File ? file.lastModified : Date.now()
  });
}
