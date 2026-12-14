import type { NormalizedCrop } from './crop';
import { detectImageFileContentType } from './privacy-metadata';

const IMAGE_TYPES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp']);

export const DEFAULT_EMOJI_MAX_BYTES = 5 * 1024 * 1024;
export const DEFAULT_STICKER_MAX_BYTES = 5 * 1024 * 1024;
export const MAX_ANIMATION_DURATION_MS = 30_000;
export const MAX_ANIMATION_FRAMES = 900;

export interface ImageAnimationInfo {
  animated: boolean;
  frameCount: number;
  durationMs: number;
}

export interface PrepareImageOptions {
  maxWidth: number;
  maxHeight: number;
  fit?: 'contain' | 'square';
  crop?: NormalizedCrop | null;
  cropAnimatedGif?: boolean;
  maxAnimationDurationMs?: number;
  maxAnimationFrames?: number;
}

export interface PreparedImage extends ImageAnimationInfo {
  file: File;
  contentType: string;
  convertedToPng: boolean;
  cropApplied: boolean;
}

export function formatByteLimit(bytes: number): string {
  if (bytes >= 1024 * 1024) {
    const mib = bytes / (1024 * 1024);
    return Number.isInteger(mib) ? `${mib} MiB` : `${mib.toFixed(1)} MiB`;
  }
  return `${Math.ceil(bytes / 1024)} KiB`;
}

function ascii(bytes: Uint8Array, offset: number, length: number): string {
  return String.fromCharCode(...bytes.subarray(offset, offset + length));
}

function inspectGifBytes(bytes: Uint8Array): ImageAnimationInfo {
  if (bytes.length < 13 || !['GIF87a', 'GIF89a'].includes(ascii(bytes, 0, 6))) {
    return { animated: false, frameCount: 1, durationMs: 0 };
  }
  let offset = 13 + (bytes[10] & 0x80 ? 3 * (1 << ((bytes[10] & 7) + 1)) : 0);
  if (offset > bytes.length) return { animated: false, frameCount: 1, durationMs: 0 };
  let frameCount = 0;
  let totalDurationMs = 0;
  let pendingDelayMs = 100;
  while (offset < bytes.length) {
    const marker = bytes[offset++];
    if (marker === 0x3b) break;
    if (marker === 0x00) continue;
    if (marker === 0x2c) {
      if (offset + 9 > bytes.length) break;
      const packed = bytes[offset + 8];
      offset += 9 + (packed & 0x80 ? 3 * (1 << ((packed & 7) + 1)) : 0);
      if (offset >= bytes.length) break;
      offset++; // LZW minimum code size
      while (offset < bytes.length && bytes[offset] !== 0) offset += 1 + bytes[offset];
      if (offset >= bytes.length) break;
      offset++;
      frameCount += 1;
      totalDurationMs += pendingDelayMs;
      pendingDelayMs = 100;
      continue;
    }
    if (marker !== 0x21 || offset >= bytes.length) break;
    const label = bytes[offset++];
    if (label === 0xfe) {
      while (offset < bytes.length && bytes[offset] !== 0) offset += 1 + bytes[offset];
      if (offset >= bytes.length) break;
      offset++;
      continue;
    }
    if (offset >= bytes.length) break;
    const headerLength = bytes[offset++];
    if (offset + headerLength > bytes.length) break;
    const headerStart = offset;
    offset += headerLength;
    while (offset < bytes.length && bytes[offset] !== 0) offset += 1 + bytes[offset];
    if (offset >= bytes.length) break;
    if (label === 0xf9 && headerLength >= 4) {
      const delayCs = bytes[headerStart + 1] | (bytes[headerStart + 2] << 8);
      pendingDelayMs = delayCs > 0 ? delayCs * 10 : 100;
    }
    offset++;
  }
  const effectiveFrames = Math.max(1, frameCount);
  return {
    animated: effectiveFrames > 1,
    frameCount: effectiveFrames,
    durationMs: effectiveFrames > 1 ? totalDurationMs : 0
  };
}

