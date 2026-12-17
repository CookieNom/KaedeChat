import { ascii, minimalExif, orientation } from './exif';

interface Range {
  start: number;
  end: number;
}

interface Box extends Range {
  kind: string;
}

const imageItems = new Set(['av01', 'hvc1', 'hev1', 'grid', 'iovl', 'iden', 'tmap']);
const metadataItems = new Set(['Exif', 'mime', 'uri ', 'xml ', 'XMP ']);
const privateBoxes = new Set([
  'uuid',
  'free',
  'skip',
  'udta',
  'xml ',
  'bxml',
  'Exif',
  'XMP ',
  'jumb',
  'udes',
  'altt',
  'name',
  'loci',
  'cprt',
  'kind',
  'keys',
  'ilst',
  'titl',
  'auth',
  'dscp',
  'albm',
  'perf',
  'yrrc'
]);

/**
 * HEIF and AVIF metadata lives in item extents, often interleaved with pixels
 * in mdat. Keep all absolute offsets, image properties (irot, imir, colr),
 * alpha items and animation tracks intact. Unsupported layouts fail closed.
 */
export function scrubIsoImage(bytes: Uint8Array): boolean {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const edits: Array<Range & { value?: Uint8Array }> = [];
  const extents: Array<Range & { type: string }> = [];
  const itemData: Box[] = [];
  let budget = 32768;

  function requireLayout(valid: boolean): asserts valid {
    if (!valid || --budget < 0) throw new RangeError('Unsupported image layout');
  }

  function boxes(start: number, end: number): Box[] {
    const result: Box[] = [];
    while (start < end) {
      requireLayout(start + 8 <= end);
      const kind = ascii(bytes, start + 4, 4);
      const size = view.getUint32(start);
      const payload = start + (size === 1 ? 16 : 8);
      const length = size === 1 ? Number(view.getBigUint64(start + 8)) : size || end - start;
      const next = start + length;
      requireLayout(next >= payload && next <= end);
      if (privateBoxes.has(kind)) {
        // Make private containers inert even when their previous type had children.
        edits.push({
          start: start + 4,
          end: start + 8,
          value: new Uint8Array([102, 114, 101, 101])
        });
        edits.push({ start: payload, end: next });
      } else {
        result.push({ kind, start: payload, end: next });
      }
      start = next;
    }
    return result;
  }

  function items(info: Box): Map<number, string> {
    const version = bytes[info.start];
    requireLayout(version === 0 || version === 1);
    const count = version ? view.getUint32(info.start + 4) : view.getUint16(info.start + 4);
    const entries = boxes(info.start + (version ? 8 : 6), info.end);
    requireLayout(count > 0 && entries.length === count);
    const types = new Map<number, string>();
    for (const { start, end, kind } of entries) {
      const v = bytes[start];
      requireLayout(kind === 'infe' && (v === 2 || v === 3));
      const id = v === 2 ? view.getUint16(start + 4) : view.getUint32(start + 4);
      const pos = start + (v === 2 ? 8 : 10);
      requireLayout(pos + 4 < end && !types.has(id) && view.getUint16(pos - 2) === 0);
      const type = ascii(bytes, pos, 4);
      requireLayout(imageItems.has(type) || metadataItems.has(type));
      types.set(id, type);
      // Optional user-provided item names can contain filenames or locations.
      const terminator = bytes.subarray(pos + 4, end).indexOf(0);
      requireLayout(terminator >= 0);
      // Metadata items can also carry a URI or MIME parameters after the name.
      if (metadataItems.has(type)) edits.push({ start: pos + 5 + terminator, end });
      if (terminator)
        edits.push({
          start: pos + 4,
          end: pos + 4 + terminator,
          value: new Uint8Array(terminator).fill(32)
        });
    }
    return types;
  }

  function locations(loc: Box, types: Map<number, string>, idat: Box | undefined, media: Box[]) {
    let pos = loc.start;
    function read(n: number): number {
      requireLayout(n <= 8 && pos + n <= loc.end);
      let value = 0;
      for (let i = 0; i < n; i++) value = value * 256 + bytes[pos++];
      requireLayout(Number.isSafeInteger(value));
      return value;
    }
    const version = read(4) >>> 24;
    requireLayout(version <= 2);
    const widths = read(2);
    const idSize = version === 2 ? 4 : 2;
    const count = read(idSize);
    requireLayout(count === types.size);
    for (let item = 0; item < count; item++) {
      const id = read(idSize);
      const type = types.get(id);
      requireLayout(type !== undefined);
      types.delete(id);
      const method = version ? read(2) : 0;
      requireLayout((method === 0 || (method === 1 && !!idat)) && read(2) === 0);
      const base = read((widths >> 4) & 15) + (method ? idat!.start : 0);
      const parts = read(2);
      requireLayout(parts > 0 && (parts === 1 || type !== 'Exif'));
      for (let part = 0; part < parts; part++) {
        if (version) read(widths & 15);
        const start = base + read(widths >>> 12);
        const end = start + read((widths >> 8) & 15);
        const containers = method ? [idat!] : media;
        requireLayout(
          end > start && containers.some((box) => start >= box.start && end <= box.end)
        );
        extents.push({ start, end, type });
        if (type === 'Exif') {
          const tiff = start + 4 + view.getUint32(start);
          requireLayout(tiff + 8 <= end && end - start >= 30);
          const value = orientation(bytes, tiff, end - tiff) ?? 1;
          // Four zero bytes give a TIFF offset of zero in a HEIF Exif item.
          edits.push({ start, end });
          edits.push({ start: start + 4, end: start + 30, value: minimalExif(value, false) });
        } else if (metadataItems.has(type)) {
          edits.push({ start, end });
        }
      }
    }
    requireLayout(pos === loc.end);
  }

  // A sequence usually shares its first sample with an iloc item. Resolve all
  // samples before clearing gaps so the remaining frames and alpha survive.
  function samples(table: Box, media: Box[]) {
    const children = boxes(table.start, table.end);
    const required = (...kinds: string[]) => {
      const found = children.filter((child) => kinds.includes(child.kind));
      requireLayout(found.length === 1 && found[0].start + 8 <= found[0].end);
      return found[0];
    };
    const descriptions = required('stsd');
    const codecs = boxes(descriptions.start + 8, descriptions.end);
    requireLayout(codecs.length === view.getUint32(descriptions.start + 4));
    for (const codec of codecs) {
      requireLayout(['av01', 'hvc1', 'hev1'].includes(codec.kind) && codec.start + 78 <= codec.end);
      // VisualSampleEntry has a fixed compressor name followed by codec boxes.
      edits.push({ start: codec.start + 42, end: codec.start + 74 });
      boxes(codec.start + 78, codec.end);
    }
    const offsets = required('stco', 'co64');
    const width = offsets.kind === 'stco' ? 4 : 8;
    const chunks = view.getUint32(offsets.start + 4);
    requireLayout(offsets.start + 8 + chunks * width === offsets.end);
    const mapping = required('stsc');
    const runs = view.getUint32(mapping.start + 4);
    requireLayout(runs > 0 && runs <= chunks && mapping.start + 8 + runs * 12 === mapping.end);
    const sizes = required('stsz');
    const fixed = view.getUint32(sizes.start + 4);
    const count = view.getUint32(sizes.start + 8);
    requireLayout(
      count >= chunks && count <= 900 && sizes.start + 12 + (fixed ? 0 : count * 4) === sizes.end
    );
    let sample = 0;
    let chunk = 1;
    for (let at = mapping.start + 8; at < mapping.end; at += 12) {
      requireLayout(view.getUint32(at) === chunk);
      const next = at + 12 === mapping.end ? chunks + 1 : view.getUint32(at + 12);
      const perChunk = view.getUint32(at + 4);
      const codec = codecs[view.getUint32(at + 8) - 1];
      requireLayout(next > chunk && next <= chunks + 1 && perChunk > 0 && !!codec);
      for (; chunk < next; chunk++) {
        const pos = offsets.start + 8 + (chunk - 1) * width;
        let start = width === 4 ? view.getUint32(pos) : Number(view.getBigUint64(pos));
        for (let i = 0; i < perChunk; i++) {
          requireLayout(sample < count);
          const end = start + (fixed || view.getUint32(sizes.start + 12 + sample * 4));
          requireLayout(end > start && media.some((box) => start >= box.start && end <= box.end));
          extents.push({ start, end, type: codec.kind });
          start = end;
          sample++;
        }
      }
    }
    requireLayout(sample === count);
  }

  try {
    const top = boxes(0, bytes.length);
    const media = top.filter((box) => box.kind === 'mdat');
    requireLayout(
      top[0]?.kind === 'ftyp' &&
        top[0].end - top[0].start >= 8 &&
        media.length > 0 &&
        media.length <= 64
    );
    const brand = ascii(bytes, top[0].start, 4);
    requireLayout(
      [
        'heic',
        'heix',
        'heim',
        'heis',
        'mif1',
        'msf1',
        'hevc',
        'hevx',
        'hevm',
        'hevs',
        'avif',
        'avis'
      ].includes(brand)
    );
    requireLayout(top.filter((box) => box.kind === 'meta').length === 1);
    function inspect(box: Box, depth: number) {
      requireLayout(depth <= 8);
      if (box.kind === 'meta') {
        requireLayout(view.getUint32(box.start) === 0);
        const children = boxes(box.start + 4, box.end);
        const single = (kind: string) => {
          const matches = children.filter((child) => child.kind === kind);
          requireLayout(matches.length <= 1);
          return matches[0];
        };
        const info = single('iinf');
        const loc = single('iloc');
        requireLayout(!!info && !!loc);
        const types = items(info);
        if (depth === 0)
          requireLayout(Array.from(types.values()).some((type) => imageItems.has(type)));
        const idat = single('idat');
        if (idat) itemData.push(idat);
        locations(loc, types, idat, media);
        for (const child of children) {
          if (['hdlr', 'iprp', 'dinf'].includes(child.kind)) inspect(child, depth + 1);
        }
      } else if (
        ['moov', 'trak', 'mdia', 'minf', 'dinf', 'iprp', 'ipco', 'edts'].includes(box.kind)
      ) {
        for (const child of boxes(box.start, box.end)) inspect(child, depth + 1);
      } else if (box.kind === 'stbl') {
        samples(box, media);
      } else if (box.kind === 'dref') {
        const refs = boxes(box.start + 8, box.end);
        requireLayout(refs.length === view.getUint32(box.start + 4));
        for (const ref of refs)
          requireLayout(
            ref.kind === 'url ' && ref.end - ref.start === 4 && view.getUint32(ref.start) === 1
          );
      } else if (['mvhd', 'tkhd', 'mdhd'].includes(box.kind)) {
        const version = bytes[box.start];
        const end = box.start + (version === 1 ? 20 : 12);
        requireLayout(version <= 1 && end <= box.end);
        // Creation and modification times precede the track id or timescale.
        edits.push({ start: box.start + 4, end });
      } else if (box.kind === 'hdlr') {
        requireLayout(
          box.start + 24 <= box.end &&
            ['vide', 'pict', 'auxv'].includes(ascii(bytes, box.start + 8, 4))
        );
        // The name follows twelve reserved bytes. Clear both.
        edits.push({ start: box.start + 12, end: box.end });
      } else if (depth === 0) requireLayout(['ftyp', 'mdat'].includes(box.kind));
    }
    for (const box of top) inspect(box, 0);
    extents.sort((a, b) => a.start - b.start);
    for (let i = 1; i < extents.length; i++) {
      // AVIF track metadata can repeat the top-level item references.
      const previous = extents[i - 1];
      const current = extents[i];
      requireLayout(
        previous.end <= current.start ||
          (previous.type === current.type &&
            previous.start === current.start &&
            previous.end === current.end)
      );
    }
    // Editors can leave old EXIF bytes in unreferenced portions of mdat.
    let index = 0;
    for (const { start, end } of [...media, ...itemData].sort((a, b) => a.start - b.start)) {
      let cursor = start;
      while (index < extents.length && extents[index].start < end) {
        const item = extents[index++];
        if (item.start < cursor) continue;
        bytes.fill(0, cursor, item.start);
        cursor = item.end;
      }
      bytes.fill(0, cursor, end);
    }
    for (const { start, end, value } of edits) {
      if (value) bytes.set(value, start);
      else bytes.fill(0, start, end);
    }
    return true;
  } catch (error) {
    if (error instanceof RangeError) return false;
    throw error;
  }
}
