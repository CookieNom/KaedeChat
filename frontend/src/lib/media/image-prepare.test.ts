import { GifReader, GifWriter } from 'omggif';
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

  it('crops optimized GIF frames and keeps playback timing even for offscreen updates', async () => {
    const bytes: number[] = [];
    const gif = new GifWriter(bytes, 4, 2, { loop: 3, palette: [0xff0000, 0x0000ff] });
    gif.addFrame(0, 0, 4, 2, [0, 0, 1, 1, 0, 1, 0, 1], { delay: 10 });
    gif.addFrame(0, 0, 1, 1, [1], { delay: 20 });
    gif.addFrame(2, 1, 2, 1, [1, 0], {
      delay: 30,
      disposal: 2,
      transparent: 0,
      palette: [0, 0x00ff00]
    });
    gif.end();
    const file = new File([new Uint8Array(bytes)], 'profile.gif', { type: 'image/gif' });
    const result = await prepareImageForUpload(file, {
      maxWidth: 512,
      maxHeight: 512,
      cropAnimatedGif: true,
      crop: { x: 0.25, y: 0, width: 0.5, height: 1 }
    });
    expect(result.cropApplied).toBe(true);
    const output = new GifReader(new Uint8Array(await result.file.arrayBuffer()));
    expect([output.width, output.height, output.numFrames(), output.loopCount()]).toEqual([
      2, 2, 3, 3
    ]);
    expect([0, 1, 2].map((i) => output.frameInfo(i).delay)).toEqual([10, 20, 30]);
    expect(output.frameInfo(2)).toMatchObject({
      x: 1,
      y: 1,
      width: 1,
      height: 1,
      disposal: 2,
      transparent_index: 0
    });
    const pixels = new Uint8Array(16);
    output.decodeAndBlitFrameRGBA(0, pixels);
    output.decodeAndBlitFrameRGBA(1, pixels);
    output.decodeAndBlitFrameRGBA(2, pixels);
    expect([...pixels]).toEqual([255, 0, 0, 255, 0, 0, 255, 255, 0, 0, 255, 255, 0, 255, 0, 255]);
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

    const avatar = await prepareImageForUpload(source, {
      maxWidth: 512,
      maxHeight: 512,
      crop: { x: 0.5, y: 0.25, width: 0.25, height: 0.5 }
    });
    expect(avatar.cropApplied).toBe(true);
    expect(drawImage).toHaveBeenLastCalledWith(
      expect.anything(),
      500,
      125,
      250,
      250,
      0,
      0,
      250,
      250
    );
  });
});