function inspectWebpBytes(bytes: Uint8Array): ImageAnimationInfo {
  if (bytes.length < 12 || ascii(bytes, 0, 4) !== 'RIFF' || ascii(bytes, 8, 4) !== 'WEBP') {
    return { animated: false, frameCount: 1, durationMs: 0 };
  }
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const riffEnd = Math.min(bytes.length, 8 + view.getUint32(4, true));
  let offset = 12;
  let frameCount = 0;
  let durationMs = 0;
  while (offset + 8 <= riffEnd) {
    const type = ascii(bytes, offset, 4);
    const length = view.getUint32(offset + 4, true);
    const dataEnd = offset + 8 + length;
    if (dataEnd > riffEnd) break;
    if (type === 'ANMF' && length >= 16) {
      frameCount += 1;
      const rawDuration =
        bytes[offset + 20] | (bytes[offset + 21] << 8) | (bytes[offset + 22] << 16);
      durationMs += rawDuration > 0 ? rawDuration : 100;
    }
    offset = dataEnd + (length & 1);
  }
  const effectiveFrames = Math.max(1, frameCount);
  return {
    animated: effectiveFrames > 1,
    frameCount: effectiveFrames,
    durationMs: effectiveFrames > 1 ? durationMs : 0
  };
}

function inspectPngBytes(bytes: Uint8Array): ImageAnimationInfo {
  if (bytes.length < 24) return { animated: false, frameCount: 1, durationMs: 0 };
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let offset = 8;
  let frameCount = 0;
  let durationMs = 0;
  while (offset + 12 <= bytes.length) {
    const length = view.getUint32(offset);
    const end = offset + 12 + length;
    if (length > 0x7fffffff || end > bytes.length) break;
    const type = ascii(bytes, offset + 4, 4);
    if (type === 'acTL' && length >= 4) {
      frameCount = view.getUint32(offset + 8);
    } else if (type === 'fcTL' && length >= 26) {
      const delayNum = view.getUint16(offset + 8 + 20);
      const delayDen = view.getUint16(offset + 8 + 22) || 100;
      durationMs += delayNum > 0 ? Math.round((delayNum * 1000) / delayDen) : 100;
    } else if (type === 'IEND') {
      break;
    }
    offset = end;
  }
  const effectiveFrames = Math.max(1, frameCount);
  return {
    animated: effectiveFrames > 1,
    frameCount: effectiveFrames,
    durationMs: effectiveFrames > 1 ? durationMs : 0
  };
}

export async function inspectImageAnimation(
  file: Blob & { type: string },
  contentType?: string
): Promise<ImageAnimationInfo> {
  const effectiveType = contentType ?? (await detectImageFileContentType(file));
  if (
    effectiveType !== 'image/gif' &&
    effectiveType !== 'image/webp' &&
    effectiveType !== 'image/png'
  ) {
    return { animated: false, frameCount: 1, durationMs: 0 };
  }
  const bytes = new Uint8Array(await file.arrayBuffer());
  if (effectiveType === 'image/gif') return inspectGifBytes(bytes);
  if (effectiveType === 'image/webp') return inspectWebpBytes(bytes);
  return inspectPngBytes(bytes);
}

function toPngFilename(name: string): string {
  const trimmed = name.trim();
  if (!trimmed) return 'image.png';
  const stripped = trimmed.replace(/\.[^./\\]+$/, '');
  return `${stripped || 'image'}.png`;
}

function hasCustomCrop(crop: NormalizedCrop | null | undefined): boolean {
  if (!crop) return false;
  return (
    Math.abs(crop.x) > 1e-4 ||
    Math.abs(crop.y) > 1e-4 ||
    Math.abs(crop.width - 1) > 1e-4 ||
    Math.abs(crop.height - 1) > 1e-4
  );
}

interface DecodedImage {
  source: CanvasImageSource;
  width: number;
  height: number;
  close: () => void;
}

function canEncodePng(): boolean {
  if (typeof OffscreenCanvas !== 'undefined') {
    try {
      const canvas = new OffscreenCanvas(1, 1);
      const ctx = canvas.getContext('2d');
      if (
        ctx !== null &&
        typeof ctx.drawImage === 'function' &&
        typeof canvas.convertToBlob === 'function'
      ) {
        return true;
      }
    } catch {
      // Fall through to DOM canvas check.
    }
  }
  if (typeof document === 'undefined') return false;
  try {
    const canvas = document.createElement('canvas');
    if (typeof canvas.getContext !== 'function' || typeof canvas.toBlob !== 'function') {
      return false;
    }
    const ctx = canvas.getContext('2d');
    return ctx !== null && typeof ctx.drawImage === 'function';
  } catch {
    return false;
  }
}

