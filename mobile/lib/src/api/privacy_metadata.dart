import 'dart:io';
import 'dart:isolate';
import 'dart:typed_data';

const _imageTypes = <String>{
  'image/jpeg',
  'image/png',
  'image/webp',
  'image/gif',
};

const _maxAnimationFrames = 900;
const _maxAnimationDurationMs = 30000;

const _pngSafeChunks = <String>{
  'IHDR',
  'PLTE',
  'IDAT',
  'IEND',
  'tRNS',
  'gAMA',
  'cHRM',
  'sRGB',
  'iCCP',
  'cICP',
  'mDCV',
  'cLLI',
  'sBIT',
  'bKGD',
  'pHYs',
  'sPLT',
  'hIST',
  'acTL',
  'fcTL',
  'fdAT',
};

const _webpSafeChunks = <String>{
  'VP8 ',
  'VP8L',
  'VP8X',
  'ALPH',
  'ANIM',
  'ANMF',
  'ICCP',
};

const _webpAnmfSafeSubChunks = <String>{
  'ALPH',
  'VP8 ',
  'VP8L',
};

String _normalizeContentType(String contentType) =>
    contentType.split(';').first.trim().toLowerCase();

String? _detectedImageType(List<int> bytes) {
  if (bytes.length >= 3 &&
      bytes[0] == 0xff &&
      bytes[1] == 0xd8 &&
      bytes[2] == 0xff) {
    return 'image/jpeg';
  }
  const png = <int>[137, 80, 78, 71, 13, 10, 26, 10];
  if (bytes.length >= 8 &&
      png.asMap().entries.every((entry) => bytes[entry.key] == entry.value)) {
    return 'image/png';
  }
  if (bytes.length >= 12 &&
      String.fromCharCodes(bytes.sublist(0, 4)) == 'RIFF' &&
      String.fromCharCodes(bytes.sublist(8, 12)) == 'WEBP') {
    return 'image/webp';
  }
  if (bytes.length >= 6 &&
      <String>{'GIF87a', 'GIF89a'}
          .contains(String.fromCharCodes(bytes.sublist(0, 6)))) {
    return 'image/gif';
  }
  return null;
}

String _ascii(Uint8List bytes, int offset, int length) =>
    String.fromCharCodes(bytes.sublist(offset, offset + length));

int? _orientation(Uint8List bytes, int offset, int length) {
  var start = offset;
  if (length >= 6 && _ascii(bytes, offset, 6) == 'Exif\x00\x00') start += 6;
  final end = offset + length;
  if (start + 8 > end) return null;
  final order = _ascii(bytes, start, 2);
  if (order != 'II' && order != 'MM') return null;
  final endian = order == 'II' ? Endian.little : Endian.big;
  final view = ByteData.sublistView(bytes);
  if (view.getUint16(start + 2, endian) != 42) return null;
  final ifdOffset = view.getUint32(start + 4, endian);
  if (ifdOffset < 8 || ifdOffset > end - start - 2) return null;
  final ifd = start + ifdOffset;
  final count = view.getUint16(ifd, endian);
  if (count * 12 > end - ifd - 2) return null;
  for (var entry = ifd + 2; entry < ifd + 2 + count * 12; entry += 12) {
    if (view.getUint16(entry, endian) == 0x0112 &&
        view.getUint16(entry + 2, endian) == 3 &&
        view.getUint32(entry + 4, endian) == 1) {
      final value = view.getUint16(entry + 8, endian);
      return value >= 1 && value <= 8 ? value : null;
    }
  }
  return null;
}

Uint8List _minimalExif(int value, {required bool prefix}) {
  final result = Uint8List((prefix ? 6 : 0) + 26);
  var offset = 0;
  if (prefix) {
    result.setRange(0, 6, <int>[69, 120, 105, 102, 0, 0]);
    offset = 6;
  }
  result.setRange(offset, offset + 10, <int>[73, 73, 42, 0, 8, 0, 0, 0, 1, 0]);
  final view = ByteData.sublistView(result);
  view
    ..setUint16(offset + 10, 0x0112, Endian.little)
    ..setUint16(offset + 12, 3, Endian.little)
    ..setUint32(offset + 14, 1, Endian.little)
    ..setUint16(offset + 18, value, Endian.little);
  return result;
}

