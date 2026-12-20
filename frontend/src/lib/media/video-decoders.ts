import {
  CustomVideoDecoder,
  CustomAudioDecoder,
  MP4,
  QTFF,
  WEBM,
  MATROSKA,
  MPEG_TS,
  VideoSample,
  AudioSample,
  AudioBufferSink,
  type InputAudioTrack,
  registerDecoder,
  type EncodedPacket,
  type VideoCodec,
  type AudioCodec
} from 'mediabunny';
import { nativeInvoke, nativeInvokeBytes } from '$lib/platform/native';
import { supportsHardware, VideoPacing } from './video-playback';

export const supportedVideoFormats = [MP4, QTFF, WEBM, MATROSKA, MPEG_TS];

// Wire order is shared with desktop/tool/hevc/decoder.c.
const codecIds = [
  'hevc',
  'avc',
  'av1',
  'vp8',
  'vp9',
  'prores',
  'mpeg4',
  'mpeg2video',
  'wmv1',
  'wmv2',
  'wmv3',
  'vc1',
  'h263',
  'aac',
  'opus',
  'vorbis',
  'ac3',
  'eac3',
  'mp3',
  'flac'
];
let native = false;
let hevcPlugin = false;
export function hasNativeDecoder() {
  return native;
}
// A host can have two copies of Mediabunny (for example, a dev bundle).
// Register an explicit fallback when hevc.js was not visible to this copy.
export function enableHevcFallback() {
  if (!hevcPlugin) return;
  hevcPlugin = false;
  registerDecoder(HevcFallback);
}
let registration: Promise<void> | undefined;
export function registerVideoDecoders() {
  return (registration ??= register());
}
async function register() {
  native =
    typeof window !== 'undefined' &&
    !!window.__TAURI__?.core &&
    (await nativeInvoke<boolean>('native_hevc_available').catch(() => false));
  registerDecoder(SoftwareVideo);
  registerDecoder(SoftwareAudio);
  if (!native && typeof VideoFrame !== 'undefined') {
    // The plugin registers globally and cannot yield to a hardware sink once
    // it claims a profile. Keep it off browsers with HEVC acceleration and
    // use the bundled FFmpeg fallback for their unsupported streams.
    if (
      (await supportsHardware({ codec: 'hvc1.1.6.L93.B0' })) ||
      (await supportsHardware({ codec: 'hvc1.2.4.L93.B0' }))
    )
      return;
    try {
      const { registerHevcDecoder } = await import('@hevcjs/mediabunny-plugin');
      await registerHevcDecoder({ workerUrl: '/hevc/decode-worker.js' });
      hevcPlugin = true;
    } catch {
      // The bundled FFmpeg worker can also handle SDR HEVC.
    }
  }
}