async function decodeStaticImage(file: Blob): Promise<DecodedImage | null> {
  if (!canEncodePng()) return null;
  if (typeof createImageBitmap === 'function') {
    try {
      const bitmap = await createImageBitmap(file);
      if (bitmap.width > 0 && bitmap.height > 0) {
        return {
          source: bitmap,
          width: bitmap.width,
          height: bitmap.height,
          close: () => bitmap.close()
        };
      }
      bitmap.close();
    } catch {
      // Fall through to HTMLImageElement decoding when createImageBitmap rejects.
    }
  }
  if (typeof Image === 'undefined' || typeof URL.createObjectURL !== 'function') {
    return null;
  }
  const url = URL.createObjectURL(file);
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const element = new Image();
      const timer = setTimeout(() => reject(new Error('Image decode timed out')), 5000);
      element.onload = () => {
        clearTimeout(timer);
        resolve(element);
      };
      element.onerror = () => {
        clearTimeout(timer);
        reject(new Error('Could not decode image'));
      };
      element.src = url;
    });
    if (!img.naturalWidth || !img.naturalHeight) return null;
    return {
      source: img,
      width: img.naturalWidth,
      height: img.naturalHeight,
      close: () => undefined
    };
  } catch {
    return null;
  } finally {
    URL.revokeObjectURL(url);
  }
}

async function renderPngBlob(
  decoded: DecodedImage,
  sx: number,
  sy: number,
  sw: number,
  sh: number,
  canvasWidth: number,
  canvasHeight: number,
  dx: number,
  dy: number,
  dw: number,
  dh: number
): Promise<Blob | null> {
  if (typeof OffscreenCanvas !== 'undefined') {
    try {
      const canvas = new OffscreenCanvas(canvasWidth, canvasHeight);
      const ctx = canvas.getContext('2d');
      if (ctx) {
        ctx.imageSmoothingEnabled = true;
        ctx.imageSmoothingQuality = 'high';
        ctx.clearRect(0, 0, canvasWidth, canvasHeight);
        ctx.drawImage(decoded.source, sx, sy, sw, sh, dx, dy, dw, dh);
        return await canvas.convertToBlob({ type: 'image/png' });
      }
    } catch {
      // Fall through to DOM canvas.
    }
  }
  if (typeof document === 'undefined') return null;
  const canvas = document.createElement('canvas');
  canvas.width = canvasWidth;
  canvas.height = canvasHeight;
  let ctx: CanvasRenderingContext2D | null = null;
  try {
    ctx = canvas.getContext('2d');
  } catch {
    return null;
  }
  if (!ctx) return null;
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = 'high';
  ctx.clearRect(0, 0, canvasWidth, canvasHeight);
  ctx.drawImage(decoded.source, sx, sy, sw, sh, dx, dy, dw, dh);
  return await new Promise<Blob | null>((resolve) => {
    try {
      canvas.toBlob((blob) => resolve(blob), 'image/png');
    } catch {
      resolve(null);
    }
  });
}

async function cropAnimatedAvatar(
  file: File,
  crop: NormalizedCrop,
  frameCount: number
): Promise<File> {
  if (typeof Worker === 'undefined') {
    const { cropGif } = await import('./gif-crop');
    return cropGif(file, crop, frameCount);
  }
  // Decode untrusted frames off the UI thread and stop a stalled decoder.
  const worker = new Worker(new URL('./gif-crop.worker.ts', import.meta.url), { type: 'module' });
  let timeout: ReturnType<typeof setTimeout> | undefined;
  try {
    return await new Promise<File>((resolve, reject) => {
      const fail = () => reject(new Error('Could not crop this GIF. Try a smaller image.'));
      timeout = setTimeout(fail, 15_000);
      worker.onerror = fail;
      worker.onmessage = ({ data }: MessageEvent<File | null>) => (data ? resolve(data) : fail());
      worker.postMessage({ file, crop: { ...crop }, frameCount });
    });
  } finally {
    clearTimeout(timeout);
    worker.terminate();
  }
}

