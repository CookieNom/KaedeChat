import jxlUrl from '@jsquash/jxl/codec/dec/jxl_dec.wasm?url';
async function decode({ file, jxl }: { file: Blob; jxl: boolean }) {
  if (jxl) {
    const { default: decodeJxl, init } = await import('@jsquash/jxl/decode.js');
    await init({ locateFile: () => jxlUrl });
    return createImageBitmap(await decodeJxl(await file.arrayBuffer()));
  }
  const worker = new Worker('/hevc/heic-worker.js');
  try {
    const buffer = await file.arrayBuffer();
    const image = await new Promise<ImageData>((resolve, reject) => {
      worker.onerror = reject;
      worker.onmessage = ({ data }) =>
        data.imageData ? resolve(data.imageData) : reject(new Error('Invalid HEIC'));
      worker.postMessage({ id: 'photo', buffer }, [buffer]);
    });
    return await createImageBitmap(image);
  } finally {
    worker.terminate();
  }
}

self.onmessage = async ({
  data
}: MessageEvent<{ file: Blob; jxl: boolean; originalSize?: boolean }>) => {
  try {
    const image = await decode(data);
    try {
      const scale = data.originalSize ? 1 : Math.min(1, 4096 / Math.max(image.width, image.height));
      const canvas = new OffscreenCanvas(
        Math.max(1, Math.round(image.width * scale)),
        Math.max(1, Math.round(image.height * scale))
      );
      canvas.getContext('2d')!.drawImage(image, 0, 0, canvas.width, canvas.height);
      self.postMessage(await canvas.convertToBlob({ type: 'image/png' }));
    } finally {
      image.close();
    }
  } catch {
    self.postMessage(null);
  }
};
