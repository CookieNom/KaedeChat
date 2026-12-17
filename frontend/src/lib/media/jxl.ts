import { ascii } from './exif';

// Read the codestream SizeHeader before loading the decoder. Accept one
// complete jxlc box or a bare codestream. Fragmented streams are unsupported.
// https://github.com/libjxl/libjxl/blob/main/lib/jxl/headers.cc
export function boundedJxl(bytes: Uint8Array) {
  let offset = 0;
  if (ascii(bytes, 4, 4) === 'JXL ') {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    let found = false;
    for (let i = 0; i < bytes.length;) {
      if (i + 8 > bytes.length) return false;
      const length = view.getUint32(i) || bytes.length - i;
      if (length < 8 || i + length > bytes.length) return false;
      const kind = ascii(bytes, i + 4, 4);
      if (kind === 'jxlp') return false;
      if (kind === 'jxlc') {
        if (found) return false;
        found = true;
        offset = i + 8;
      }
      i += length;
    }
    if (!found) return false;
  }
  if (bytes[offset] !== 255 || bytes[offset + 1] !== 10) return false;
  let pos = (offset + 2) * 8;
  function bits(count: number) {
    let value = 0;
    for (let i = 0; i < count; i++, pos++) value |= ((bytes[pos >> 3] >> (pos % 8)) & 1) << i;
    return value;
  }
  const small = bits(1);
  const dimension = () => (small ? (bits(5) + 1) * 8 : bits([9, 13, 18, 30][bits(2)]) + 1);
  const height = dimension();
  const ratio = bits(3);
  const width = ratio
    ? Math.floor(height * [0, 1, 1.2, 4 / 3, 1.5, 16 / 9, 1.25, 2][ratio])
    : dimension();
  return pos <= bytes.length * 8 && width <= 16384 && height <= 16384 && width * height <= 16000000;
}

// Preserve codestream bytes and box lengths. Decline unknown and compressed
// boxes rather than passing through hidden EXIF or reconstruction metadata.
export function scrubJxl(bytes: Uint8Array) {
  if (!boundedJxl(bytes)) return false;
  // A bare stream has no trusted end offset. Upload a fresh PNG instead.
  if (bytes[0] === 255) return false;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  for (let pos = 0; pos < bytes.length;) {
    const len = view.getUint32(pos) || bytes.length - pos;
    const kind = ascii(bytes, pos + 4, 4);
    if (['Exif', 'xml ', 'free', 'jumb'].includes(kind)) {
      bytes.set([102, 114, 101, 101], pos + 4);
      bytes.fill(0, pos + 8, pos + len);
    } else if (kind === 'colr') {
      const type = ascii(bytes, pos + 8, 4);
      if (type === 'nclx') {
        if (len !== 19) return false;
      } else if (
        !['prof', 'rICC'].includes(type) ||
        len < 144 ||
        view.getUint32(pos + 12) !== len - 12 ||
        ascii(bytes, pos + 48, 4) !== 'acsp'
      )
        return false;
    } else if (!['JXL ', 'ftyp', 'jxll', 'jxlc'].includes(kind)) return false;
    pos += len;
  }
  return true;
}
