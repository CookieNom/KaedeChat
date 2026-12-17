import { loadWasm, decodePacket, type Decoder } from './video-wasm';
import decoderUrl from './video-decoder.wasm?url';

const loading = loadWasm<Decoder>(decoderUrl);
self.onmessage = async ({ data }: MessageEvent<Uint8Array>) => {
  try {
    const decoder = await loading;
    const result = decodePacket(decoder, data);
    self.postMessage(result, { transfer: [result.buffer] });
  } catch {
    self.postMessage(null);
  }
};