bool _replaceExif(
  Uint8List bytes,
  int offset,
  int length, {
  required bool prefix,
  required bool allowKeep,
}) {
  final value = allowKeep ? _orientation(bytes, offset, length) : null;
  bytes.fillRange(offset, offset + length, 0);
  if (value == null || value == 1) return false;
  final replacement = _minimalExif(value, prefix: prefix);
  if (replacement.length > length) return false;
  bytes.setRange(offset, offset + replacement.length, replacement);
  return true;
}

bool _jpeg(Uint8List bytes) {
  if (bytes.length < 4 || bytes[0] != 0xff || bytes[1] != 0xd8) return false;
  var offset = 2;
  var seenScan = false;
  var keptExif = false;
  while (offset < bytes.length) {
    if (bytes[offset] != 0xff) return false;
    while (offset < bytes.length && bytes[offset] == 0xff) {
      offset += 1;
    }
    if (offset >= bytes.length) return false;
    final marker = bytes[offset++];
    if (marker == 0xd9) {
      // Wipe any trailing payload after EOI (Motion Photos, MPF, polyglots).
      bytes.fillRange(offset, bytes.length, 0);
      return seenScan;
    }
    if (marker == 0x00 ||
        marker == 0x01 ||
        (marker >= 0xd0 && marker <= 0xd7)) {
      continue;
    }
    if (offset + 2 > bytes.length) return false;
    final length = bytes[offset] << 8 | bytes[offset + 1];
    if (length < 2 || offset + length > bytes.length) return false;
    final dataOffset = offset + 2;
    final dataLength = length - 2;
    if (marker == 0xda) {
      seenScan = true;
      offset += length;
      while (offset < bytes.length) {
        if (bytes[offset] != 0xff) {
          offset += 1;
          continue;
        }
        final markerStart = offset;
        while (offset < bytes.length && bytes[offset] == 0xff) {
          offset += 1;
        }
        if (offset >= bytes.length) return true;
        final next = bytes[offset];
        if (next == 0x00 || (next >= 0xd0 && next <= 0xd7)) {
          offset += 1;
          continue;
        }
        offset = markerStart;
        break;
      }
      continue;
    }
    if (marker == 0xe0) {
      final cleanJfif = dataLength == 14 &&
          _ascii(bytes, dataOffset, 5) == 'JFIF\x00' &&
          bytes[dataOffset + 12] == 0 &&
          bytes[dataOffset + 13] == 0;
      if (!cleanJfif) {
        bytes.fillRange(dataOffset, dataOffset + dataLength, 0);
      }
    } else if (marker == 0xe1) {
      if (dataLength >= 6 && _ascii(bytes, dataOffset, 6) == 'Exif\x00\x00') {
        if (_replaceExif(
          bytes,
          dataOffset,
          dataLength,
          prefix: true,
          allowKeep: !keptExif,
        )) {
          keptExif = true;
        }
      } else {
        bytes.fillRange(dataOffset, dataOffset + dataLength, 0);
      }
    } else if (marker == 0xe2) {
      final validIcc = dataLength >= 14 &&
          _ascii(bytes, dataOffset, 12) == 'ICC_PROFILE\x00' &&
          bytes[dataOffset + 12] >= 1 &&
          bytes[dataOffset + 13] >= bytes[dataOffset + 12];
      if (!validIcc) {
        bytes.fillRange(dataOffset, dataOffset + dataLength, 0);
      }
    } else if (marker == 0xee) {
      final validAdobe =
          dataLength == 12 && _ascii(bytes, dataOffset, 5) == 'Adobe';
      if (!validAdobe) {
        bytes.fillRange(dataOffset, dataOffset + dataLength, 0);
      }
    } else if ((marker >= 0xe3 && marker <= 0xef) ||
        (marker >= 0xf0 && marker <= 0xfe)) {
      bytes.fillRange(dataOffset, dataOffset + dataLength, 0);
    }
    offset += length;
  }
  return seenScan;
}