// Mediabunny serializes requests within each track. Audio and video use
// independent decoder instances, owned by the sink for its lifetime.
export class Session {
  private readonly id = crypto.getRandomValues(new Uint32Array(1))[0];
  private worker?: Worker;
  private useNative = native;
  private closed = false;
  private pacing?: VideoPacing;
  private activeMs = 0;
  constructor(private emit: (data: Uint8Array, a: number, b: number, pts: number) => void) {}
  async init(codec: string, config: VideoDecoderConfig | AudioDecoderConfig) {
    const extra = config.description;
    if ((extra?.byteLength ?? 0) > (16 << 20) - 12)
      throw new Error('Invalid decoder configuration');
    const payload = new Uint8Array(12 + (extra?.byteLength ?? 0));
    const header = new DataView(payload.buffer);
    payload[0] = codecIds.indexOf(codec);
    if ('sampleRate' in config) {
      header.setUint32(4, config.sampleRate, true);
      header.setUint32(8, config.numberOfChannels, true);
    } else {
      // Mediabunny preserves HDR identifiers that older DOM typings omit.
      const space = config.colorSpace as
        | { transfer?: string; primaries?: string; matrix?: string }
        | undefined;
      payload[1] =
        space?.transfer === 'pq'
          ? 16
          : space?.transfer === 'hlg'
            ? 18
            : space?.transfer === 'bt709'
              ? 1
              : 2;
      payload[2] = space?.primaries === 'bt2020' ? 9 : space?.primaries === 'bt709' ? 1 : 2;
      payload[3] = space?.matrix === 'bt2020-ncl' ? 9 : space?.matrix === 'bt709' ? 1 : 2;
      header.setUint32(4, config.codedWidth ?? 0, true);
      header.setUint32(8, config.codedHeight ?? 0, true);
    }
    if (extra)
      payload.set(
        ArrayBuffer.isView(extra)
          ? new Uint8Array(extra.buffer, extra.byteOffset, extra.byteLength)
          : new Uint8Array(extra),
        12
      );
    if (!('sampleRate' in config)) this.pacing = new VideoPacing();
    return this.start(
      payload,
      'hardwareAcceleration' in config && config.hardwareAcceleration === 'prefer-software'
    );
  }
  async start(payload: Uint8Array<ArrayBuffer>, software = false) {
    if (this.useNative) {
      try {
        // Native helper flags. Keep the worker's wire ID unchanged.
        const header = payload.slice();
        header[0] |= 0x40;
        if (software) header[0] |= 0x80;
        await this.send(0, header);
        return;
      } catch {
        // A missing, outdated or busy sidecar must not disable playback.
        this.useNative = false;
      }
    }
    if (this.closed) return;
    this.worker = new Worker(new URL('./video-decoder.worker.ts', import.meta.url), {
      type: 'module'
    });
    await this.send(0, payload);
  }
  private async request(op: number, payload: Uint8Array<ArrayBuffer>) {
    if (this.useNative) {
      const request = new Uint8Array(5 + payload.length);
      request[0] = op;
      new DataView(request.buffer).setUint32(1, this.id, true);
      request.set(payload, 5);
      const reply = await nativeInvokeBytes<ArrayBuffer | Uint8Array | number[]>(
        'native_hevc_packet',
        request
      );
      return reply instanceof Uint8Array ? reply : new Uint8Array(reply);
    }
    const worker = this.worker;
    if (!worker) throw new Error('Decoder closed');
    return new Promise<Uint8Array>((resolve, reject) => {
      const fail = () => {
        clearTimeout(timer);
        worker.terminate();
        this.worker = undefined;
        reject(new Error('Video decoding failed'));
      };
      const timer = setTimeout(fail, op === 0 ? 30000 : 10000);
      worker.onerror = fail;
      worker.onmessage = ({ data }: MessageEvent<Uint8Array | null>) => {
        clearTimeout(timer);
        if (data) resolve(data);
        else fail();
      };
      worker.postMessage(payload, [payload.buffer]);
    });
  }
  private async send(op: number, payload = new Uint8Array()) {
    const measure = this.useNative && this.pacing && (op === 1 || op === 4);
    const start = measure ? performance.now() : 0;
    const reply = await this.request(op, payload);
    if (measure) this.activeMs += performance.now() - start;
    if (!reply.length) return false;
    const view = new DataView(reply.buffer, reply.byteOffset, reply.byteLength);
    const widthOrRate = view.getUint32(0, true);
    const pts = Number(view.getBigInt64(8, true));
    if (measure) {
      this.pacing?.observe(pts, this.activeMs);
      this.activeMs = 0;
    }
    this.emit(reply.subarray(16), widthOrRate & 0x7fffffff, view.getUint32(4, true), pts);
    return !(widthOrRate & 0x80000000);
  }
  async decode(packet: Pick<EncodedPacket, 'timestamp' | 'data'>) {
    const header = this.useNative ? 9 : 8;
    if (packet.data.length > (16 << 20) - header) throw new Error('Invalid packet size');
    const payload = new Uint8Array(header + packet.data.length);
    new DataView(payload.buffer).setBigInt64(0, BigInt(Math.round(packet.timestamp * 1e6)), true);
    if (this.useNative) payload[8] = this.pacing?.tier ?? 0;
    payload.set(packet.data, header);
    let more = await this.send(1, payload);
    while (more && !this.closed) more = await this.send(4, Uint8Array.of(0));
  }
  async flush() {
    while (await this.send(2)) {
      /* drain reordered frames */
    }
  }
  async close() {
    if (this.closed) return;
    this.closed = true;
    if (this.useNative) await this.send(3);
    this.worker?.terminate();
    this.worker = undefined;
  }
}

