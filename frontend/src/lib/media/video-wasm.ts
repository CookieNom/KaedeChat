// FFmpeg and dav1d run in a dedicated worker without filesystem, clock, network
// or environment access. WASI imports are libc's optional diagnostics.
export async function loadWasm<T extends { memory: WebAssembly.Memory; _initialize(): void }>(
  decoderUrl: string
) {
  const response = await fetch(decoderUrl);
  if (!response.ok) throw new Error('Decoder unavailable');
  const unavailable = () => 8; // EBADF
  const { instance } = await WebAssembly.instantiate(await response.arrayBuffer(), {
    env: { emscripten_notify_memory_growth: () => {} },
    wasi_snapshot_preview1: {
      fd_close: unavailable,
      fd_read: unavailable,
      fd_write: unavailable,
      fd_fdstat_get: unavailable,
      fd_seek: unavailable,
      clock_time_get: () => 52, // ENOSYS
      environ_sizes_get: (count: number, size: number) => {
        const view = new DataView(decoder.memory.buffer);
        view.setUint32(count, 0, true);
        view.setUint32(size, 0, true);
        return 0;
      },
      environ_get: () => 0
    }
  });
  const decoder = instance.exports as unknown as T;
  decoder._initialize();
  return decoder;
}

export interface Decoder {
  memory: WebAssembly.Memory;
  _initialize(): void;
  reserve_packet(length: number): number;
  decode_packet(length: number): number;
}

export function decodePacket(decoder: Decoder, data: Uint8Array) {
  const input = decoder.reserve_packet(data.byteLength);
  if (!input) throw new Error('Invalid packet size');
  new Uint8Array(decoder.memory.buffer, input, data.byteLength).set(data);
  const address = decoder.decode_packet(data.byteLength);
  if (!address) throw new Error('Invalid packet');
  const memory = decoder.memory.buffer;
  const length = new DataView(memory).getUint32(address, true);
  if (length > 16 + (1280 * 1280 * 3) / 2) throw new Error('Invalid frame size');
  const result = new Uint8Array(memory, address + 4, length).slice();
  return result;
}