Uint32List? _crcTable;
int _crc32(Uint8List bytes, int offset, int length) {
  _crcTable ??= Uint32List.fromList(List<int>.generate(256, (index) {
    var value = index;
    for (var bit = 0; bit < 8; bit++) {
      value = value & 1 != 0 ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
    }
    return value;
  }));
  var crc = 0xffffffff;
  for (var index = offset; index < offset + length; index++) {
    crc = _crcTable![(crc ^ bytes[index]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) & 0xffffffff;
}

bool _png(Uint8List bytes) {
  const signature = <int>[137, 80, 78, 71, 13, 10, 26, 10];
  if (bytes.length < 12 ||
      !signature
          .asMap()
          .entries
          .every((entry) => bytes[entry.key] == entry.value)) {
    return false;
  }
  final view = ByteData.sublistView(bytes);
  var offset = 8;
  var seenIhdr = false;
  var seenIdat = false;
  var keptExif = false;
  while (offset + 12 <= bytes.length) {
    final length = view.getUint32(offset);
    if (length > 0x7fffffff) return false;
    final end = offset + 12 + length;
    if (end > bytes.length) return false;
    final type = _ascii(bytes, offset + 4, 4);
    final dataOffset = offset + 8;
    if (!seenIhdr) {
      if (type != 'IHDR' || length != 13) return false;
      seenIhdr = true;
    } else if (type == 'IDAT') {
      seenIdat = true;
    } else if (type == 'IEND') {
      if (length != 0) return false;
      // Wipe any trailing bytes after IEND (e.g. aCropalypse / editor padding).
      bytes.fillRange(end, bytes.length, 0);
      return seenIdat;
    } else if (type == 'eXIf') {
      final kept = _replaceExif(
        bytes,
        dataOffset,
        length,
        prefix: false,
        allowKeep: !keptExif,
      );
      if (kept) {
        keptExif = true;
      } else {
        bytes.setRange(offset + 4, offset + 8, <int>[112, 114, 73, 86]);
      }
      view.setUint32(
          offset + 8 + length, _crc32(bytes, offset + 4, length + 4));
    } else if (!_pngSafeChunks.contains(type)) {
      // Reject unknown critical chunks; scrub all non-allowlisted ancillary chunks.
      if (bytes[offset + 4] & 0x20 == 0) return false;
      bytes
        ..setRange(offset + 4, offset + 8, <int>[112, 114, 73, 86])
        ..fillRange(dataOffset, dataOffset + length, 0);
      view.setUint32(
          offset + 8 + length, _crc32(bytes, offset + 4, length + 4));
    }
    offset = end;
  }
  return false;
}

bool _scrubWebpAnmf(Uint8List bytes, ByteData view, int start, int end) {
  if (end - start < 16) return false;
  var offset = start + 16;
  var seenFrameImage = false;
  while (offset + 8 <= end) {
    final type = _ascii(bytes, offset, 4);
    final length = view.getUint32(offset + 4, Endian.little);
    final dataEnd = offset + 8 + length;
    if (dataEnd > end) return false;
    final pad = (length & 1) == 1 && dataEnd < end ? 1 : 0;
    if (type == 'VP8 ' || type == 'VP8L') seenFrameImage = true;
    if (!_webpAnmfSafeSubChunks.contains(type)) {
      bytes
        ..setRange(offset, offset + 4, <int>[74, 85, 78, 75])
        ..fillRange(offset + 8, dataEnd + pad, 0);
    } else if (pad == 1) {
      bytes[dataEnd] = 0;
    }
    offset = dataEnd + pad;
  }
  return seenFrameImage && offset == end;
}

bool _webp(Uint8List bytes) {
  if (bytes.length < 12 ||
      _ascii(bytes, 0, 4) != 'RIFF' ||
      _ascii(bytes, 8, 4) != 'WEBP') {
    return false;
  }
  final view = ByteData.sublistView(bytes);
  final riffSize = view.getUint32(4, Endian.little);
  final riffEnd = 8 + riffSize;
  if (riffSize < 4 || riffEnd > bytes.length) return false;
  var offset = 12;
  var keptExif = false;
  var seenImage = false;
  var anmfFrames = 0;
  var anmfDurationMs = 0;
  var flagsOffset = -1;
  while (offset + 8 <= riffEnd) {
    final type = _ascii(bytes, offset, 4);
    final length = view.getUint32(offset + 4, Endian.little);
    final dataEnd = offset + 8 + length;
    if (dataEnd > riffEnd) return false;
    final pad = (length & 1) == 1 && dataEnd < riffEnd ? 1 : 0;
    final end = dataEnd + pad;
    if (type == 'VP8X' && length >= 1) flagsOffset = offset + 8;
    if (type == 'VP8 ' || type == 'VP8L') {
      seenImage = true;
      if (pad == 1) bytes[dataEnd] = 0;
    } else if (type == 'ANMF') {
      if (!_scrubWebpAnmf(bytes, view, offset + 8, dataEnd)) return false;
      anmfFrames += 1;
      if (anmfFrames > _maxAnimationFrames) {
        throw const FormatException(
          'Animated images can have at most 900 frames.',
        );
      }
      final rawDuration = bytes[offset + 20] |
          (bytes[offset + 21] << 8) |
          (bytes[offset + 22] << 16);
      anmfDurationMs += rawDuration > 0 ? rawDuration : 100;
      if (anmfFrames > 1 && anmfDurationMs > _maxAnimationDurationMs) {
        throw const FormatException(
          'Animated images can be at most 30 seconds long.',
        );
      }
      seenImage = true;
      if (pad == 1) bytes[dataEnd] = 0;
    } else if (type == 'EXIF') {
      final kept = _replaceExif(
        bytes,
        offset + 8,
        length,
        prefix: length >= 6 && _ascii(bytes, offset + 8, 6) == 'Exif\x00\x00',
        allowKeep: !keptExif,
      );
      if (kept) {
        keptExif = true;
      } else {
        bytes.setRange(offset, offset + 4, <int>[74, 85, 78, 75]);
      }
      if (pad == 1) bytes[dataEnd] = 0;
    } else if (_webpSafeChunks.contains(type)) {
      if (pad == 1) bytes[dataEnd] = 0;
    } else {
      bytes
        ..setRange(offset, offset + 4, <int>[74, 85, 78, 75])
        ..fillRange(offset + 8, end, 0);
    }
    offset = end;
  }
  if (!seenImage || offset != riffEnd) return false;
  if (flagsOffset >= 0) {
    bytes[flagsOffset] = bytes[flagsOffset] & ~0x0c | (keptExif ? 0x08 : 0);
  }
  // Wipe any trailing bytes after the RIFF container.
  bytes.fillRange(riffEnd, bytes.length, 0);
  return true;
}

void _fillZeroSubBlocks(Uint8List bytes, int start, int end) {
  var cursor = start;
  var remaining = end - start;
  while (remaining > 0) {
    final int blockData;
    if (remaining >= 258 || remaining == 256) {
      blockData = 255;
    } else if (remaining == 257) {
      blockData = 254;
    } else {
      blockData = remaining - 1;
    }
    bytes[cursor] = blockData;
    bytes.fillRange(cursor + 1, cursor + 1 + blockData, 0);
    cursor += 1 + blockData;
    remaining -= 1 + blockData;
  }
  bytes[end] = 0;
}

bool _gif(Uint8List bytes) {
  if (bytes.length < 13 ||
      !<String>{'GIF87a', 'GIF89a'}.contains(_ascii(bytes, 0, 6))) {
    return false;
  }
  var offset =
      13 + (bytes[10] & 0x80 != 0 ? 3 * (1 << ((bytes[10] & 7) + 1)) : 0);
  if (offset > bytes.length) return false;
  var frameCount = 0;
  var totalDurationMs = 0;
  var pendingDelayMs = 100;
  while (offset < bytes.length) {
    final marker = bytes[offset++];
    if (marker == 0x3b) {
      bytes.fillRange(offset, bytes.length, 0);
      return true;
    }
    if (marker == 0x00) continue;
    if (marker == 0x2c) {
      if (offset + 9 > bytes.length) return false;
      final packed = bytes[offset + 8];
      offset += 9 + (packed & 0x80 != 0 ? 3 * (1 << ((packed & 7) + 1)) : 0);
      if (offset >= bytes.length) return false;
      offset += 1;
      while (offset < bytes.length && bytes[offset] != 0) {
        offset += 1 + bytes[offset];
      }
      if (offset >= bytes.length) return false;
      offset += 1;
      frameCount += 1;
      if (frameCount > _maxAnimationFrames) {
        throw const FormatException(
          'Animated images can have at most 900 frames.',
        );
      }
      totalDurationMs += pendingDelayMs;
      pendingDelayMs = 100;
      if (frameCount > 1 && totalDurationMs > _maxAnimationDurationMs) {
        throw const FormatException(
          'Animated images can be at most 30 seconds long.',
        );
      }
      continue;
    }
    if (marker != 0x21 || offset >= bytes.length) return false;
    final label = bytes[offset++];
    if (label == 0xfe) {
      final subStart = offset;
      while (offset < bytes.length && bytes[offset] != 0) {
        final length = bytes[offset++];
        if (offset + length > bytes.length) return false;
        offset += length;
      }
      if (offset >= bytes.length) return false;
      _fillZeroSubBlocks(bytes, subStart, offset);
      offset += 1;
      continue;
    }
    if (offset >= bytes.length) return false;
    final headerLength = bytes[offset++];
    if (offset + headerLength > bytes.length) return false;
    final headerStart = offset;
    offset += headerLength;
    final subStart = offset;
    while (offset < bytes.length && bytes[offset] != 0) {
      final length = bytes[offset++];
      if (offset + length > bytes.length) return false;
      offset += length;
    }
    if (offset >= bytes.length) return false;
    final subEnd = offset;
    if (label == 0xf9) {
      if (headerLength >= 4) {
        final delayCs = bytes[headerStart + 1] | (bytes[headerStart + 2] << 8);
        pendingDelayMs = delayCs > 0 ? delayCs * 10 : 100;
      }
      if (subEnd > subStart) {
        _fillZeroSubBlocks(bytes, subStart, subEnd);
      }
    } else if (label == 0x01) {
      // Plain Text Extension is rendered content; leave intact.
    } else if (label == 0xff) {
      final appId = headerLength == 11 ? _ascii(bytes, headerStart, 11) : '';
      if (appId == 'NETSCAPE2.0' || appId == 'ANIMEXTS1.0') {
        if (subStart < subEnd) {
          final firstLen = bytes[subStart];
          final firstEnd = subStart + 1 + firstLen;
          if (firstLen <= 4 && firstEnd <= subEnd) {
            if (firstEnd < subEnd) {
              _fillZeroSubBlocks(bytes, firstEnd, subEnd);
            }
          } else {
            _fillZeroSubBlocks(bytes, subStart, subEnd);
          }
        }
      } else if (appId != 'ICCRGBG1012') {
        bytes.fillRange(headerStart, headerStart + headerLength, 0);
        _fillZeroSubBlocks(bytes, subStart, subEnd);
      }
    } else {
      bytes.fillRange(headerStart, headerStart + headerLength, 0);
      _fillZeroSubBlocks(bytes, subStart, subEnd);
    }
    offset = subEnd + 1;
  }
  return frameCount > 0;
}

Uint8List scrubImageMetadataBytes(List<int> source, String contentType) {
  final normalized = _normalizeContentType(contentType);
  final effectiveType = _detectedImageType(source) ?? normalized;
  if (!_imageTypes.contains(effectiveType)) return Uint8List.fromList(source);
  final result = Uint8List.fromList(source);
  final recognized = switch (effectiveType) {
    'image/jpeg' => _jpeg(result),
    'image/png' => _png(result),
    'image/webp' => _webp(result),
    _ => _gif(result),
  };
  if (!recognized) {
    throw const FormatException(
        'The selected image format could not be prepared safely.');
  }
  return result;
}

Future<Uint8List> scrubImageMetadata(List<int> source, String contentType) =>
    Isolate.run(() => scrubImageMetadataBytes(source, contentType));

final class PreparedImageFile {
  const PreparedImageFile(this.file, this.temporary);

  final File file;
  final bool temporary;

  Future<void> dispose() async {
    if (!temporary) return;
    if (await file.exists()) await file.delete();
    if (await file.parent.exists()) await file.parent.delete();
  }
}

String detectImageBytesContentType(List<int> source, String fallback) {
  final normalized = _normalizeContentType(fallback);
  return _detectedImageType(source) ??
      (normalized.isEmpty ? 'application/octet-stream' : normalized);
}

Future<String> detectImageFileContentType(File source, String fallback) async {
  final normalized = _normalizeContentType(fallback);
  final handle = await source.open();
  try {
    return _detectedImageType(await handle.read(12)) ??
        (normalized.isEmpty ? 'application/octet-stream' : normalized);
  } finally {
    await handle.close();
  }
}

Future<PreparedImageFile> prepareImageFile(
    File source, String contentType) async {
  final effectiveType = await detectImageFileContentType(source, contentType);
  if (!_imageTypes.contains(effectiveType)) {
    return PreparedImageFile(source, false);
  }
  final bytes =
      await scrubImageMetadata(await source.readAsBytes(), effectiveType);
  final directory = await Directory.systemTemp.createTemp('kaede-image-');
  final output = File('${directory.path}/upload');
  await output.writeAsBytes(bytes, flush: true);
  return PreparedImageFile(output, true);
}
