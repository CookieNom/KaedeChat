import { afterEach, describe, expect, it, vi } from 'vitest';

import { formatByteLimit, inspectImageAnimation, prepareImageForUpload } from './image-prepare';

function buildGif(frameDelaysCs: number[]): Uint8Array<ArrayBuffer> {
  const bytes: number[] = [
    // GIF89a header + 1x1 logical screen descriptor (no global color table)
    0x47, 0x49, 0x46, 0x38, 0x39, 0x61, 0x01, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00
  ];
  for (const delayCs of frameDelaysCs) {
    // Graphic Control Extension
    bytes.push(0x21, 0xf9, 0x04, 0x00, delayCs & 0xff, (delayCs >> 8) & 0xff, 0x00, 0x00);
    // Image Descriptor (1x1) + minimal LZW block
    bytes.push(0x2c, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0x02, 0x01, 0x00, 0x00);
  }
  bytes.push(0x3b);
  return new Uint8Array(bytes);
}

describe('image-prepare', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('formats MiB and KiB limits clearly', () => {
    expect(formatByteLimit(5 * 1024 * 1024)).toBe('5 MiB');
    expect(formatByteLimit(256 * 1024)).toBe('256 KiB');
    expect(formatByteLimit(1.5 * 1024 * 1024)).toBe('1.5 MiB');
  });

  it('detects animated GIF duration and rejects GIFs over 30 seconds', async () => {
    const shortGif = new File([buildGif([50, 50, 100])], 'short.gif', { type: 'image/gif' });
    const shortInfo = await inspectImageAnimation(shortGif, 'image/gif');
    expect(shortInfo).toEqual({ animated: true, frameCount: 3, durationMs: 2000 });

    const preparedShort = await prepareImageForUpload(shortGif, { maxWidth: 256, maxHeight: 256 });
    expect(preparedShort.animated).toBe(true);
    expect(preparedShort.contentType).toBe('image/gif');
    expect(preparedShort.file).toBe(shortGif);

    const longGif = new File([buildGif([1600, 1600])], 'long.gif', { type: 'image/gif' });
    await expect(prepareImageForUpload(longGif, { maxWidth: 256, maxHeight: 256 })).rejects.toThrow(
      '30 seconds'
    );
  });

  it('converts static JPEG images to compressed PNG files and uses the new size', async () => {
    const jpegBytes = new Uint8Array(1024);
    jpegBytes.set([0xff, 0xd8, 0xff, 0xe0, 0, 16, 0x4a, 0x46, 0x49, 0x46, 0, 1]);
    const source = new File([jpegBytes], 'photo.jpg', { type: 'image/jpeg' });
    const compressedPngBytes = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13]);
    const drawImage = vi.fn();
    const clearRect = vi.fn();

    vi.stubGlobal(
      'createImageBitmap',
      vi.fn(async () => ({ width: 1000, height: 500, close: vi.fn() }))
    );
    vi.stubGlobal(
      'OffscreenCanvas',
      class {
        width: number;
        height: number;
        constructor(width: number, height: number) {
          this.width = width;
          this.height = height;
        }
        getContext() {
          return {
            imageSmoothingEnabled: false,
            imageSmoothingQuality: 'low',
            clearRect,
            drawImage
          };
        }
        async convertToBlob() {
          return new Blob([compressedPngBytes], { type: 'image/png' });
        }
      }
    );

    const prepared = await prepareImageForUpload(source, {
      maxWidth: 320,
      maxHeight: 320,
      fit: 'square'
    });
    expect(prepared.convertedToPng).toBe(true);
    expect(prepared.cropApplied).toBe(true);
    expect(prepared.contentType).toBe('image/png');
    expect(prepared.file.name).toBe('photo.png');
    expect(prepared.file.type).toBe('image/png');
    expect(prepared.file.size).toBe(compressedPngBytes.length);
    expect(drawImage).toHaveBeenCalledWith(expect.anything(), 0, 0, 1000, 500, 0, 80, 320, 160);
  });
});
