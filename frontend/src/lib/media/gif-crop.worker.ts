import { cropGif } from './gif-crop';
import type { NormalizedCrop } from './crop';

type CropRequest = { file: File; crop: NormalizedCrop; frameCount: number };

self.onmessage = async ({ data }: MessageEvent<CropRequest>) => {
  try {
    self.postMessage(await cropGif(data.file, data.crop, data.frameCount));
  } catch {
    self.postMessage(null);
  }
};