export async function prepareImageForUpload(
  file: File,
  options: PrepareImageOptions
): Promise<PreparedImage> {
  const contentType = await detectImageFileContentType(file);
  if (!IMAGE_TYPES.has(contentType)) {
    return {
      file,
      contentType,
      animated: false,
      frameCount: 1,
      durationMs: 0,
      convertedToPng: false,
      cropApplied: false
    };
  }
  const animation = await inspectImageAnimation(file, contentType);
  const maxFrames = options.maxAnimationFrames ?? MAX_ANIMATION_FRAMES;
  const maxDurationMs = options.maxAnimationDurationMs ?? MAX_ANIMATION_DURATION_MS;
  if (animation.animated) {
    if (animation.frameCount > maxFrames) {
      throw new Error(`Animated images can have at most ${maxFrames} frames.`);
    }
    if (animation.durationMs > maxDurationMs) {
      throw new Error(
        `Animated images can be at most ${Math.round(maxDurationMs / 1000)} seconds long.`
      );
    }
    if (
      options.cropAnimatedGif &&
      contentType === 'image/gif' &&
      options.crop &&
      hasCustomCrop(options.crop)
    ) {
      const cropped = await cropAnimatedAvatar(file, options.crop, animation.frameCount);
      return { file: cropped, contentType, ...animation, convertedToPng: false, cropApplied: true };
    }
    return {
      file,
      contentType,
      ...animation,
      convertedToPng: false,
      cropApplied: false
    };
  }

  const decoded = await decodeStaticImage(file);
  if (!decoded) {
    return {
      file,
      contentType,
      ...animation,
      convertedToPng: false,
      cropApplied: false
    };
  }

  try {
    const crop = options.crop;
    const cropApplied = hasCustomCrop(crop);
    const sx = crop
      ? Math.max(0, Math.min(decoded.width - 1, Math.round(crop.x * decoded.width)))
      : 0;
    const sy = crop
      ? Math.max(0, Math.min(decoded.height - 1, Math.round(crop.y * decoded.height)))
      : 0;
    const sw = crop
      ? Math.max(1, Math.min(decoded.width - sx, Math.round(crop.width * decoded.width)))
      : decoded.width;
    const sh = crop
      ? Math.max(1, Math.min(decoded.height - sy, Math.round(crop.height * decoded.height)))
      : decoded.height;

    const fit = options.fit ?? 'contain';
    let canvasWidth: number;
    let canvasHeight: number;
    let dx = 0;
    let dy = 0;
    let dw: number;
    let dh: number;
    let needsResize = false;

    if (fit === 'square') {
      canvasWidth = options.maxWidth;
      canvasHeight = options.maxHeight;
      const scale = Math.min(canvasWidth / sw, canvasHeight / sh);
      dw = Math.max(1, Math.min(canvasWidth, Math.round(sw * scale)));
      dh = Math.max(1, Math.min(canvasHeight, Math.round(sh * scale)));
      dx = Math.floor((canvasWidth - dw) / 2);
      dy = Math.floor((canvasHeight - dh) / 2);
      needsResize = sw !== canvasWidth || sh !== canvasHeight;
    } else {
      const scale = Math.min(1, options.maxWidth / sw, options.maxHeight / sh);
      dw = Math.max(1, Math.round(sw * scale));
      dh = Math.max(1, Math.round(sh * scale));
      canvasWidth = dw;
      canvasHeight = dh;
      needsResize = scale < 1;
    }

    const blob = await renderPngBlob(
      decoded,
      sx,
      sy,
      sw,
      sh,
      canvasWidth,
      canvasHeight,
      dx,
      dy,
      dw,
      dh
    );
    if (!blob || blob.size === 0) {
      return {
        file,
        contentType,
        ...animation,
        convertedToPng: false,
        cropApplied: false
      };
    }

    // If the input was already a PNG that needed no crop or resize and re-encoding grew it, keep the smaller original.
    if (contentType === 'image/png' && !cropApplied && !needsResize && blob.size >= file.size) {
      return {
        file,
        contentType: 'image/png',
        ...animation,
        convertedToPng: false,
        cropApplied: false
      };
    }

    const preparedFile = new File([blob], toPngFilename(file.name), {
      type: 'image/png',
      lastModified: file.lastModified
    });
    return {
      file: preparedFile,
      contentType: 'image/png',
      ...animation,
      convertedToPng: true,
      cropApplied: cropApplied || fit === 'square'
    };
  } finally {
    decoded.close();
  }
}
