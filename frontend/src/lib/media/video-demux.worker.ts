import demuxUrl from './video-demux.wasm?url';
import { loadWasm } from './video-wasm';

interface Demux {
  memory: WebAssembly.Memory;
  _initialize(): void;
  reserve_file(size: number): number;
  open_file(): number;
  stream_config(audio: number): number;
  next_packet(): number;
}

export interface LegacyTrack {
  config: Uint8Array<ArrayBuffer>;
  packets: { data: Uint8Array; timestamp: number; key: boolean }[];
}
export interface LegacyFile {
  video: LegacyTrack;
  audio: LegacyTrack | null;
  duration: number;
}

async function read(file: ArrayBuffer): Promise<LegacyFile> {
  const demux = await loadWasm<Demux>(demuxUrl);
  const input = demux.reserve_file(file.byteLength);
  if (!input) throw new Error('Unsupported file size');
  new Uint8Array(demux.memory.buffer, input, file.byteLength).set(new Uint8Array(file));
  if (!demux.open_file()) throw new Error('Unknown container');
  const stream = (kind: number): LegacyTrack | null => {
    const ptr = demux.stream_config(kind);
    if (!ptr) return null;
    const memory = demux.memory.buffer;
    const size = new DataView(memory).getUint32(ptr, true);
    return { config: new Uint8Array(memory, ptr + 4, size).slice(), packets: [] };
  };
  const video = stream(0),
    audio = stream(1);
  if (!video) throw new Error('No playable video');
  // Group all packets in one transferable allocation. Demuxed bytes may
  // exceed the input size slightly when a parser restores framing.
  const data = new Uint8Array(file.byteLength + (1 << 20));
  let offset = 0,
    start = Infinity,
    end = -Infinity;
  for (let count = 0; ; count++) {
    const ptr = demux.next_packet();
    if (!ptr) break;
    if (ptr === 1 || count > 100000) throw new Error('Invalid packet stream');
    const memory = demux.memory.buffer;
    const view = new DataView(memory, ptr, 32);
    const track = view.getUint32(0, true) ? audio : video;
    const key = !!view.getUint32(4, true);
    const timestamp = Number(view.getBigInt64(8, true)) / 1e6;
    const duration = Number(view.getBigInt64(16, true)) / 1e6;
    const address = view.getUint32(24, true),
      size = view.getUint32(28, true);
    if (!track || offset + size > data.length) throw new Error('Exceeded packet budget');
    data.set(new Uint8Array(memory, address, size), offset);
    track.packets.push({ data: data.subarray(offset, offset + size), timestamp, key });
    offset += size;
    start = Math.min(start, timestamp);
    end = Math.max(end, timestamp + duration);
  }
  if (!video.packets.length || end <= start || end - start > 4 * 3600)
    throw new Error('Invalid video duration');
  for (const track of [video, audio]) {
    if (track) for (const packet of track.packets) packet.timestamp -= start;
  }
  return { video, audio: audio?.packets.length ? audio : null, duration: end - start };
}

self.onmessage = async ({ data }: MessageEvent<ArrayBuffer>) => {
  const result = await read(data).catch(() => null);
  self.postMessage(result, { transfer: result ? [result.video.packets[0].data.buffer] : [] });
};
