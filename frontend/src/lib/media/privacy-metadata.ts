import { scrubJxl } from './jxl';
import { scrubIsoImage } from './iso-metadata';
import { cameraPreview, safeTiff, scrubBmp } from './legacy-image';
import { ascii, orientation, minimalExif } from './exif';
const PNG_SIGNATURE = [137, 80, 78, 71, 13, 10, 26, 10];
const IMAGE_TYPES = [
  'image/jxl',
  'image/heic',
  'image/heif',
  'image/avif',
  'image/tiff',
  'image/bmp',
  'image/jpeg',
  'image/png',
  'image/webp',
  'image/gif'
];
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

function detectedImageType(bytes: Uint8Array): string | null {
  if ((bytes[0] === 255 && bytes[1] === 10) || ascii(bytes, 0, 8) === '\0\0\0\x0cJXL ')
    return 'image/jxl';
  if (bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff)
    return 'image/jpeg';
  if (bytes.length >= 8 && PNG_SIGNATURE.every((value, index) => bytes[index] === value))
    return 'image/png';
  if (bytes.length >= 12 && ascii(bytes, 0, 4) === 'RIFF' && ascii(bytes, 8, 4) === 'WEBP')
    return 'image/webp';
  if (bytes.length >= 6 && ['GIF87a', 'GIF89a'].includes(ascii(bytes, 0, 6))) return 'image/gif';
  if (bytes.length >= 14 && ascii(bytes, 0, 2) === 'BM') return 'image/bmp';
  if (['II\x2a\0', 'MM\0\x2a'].includes(ascii(bytes, 0, 4))) return 'image/tiff';
  if (bytes.length >= 16 && ascii(bytes, 4, 4) === 'ftyp') {
    const end = Math.min(bytes.length, new DataView(bytes.buffer, bytes.byteOffset).getUint32(0));
    const brands = [ascii(bytes, 8, 4)];
    for (let i = 16; i + 4 <= end && i < 128; i += 4) brands.push(ascii(bytes, i, 4));
    if (brands.some((b) => ['avif', 'avis'].includes(b))) return 'image/avif';
    if (brands.some((b) => ['heic', 'heix', 'heim', 'heis'].includes(b))) return 'image/heic';
    if (['mif1', 'msf1', 'hevc', 'hevx', 'hevm', 'hevs'].includes(brands[0])) return 'image/heif';
  }
  return null;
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
    effectiveType === 'image/jxl'
      ? scrubJxl(result)
      : effectiveType === 'image/bmp'
        ? scrubBmp(result)
        : effectiveType === 'image/tiff'
          ? safeTiff(result)
          : ['image/heic', 'image/heif', 'image/avif'].includes(effectiveType)
            ? scrubIsoImage(result)
            : effectiveType === 'image/jpeg'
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
  const bytes = new Uint8Array(await file.slice(0, 512).arrayBuffer());
  const detected = detectedImageType(bytes);
  if (detected) return detected;
  if (!normalized.startsWith('audio/')) {
    if (ascii(bytes, 4, 4) === 'ftyp') {
      const brand = ascii(bytes, 8, 4);
      if (brand === 'qt  ') return 'video/quicktime';
      if (/^3(gp|ge|gg|g2)/.test(brand)) return 'video/3gpp';
      if (/^(iso.|mp4.|M4..|avc1|av01|hvc1|hev1|dash|MSNV|F4V |XAVC)$/.test(brand))
        return 'video/mp4';
    }
    if (ascii(bytes, 0, 4) === 'RIFF' && ascii(bytes, 8, 4) === 'AVI ') return 'video/x-msvideo';
    if (ascii(bytes, 0, 4) === 'FLV\x01') return 'video/x-flv';
    if (ascii(bytes, 0, 4) === '\x1aE\xdf\xa3')
      return ascii(bytes, 0, 128).includes('webm') ? 'video/webm' : 'video/x-matroska';
    if (bytes[0] === 71 && bytes[188] === 71 && bytes[376] === 71) return 'video/mp2t';
    if (ascii(bytes, 0, 4) === '0\x26\xb2u') return 'video/x-ms-wmv';
    if (ascii(bytes, 0, 4) === '\0\0\x01\xba') return 'video/mpeg';
  }
  return normalized || 'application/octet-stream';
}

// Transform before reserving an upload ticket or calculating encrypted sizes.
export async function prepareImageUpload(file: File): Promise<File> {
  const name = file.name.replace(/\.[^.]+$/, '');
  if (/\.(dng|arw|nef)$/i.test(file.name)) {
    const preview = cameraPreview(
      new Uint8Array(await file.slice(0, 16 * 1024 * 1024).arrayBuffer())
    );
    const { translate } = await import('$lib/ui/locale');
    const { confirmDialog } = await import('$lib/ui/dialogs');
    if (!preview) throw new Error(translate('raw_no_preview'));
    if (
      !(await confirmDialog({
        title: 'Send embedded preview?',
        message: translate('raw_preview_offer', { filename: file.name }),
        confirmLabel: 'Send preview'
      }))
    )
      throw new DOMException('Upload cancelled', 'AbortError');
    return new File([preview], name + '.jpg', { type: 'image/jpeg' });
  }
  const type = await detectImageFileContentType(file);
  if (type === 'image/svg+xml' || /\.svg$/i.test(file.name)) {
    const { rasterSvg } = await import('./svg-preview');
    return new File([await rasterSvg(file)], name + '.png', { type: 'image/png' });
  }
  if (type === 'image/jxl' && new Uint8Array(await file.slice(0, 1).arrayBuffer())[0] === 255) {
    const { jxlUpload } = await import('./photo');
    return new File([await jxlUpload(file)], name + '.png', { type: 'image/png' });
  }
  return file;
}

export async function scrubImageMetadata(
  file: Blob & { name?: string; type: string }
): Promise<File> {
  // Upload tickets and encrypted manifests must agree even when the picker
  // keeps an old MIME type after exporting a video.
  const contentType = await detectImageFileContentType(file);
  if (contentType === 'image/svg+xml' || /\.svg$/i.test(file.name ?? ''))
    throw new Error('Convert this SVG to PNG before uploading.');
  const scrub = IMAGE_TYPES.includes(contentType);
  const unchanged = contentType === normalizeContentType(file.type);
  if (!scrub && unchanged && file instanceof File) return file;
  const part = scrub
    ? (scrubImageMetadataBytes(new Uint8Array(await file.arrayBuffer()), contentType)
        .buffer as ArrayBuffer)
    : file;
  return new File([part], file.name ?? 'upload', {
    type: !scrub && unchanged ? file.type : contentType,
    lastModified: file instanceof File ? file.lastModified : Date.now()
  });
}
