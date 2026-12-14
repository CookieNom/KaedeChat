import { decompressFrame, parseGIF } from 'gifuct-js';
import { GifWriter } from 'omggif';
import type { NormalizedCrop } from './crop';

function palette(colors: [number, number, number][]) {
  return colors.map(([r, g, b]) => (r << 16) | (g << 8) | b);
}

export async function cropGif(file: File, crop: NormalizedCrop, frameCount: number): Promise<File> {
  const gif = parseGIF(await file.arrayBuffer());
  const { width, height, backgroundColorIndex } = gif.lsd;
  const size = Math.max(1, Math.round(width * crop.width));
  const x = Math.min(width - size, Math.round(width * crop.x));
  const y = Math.min(height - size, Math.round(height * crop.y));
  const invalid = new Error('Could not crop this GIF.');
  if (x < 0 || y < 0 || width * height * frameCount > 100_000_000) throw invalid;
  let loop: number | undefined;
  for (const frame of gif.frames) {
    if ('application' in frame && ['NETSCAPE2.0', 'ANIMEXTS1.0'].includes(frame.application.id)) {
      const { blocks } = frame.application;
      loop = blocks[1] | (blocks[2] << 8);
    }
  }

  const chunks: Uint8Array<ArrayBuffer>[] = [];
  const bytes: number[] = [];
  const writer = new GifWriter(bytes, size, size, {
    palette: gif.gct && palette(gif.gct),
    background: (gif.gct && backgroundColorIndex) || undefined,
    loop
  });
  let written = 0;
  for (const frame of gif.frames) {
    if (!('image' in frame)) continue;
    // Optimized GIFs update only part of the canvas. Clip that rectangle
    // without changing its palette, transparency or disposal behavior.
    const rect = frame.image.descriptor;
    written++;
    if (
      !rect.width ||
      !rect.height ||
      rect.left + rect.width > width ||
      rect.top + rect.height > height ||
      // The decoder uses JS number arrays, including an extra copy when
      // deinterlacing. Bound peak memory independently of animation length.
      rect.width * rect.height > 8 * 1024 * 1024 ||
      written > frameCount ||
      frame.image.data.minCodeSize < 1 ||
      frame.image.data.minCodeSize > 8
    )
      throw invalid;
    const left = Math.max(x, rect.left);
    const top = Math.max(y, rect.top);
    const w = Math.min(x + size, rect.left + rect.width) - left;
    const h = Math.min(y + size, rect.top + rect.height) - top;
    const delay = frame.gce?.delay;
    if (w <= 0 || h <= 0) {
      // Keep the delay even when the entire update is outside the selection.
      writer.addFrame(0, 0, 1, 1, [0], { delay, transparent: 0, palette: [0, 0] });
      continue;
    }
    const decoded = decompressFrame(frame, gif.gct, false);
    // Compact the crop into the existing array. Each source row is at or
    // beyond its destination. Only the cropped pixels reach the encoder.
    const pixels = decoded.pixels;
    for (let row = 0; row < h; row++) {
      const start = (row + top - rect.top) * rect.width + left - rect.left;
      pixels.copyWithin(row * w, start, start + w);
    }
    pixels.length = w * h;
    writer.addFrame(left - x, top - y, w, h, pixels, {
      delay,
      disposal: decoded.disposalType,
      transparent: decoded.transparentIndex,
      palette: rect.lct.exists ? palette(decoded.colorTable) : undefined
    });
    // Release the writer's larger JS number array as the animation grows.
    if (bytes.length >= 262144) {
      chunks.push(new Uint8Array(bytes));
      bytes.length = 0;
      writer.setOutputBufferPosition(0);
    }
  }
  if (written !== frameCount) throw invalid;
  writer.end();
  chunks.push(new Uint8Array(bytes));
  return new File(chunks, file.name, { type: 'image/gif' });
}
