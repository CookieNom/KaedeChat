import { assertMediaBlobAvailable, trackMediaBlob } from './content-revocation';
import { cameraPreview } from './legacy-image';
import { boundedJxl } from './jxl';
import { rasterSvg } from './svg-preview';
import { ascii } from './exif';

export function boundedPhoto(bytes: Uint8Array) {
  // Reject oversized individual HEIF tiles and output canvases before loading WASM.
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let found = false;
  for (let i = 4; i <= bytes.length - 16; i++) {
    if (bytes[i] !== 105 || ascii(bytes, i, 4) !== 'ispe' || view.getUint32(i - 4) !== 20) continue;
    const w = view.getUint32(i + 8),
      h = view.getUint32(i + 12);
    if (!w || !h || w > 32768 || h > 32768 || w * h > 50000000) return false;
    found = true;
  }
  return found;
}

export function needsPhotoPreview(file: Blob & { name?: string }) {
  return (
    /^image\/(?:heic|heif|avif|jxl|svg\+xml)(?:;|$)/i.test(file.type) ||
    /\.(dng|arw|nef|heic|heif|avif|jxl|svg)$/i.test(file.name ?? '')
  );
}

const pending = new WeakMap<Blob, Promise<Blob>>();
export function photoPreview(file: Blob, path?: string) {
  if (!needsPhotoPreview(file)) return Promise.resolve(file);
  let task = pending.get(file);
  if (!task) {
    task = preview(file).finally(() => pending.delete(file));
    pending.set(file, task);
  }
  return task.then((blob) => {
    assertMediaBlobAvailable(file);
    return path && blob !== file ? trackMediaBlob(blob, path) : blob;
  });
}

async function preview(file: Blob & { name?: string }) {
  if (file.type.split(';')[0] === 'image/svg+xml' || /\.svg$/i.test(file.name ?? ''))
    return rasterSvg(file);
  if (/\.(dng|arw|nef)$/i.test(file.name ?? '')) {
    const thumbnail = cameraPreview(
      new Uint8Array(await file.slice(0, 16 * 1024 * 1024).arrayBuffer())
    );
    if (!thumbnail) throw new Error('No embedded camera preview.');
    return thumbnail;
  }
  if (file.size > 32 * 1024 * 1024) throw new Error('Image exceeds the preview limit.');
  const bytes = new Uint8Array(await file.arrayBuffer());
  const jxl = file.type === 'image/jxl' || /\.jxl$/i.test(file.name ?? '');
  if (!(jxl ? boundedJxl(bytes) : boundedPhoto(bytes)))
    throw new Error('Image dimensions exceed the preview limit.');
  try {
    const native = await createImageBitmap(file);
    native.close();
    return file;
  } catch {
    /* Fall back to libheif in an isolated worker. */
  }
  return (await convertPhoto(file, jxl)) ?? file;
}

export async function jxlUpload(file: Blob) {
  if (file.size > 32 * 1024 * 1024 || !boundedJxl(new Uint8Array(await file.arrayBuffer())))
    throw new Error('Image exceeds the preview limit.');
  const png = await convertPhoto(file, true, true);
  if (!png) throw new Error('Unable to safely convert JPEG XL.');
  return png;
}

async function convertPhoto(file: Blob, jxl: boolean, originalSize = false) {
  const worker = new Worker(new URL('./photo.worker.ts', import.meta.url), { type: 'module' });
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const preview = await new Promise<Blob | null>((resolve) => {
      timer = setTimeout(() => resolve(null), 15000);
      worker.onmessage = (event) => resolve(event.data);
      worker.onerror = () => resolve(null);
      worker.postMessage({ file, jxl, originalSize });
    });
    return preview;
  } finally {
    clearTimeout(timer);
    worker.terminate();
  }
}
