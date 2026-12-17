import 'dart:typed_data';

typedef _Box = ({String type, int start, int end});

/// HEIC and AVIF use the same item-location tables. Erase descriptive
/// metadata while preserving compressed images, transforms, colour profiles,
/// animation and all file offsets intact. Upload tickets commit to byte length.
void stripHeifMetadata(Uint8List bytes) {
  const invalid = FormatException('Unsupported image metadata layout.');
  final data = ByteData.sublistView(bytes);
  int read(int at, int width, int end) {
    if (at < 0 || at + width > end) throw invalid;
    final value = switch (width) {
      0 => 0,
      1 => data.getUint8(at),
      2 => data.getUint16(at),
      4 => data.getUint32(at),
      8 => data.getUint64(at),
      _ => throw invalid,
    };
    if (value < 0) throw invalid;
    return value;
  }

  String tag(int at, int end) {
    if (at + 4 > end) throw invalid;
    return String.fromCharCodes(bytes, at, at + 4);
  }

  Iterable<_Box> boxes(int at, int end) sync* {
    var count = 0;
    while (at < end) {
      if (++count > 65536) throw invalid;
      final size = read(at, 4, end);
      final type = tag(at + 4, end);
      final length = size == 1
          ? read(at + 8, 8, end)
          : size == 0
              ? end - at
              : size;
      final header = size == 1 ? 16 : 8;
      if (length < header || length > end - at) throw invalid;
      yield (type: type, start: at + header, end: at + length);
      at += length;
    }
    if (at != end) throw invalid;
  }

  final top = boxes(0, bytes.length).toList();
  final media = top.where((box) => box.type == 'mdat').toList();
  final metas = top.where((box) => box.type == 'meta');
  if (metas.length != 1 || media.length > 256) throw invalid;
  final ranges = <(int, int, bool)>[];
  void scrubItems(_Box meta) {
    final entries = boxes(meta.start + 4, meta.end).toList();
    _Box one(String name) {
      final matches = entries.where((box) => box.type == name);
      if (matches.length != 1) throw invalid;
      return matches.single;
    }

    final info = one('iinf');
    final countWidth = read(info.start, 1, info.end) == 0 ? 2 : 4;
    final metadata = <int, bool>{};
    final expected = read(info.start + 4, countWidth, info.end);
    for (final item in boxes(info.start + 4 + countWidth, info.end)) {
      if (item.type != 'infe') throw invalid;
      final width = switch (read(item.start, 1, item.end)) {
        2 => 2,
        3 => 4,
        _ => throw invalid,
      };
      final type = tag(item.start + 6 + width, item.end);
      final id = read(item.start + 4, width, item.end);
      if (metadata.containsKey(id)) throw invalid;
      metadata[id] =
          const {'Exif', 'mime', 'xml ', 'uri ', 'XMP '}.contains(type);
      // The null-terminated item name can be a local filename. Leave the MIME
      // descriptor in place, without changing the length of the name.
      final start = item.start + 10 + width;
      if (start >= item.end) throw invalid;
      var end = start;
      while (end < item.end && bytes[end] != 0) {
        end++;
      }
      if (end == item.end) throw invalid;
      bytes.fillRange(start, end, 32);
      if (type == 'uri ') bytes.fillRange(end + 1, item.end, 0);
    }
    if (metadata.length != expected) throw invalid;
    late final inlineData = one('idat');
    final locations = one('iloc');
    var cursor = locations.start;
    int take(int width) {
      final value = read(cursor, width, locations.end);
      cursor += width;
      return value;
    }

    final version = take(1);
    if (version > 2) throw invalid;
    cursor += 3;
    final extentSizes = take(1);
    final baseSizes = take(1);
    final width = version < 2 ? 2 : 4;
    final count = take(width);
    if (count > 65536) throw invalid;
    var extents = 0;

    for (var i = 0; i < count; i++) {
      final id = take(width);
      final construction = version == 0 ? 0 : take(2) & 15;
      final reference = take(2);
      final base = take(baseSizes >> 4);
      final parts = take(2);
      extents += parts;
      if (extents > 65536) throw invalid;
      final erase = metadata.remove(id);
      if (erase == null || construction > 1 || reference != 0 || parts == 0) {
        throw invalid;
      }
      final inline = construction == 1 ? inlineData : null;
      for (var j = 0; j < parts; j++) {
        if (version != 0) take(baseSizes & 15);
        final offset = take(extentSizes >> 4);
        final length = take(extentSizes & 15);

        if (base > bytes.length || offset > bytes.length || length == 0) {
          throw invalid;
        }
        final start = (inline?.start ?? 0) + base + offset;
        if (!(inline == null ? media : [inline])
            .any((box) => start >= box.start && length <= box.end - start)) {
          throw invalid;
        }
        ranges.add((start, start + length, erase));
      }
    }
    if (metadata.isNotEmpty || cursor != locations.end) throw invalid;
  }

  // Walk image properties and animation tracks as well as top-level items.
  // Metadata tracks may reference arbitrary samples in mdat. Reject them
  // instead of partially erasing them or damaging a video track.
  var remaining = 65536;
  void inspect(_Box box, int depth) {
    if (depth > 12 || --remaining < 0) throw invalid;
    final start = box.start;
    final end = box.end;
    switch (box.type) {
      case 'meta':
        final entries = boxes(start + 4, end).toList();
        if (depth == 0 ||
            entries
                .any((child) => child.type == 'iinf' || child.type == 'iloc')) {
          scrubItems(box);
        }
        for (final child in entries) {
          inspect(child, depth + 1);
        }
      case 'moov':
      case 'trak':
      case 'mdia':
      case 'minf':
      case 'stbl':
      case 'iprp':
      case 'ipco':
        for (final child in boxes(start, end)) {
          inspect(child, depth + 1);
        }
      case 'hdlr':
        if (start + 24 > end ||
            !const {'vide', 'pict', 'auxv'}.contains(tag(start + 8, end))) {
          throw invalid;
        }
        bytes.fillRange(start + 24, end, 0);
      case 'mvhd':
      case 'tkhd':
      case 'mdhd':
        final version = read(start, 1, end);
        final timeEnd = start + (version == 1 ? 20 : 12);
        if (version > 1 || timeEnd > end) throw invalid;
        bytes.fillRange(start + 4, timeEnd, 0);
      case 'udes':
      case 'altt':
        if (start + 4 > end) throw invalid;
        bytes.fillRange(start + 4, end, 0);
      case 'free':
      case 'skip':
      case 'udta':
      case 'uuid':
      case 'xml ':
      case 'bxml':
      case 'XMP ':
      case 'name':
      case 'ilst':
        bytes.fillRange(start, end, 0);
    }
  }

  for (final box in top) {
    inspect(box, 0);
  }
  ranges.sort((a, b) => a.$1.compareTo(b.$1));
  (int, int, bool)? previous;
  for (final range in ranges) {
    if (previous == range) continue;
    final (start, end, erase) = range;
    if (previous != null && start < previous.$2) throw invalid;
    if (erase) bytes.fillRange(start, end, 0);
    previous = range;
  }
}