// Older WebViews may lack VideoFrame entirely. Keep the raw I420 fast path
// where available and draw limited-range BT.709 through a 2D canvas elsewhere.
export function softwareFrame(
  data: Uint8Array,
  codedWidth: number,
  codedHeight: number,
  timestamp: number,
  duration?: number
) {
  if (typeof VideoFrame !== 'undefined') {
    const format = {
      format: 'I420',
      codedWidth,
      codedHeight,
      colorSpace: { matrix: 'bt709', transfer: 'bt709', primaries: 'bt709', fullRange: false }
    } as const;
    // The worker and native helper each return one exclusively owned buffer
    // per picture. Hand it straight to WebCodecs instead of copying it into
    // a sample and constructing a second frame on the rendering thread.
    const init = {
      ...format,
      timestamp: Math.round(timestamp * 1e6),
      duration: duration ? Math.round(duration * 1e6) : undefined,
      transfer: [data.buffer]
    };
    let frame: VideoFrame;
    try {
      frame = new VideoFrame(data, init);
    } catch (error) {
      // Some WebViews reject transfers of bridge-managed buffers.
      if (!data.byteLength) throw error;
      return new VideoSample(data, { ...format, timestamp, duration });
    }
    return new VideoSample(frame, { timestamp, duration });
  }
  const canvas =
    typeof document === 'undefined'
      ? new OffscreenCanvas(codedWidth, codedHeight)
      : document.createElement('canvas');
  canvas.width = codedWidth;
  canvas.height = codedHeight;
  const context = canvas.getContext('2d') as
    | CanvasRenderingContext2D
    | OffscreenCanvasRenderingContext2D;
  const image = context.createImageData(codedWidth, codedHeight);
  const area = codedWidth * codedHeight;
  for (let y = 0; y < codedHeight; y++) {
    for (let x = 0; x < codedWidth; x++) {
      const pos = y * codedWidth + x;
      const uv = area + (y >> 1) * (codedWidth >> 1) + (x >> 1);
      const luma = 1.164 * (data[pos] - 16),
        u = data[uv] - 128,
        v = data[uv + area / 4] - 128;
      image.data[pos * 4] = luma + 1.793 * v;
      image.data[pos * 4 + 1] = luma - 0.213 * u - 0.533 * v;
      image.data[pos * 4 + 2] = luma + 2.112 * u;
      image.data[pos * 4 + 3] = 255;
    }
  }
  context.putImageData(image, 0, 0);
  return new VideoSample(canvas, { timestamp, duration });
}
class SoftwareVideo extends CustomVideoDecoder {
  static supports(codec: VideoCodec, config: VideoDecoderConfig) {
    // Custom decoders otherwise take precedence over the platform decoder.
    if (config.hardwareAcceleration === 'prefer-hardware') return false;
    if (config.hardwareAcceleration === 'prefer-software') return codecIds.includes(codec);
    // hevc.js handles standard 8-bit SDR. Use FFmpeg for Main 10, HDR
    // and other profiles to preserve precision until tone mapping.
    if (
      hevcPlugin &&
      codec === 'hevc' &&
      /^(hvc1|hev1)\.1\./i.test(config.codec) &&
      !['pq', 'hlg'].includes(config.colorSpace?.transfer ?? '') &&
      String(config.colorSpace?.primaries) !== 'bt2020'
    )
      return false;
    return codecIds.includes(codec);
  }
  private durations = new Map<number, number>();
  private session = new Session((data, codedWidth, codedHeight, pts) => {
    this.onSample(softwareFrame(data, codedWidth, codedHeight, pts / 1e6, this.durations.get(pts)));
    this.durations.delete(pts);
  });
  init() {
    return this.session.init(this.codec, this.config);
  }
  decode(packet: EncodedPacket) {
    // Pacing can omit intermediate outputs. Bound unmatched timestamps while
    // retaining enough entries for reordered pictures.
    if (this.durations.size >= 128) this.durations.delete(this.durations.keys().next().value!);
    this.durations.set(Math.round(packet.timestamp * 1e6), packet.duration);
    return this.session.decode(packet);
  }
  flush() {
    return this.session.flush();
  }
  close() {
    return this.session.close();
  }
}
class HevcFallback extends SoftwareVideo {
  static supports(codec: VideoCodec, config: VideoDecoderConfig) {
    return codec === 'hevc' && config.hardwareAcceleration !== 'prefer-hardware';
  }
}
// Custom decoders take precedence over WebCodecs. Opt out only for the
// specific track we probed. A demuxer returning fresh config objects simply
// retains the original FFmpeg path.
const browserAudio = new WeakSet<AudioDecoderConfig>();

export async function playbackAudio(track: InputAudioTrack, signal: AbortSignal) {
  const sink = new AudioBufferSink(track);
  if (typeof AudioDecoder === 'undefined') return sink;
  const config = await track.getDecoderConfig().catch(() => null);
  if (!config || !codecIds.includes((await track.getCodec()) ?? '')) return sink;
  try {
    if (!(await AudioDecoder.isConfigSupported(config)).supported) return sink;
  } catch {
    return sink;
  }
  browserAudio.add(config);
  return {
    async *buffers(at: number) {
      if (!browserAudio.has(config)) {
        yield* sink.buffers(at);
        return;
      }
      let last = -Infinity;
      try {
        for await (const sample of sink.buffers(at)) {
          last = sample.timestamp;
          yield sample;
        }
        if (last !== -Infinity) return;
      } catch (error) {
        if (!browserAudio.has(config)) throw error;
      }
      // A browser may accept a codec but reject the bitstream at runtime.
      signal.throwIfAborted();
      browserAudio.delete(config);
      for await (const sample of sink.buffers(Math.max(at, last))) {
        if (sample.timestamp > last) yield sample;
      }
    }
  };
}

class SoftwareAudio extends CustomAudioDecoder {
  static supports(codec: AudioCodec, config: AudioDecoderConfig) {
    return !browserAudio.has(config) && codecIds.includes(codec);
  }
  private session = new Session((data, sampleRate, numberOfChannels, pts) => {
    this.onSample(
      new AudioSample({ data, format: 'f32', sampleRate, numberOfChannels, timestamp: pts / 1e6 })
    );
  });
  init() {
    return this.session.init(this.codec, this.config);
  }
  decode(packet: EncodedPacket) {
    return this.session.decode(packet);
  }
  flush() {
    return this.session.flush();
  }
  close() {
    return this.session.close();
  }
}
