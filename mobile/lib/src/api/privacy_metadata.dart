import 'dart:io';
import 'dart:isolate';
import 'dart:typed_data';

import 'package:kaede_mobile/src/api/heif_metadata.dart';

const _imageTypes = <String>{
  'image/heic',
  'image/heif',
  'image/avif',
  'image/tiff',
  'image/bmp',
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
  if (bytes.length >= 4) {
    final magic = String.fromCharCodes(bytes, 0, 4);
    if (magic == 'II*\x00' || magic == 'MM\x00*') return 'image/tiff';
    if (magic.startsWith('BM') && bytes.length >= 26) {
      return 'image/bmp';
    }
  }
  if (bytes.length >= 16 && String.fromCharCodes(bytes, 4, 8) == 'ftyp') {
    final length =
        (bytes[0] << 24) | (bytes[1] << 16) | (bytes[2] << 8) | bytes[3];
    final brands = {
      for (var i = 8;
          i + 4 <= length && i + 4 <= bytes.length && i < 512;
          i += 4)
        if (i != 12) String.fromCharCodes(bytes, i, i + 4)
    };
    if (brands.any({'avif', 'avis'}.contains)) return 'image/avif';
    if (brands.any({'heic', 'heix', 'heim', 'heis'}.contains)) {
      return 'image/heic';
    }
    if (const {'mif1', 'msf1', 'hevc', 'hevx', 'hevm', 'hevs'}
        .contains(String.fromCharCodes(bytes, 8, 12))) {
      return 'image/heif';
    }
  }
  return null;
}

String? _videoType(List<int> bytes) {
  if (bytes.length < 16) return null;
  final prefix = String.fromCharCodes(bytes, 0, bytes.length.clamp(0, 512));
  if (prefix.startsWith('ftyp', 4)) {
    final brand = prefix.substring(8, 12);
    if (brand == 'qt  ') return 'video/quicktime';
    if (const {'3gp', '3ge', '3gg', '3g2'}.contains(brand.substring(0, 3))) {
      return 'video/3gpp';
    }
    if (brand == 'M4A ' || brand == 'M4B ') return null;
    if (brand.startsWith('iso') ||
        brand.startsWith('mp4') ||
        brand.startsWith('M4') ||
        const {'avc1', 'av01', 'hvc1', 'hev1', 'dash', 'MSNV', 'F4V ', 'XAVC'}
            .contains(brand)) {
      return 'video/mp4';
    }
  }
  if (prefix.startsWith('\x1a\x45\xdf\xa3')) {
    if (prefix.contains('webm')) return 'video/webm';
    if (prefix.contains('matroska')) return 'video/x-matroska';
  }
  if (prefix.startsWith('RIFF') && prefix.startsWith('AVI ', 8)) {
    return 'video/x-msvideo';
  }
  if (prefix.startsWith('FLV\x01')) return 'video/x-flv';
  if (prefix.startsWith('\x30\x26\xb2\x75\x8e\x66\xcf\x11')) {
    return 'video/x-ms-wmv';
  }
  if (prefix.startsWith('\x00\x00\x01\xba') ||
      prefix.startsWith('\x00\x00\x01\xb3')) {
    return 'video/mpeg';
  }
  if (prefix.length > 388 &&
      ((bytes[0] == 71 && bytes[188] == 71 && bytes[376] == 71) ||
          (bytes[4] == 71 && bytes[196] == 71 && bytes[388] == 71))) {
    return 'video/mp2t';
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
    'image/gif' => _gif(result),
    'image/tiff' => _scrubTiff(result),
    'image/bmp' => _scrubBmp(result),
    _ => _scrubHeif(result),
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
      (normalized.startsWith('audio/') ? null : _videoType(source)) ??
      (normalized.isEmpty ? 'application/octet-stream' : normalized);
}

Future<String> detectImageFileContentType(File source, String fallback) async {
  final normalized = _normalizeContentType(fallback);
  final handle = await source.open();
  try {
    return detectImageBytesContentType(await handle.read(512), normalized);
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

bool _scrubHeif(Uint8List bytes) {
  stripHeifMetadata(bytes);
  return true;
}

// Tickets and encrypted manifests commit to the original byte length. Erase
// unused space instead of changing offsets or re-encoding compressed pixels.
bool _scrubBmp(Uint8List bytes) {
  if (bytes.length < 26 || _ascii(bytes, 0, 2) != 'BM') return false;
  final data = ByteData.sublistView(bytes);
  int short(int at) => data.getUint16(at, Endian.little);
  int word(int at) => data.getUint32(at, Endian.little);
  final header = word(14);
  final pixels = word(10);
  if (!const {12, 40, 52, 56, 108, 124}.contains(header) ||
      pixels < 14 + header ||
      pixels > bytes.length) {
    return false;
  }
  final core = header == 12;
  final width = core ? short(18) : data.getInt32(18, Endian.little);
  final height = core ? short(20) : data.getInt32(22, Endian.little).abs();
  final bits = short(core ? 24 : 28);
  final compression = core ? 0 : word(30);
  if (width <= 0 ||
      height == 0 ||
      short(core ? 22 : 26) != 1 ||
      !const {1, 4, 8, 16, 24, 32}.contains(bits) ||
      (compression != 0 &&
          !((compression == 3 || compression == 6) &&
              (bits == 16 || bits == 32)))) {
    return false;
  }
  final masks =
      header == 40 && compression != 0 ? (compression == 6 ? 16 : 12) : 0;
  final used = core ? 0 : word(46);
  final palette = used == 0 && bits <= 8 ? 1 << bits : used;
  final start = 14 + header + masks;
  final end = start + palette * (core ? 3 : 4);
  final row = (width * bits + 7) ~/ 8;
  final stride = (row + 3) & ~3;
  if (end > pixels || height > (bytes.length - pixels) ~/ stride) return false;
  final stop = pixels + stride * height;
  bytes.fillRange(6, 10, 0);
  bytes.fillRange(end, pixels, 0);
  if (!core) {
    data.setUint32(34, stop - pixels, Endian.little);
    for (var i = start + 3; i < end; i += 4) {
      bytes[i] = 0;
    }
  }
  for (var i = pixels; i < stop; i += stride) {
    if (row < stride) bytes.fillRange(i + row, i + stride, 0);
  }
  // V5 linked profiles can contain local file paths. Never follow them.
  if (header == 124) {
    if (word(70) == 0x4c494e4b || word(70) == 0x4d424544) {
      data.setUint32(70, 0x73524742, Endian.little); // sRGB
    }
    bytes.fillRange(126, 138, 0);
  }
  bytes.fillRange(stop, bytes.length, 0);
  data.setUint32(2, stop, Endian.little);
  return true;
}

// Keep a single display image, as required by the server. Rebuild the IFD
// from rendering tags and erase all other ranges, including nested Exif,
// GPS, thumbnails and orphaned data without traversing untrusted pointers.
bool _scrubTiff(Uint8List bytes) {
  if (bytes.length < 8) return false;
  final order = _ascii(bytes, 0, 2);
  if (order != 'II' && order != 'MM') return false;
  final endian = order == 'II' ? Endian.little : Endian.big;
  final data = ByteData.sublistView(bytes);
  int short(int at) => data.getUint16(at, endian);
  int word(int at) => data.getUint32(at, endian);
  final directory = word(4);
  if (short(2) != 42 || directory < 8 || directory > bytes.length - 2) {
    return false;
  }
  final count = short(directory);
  final end = directory + 2 + count * 12;
  if (count > 4096 || end > bytes.length - 4 || word(end) != 0) return false;
  const safe = {
    254,
    255,
    256,
    257,
    258,
    259,
    262,
    263,
    264,
    265,
    266,
    273,
    274,
    277,
    278,
    279,
    280,
    281,
    282,
    283,
    284,
    290,
    291,
    292,
    293,
    296,
    301,
    317,
    318,
    319,
    320,
    322,
    323,
    324,
    325,
    338,
    339,
    347,
    529,
    530,
    531,
    532,
    34675
  };
  const widths = [0, 1, 0, 2, 4, 8, 1, 1, 2, 4, 8, 4, 8];
  final entries = <int, Uint8List>{};
  final ranges = <(int, int)>[(0, 8), (directory, end + 4)];
  final tables = <int, List<int>>{};
  for (var at = directory + 2; at < end; at += 12) {
    final tag = short(at);
    if (tag == 50706 || tag == 33422 || tag == 513 || tag == 514) return false;
    if (!safe.contains(tag)) continue;
    final type = short(at + 2);
    final elements = word(at + 4);
    if (type >= widths.length ||
        widths[type] == 0 ||
        elements == 0 ||
        entries.containsKey(tag)) {
      return false;
    }
    final length = elements * widths[type];
    final inline = length <= 4;
    final start = inline ? at + 8 : word(at + 8);
    if (start > bytes.length - length) return false;
    if (!inline) ranges.add((start, start + length));
    if (tag == 262 &&
        (type != 3 ||
            elements != 1 ||
            const {32803, 34892}.contains(short(start)))) {
      return false;
    }
    if (const {273, 279, 324, 325}.contains(tag)) {
      if (elements > 65536 || (type != 3 && type != 4)) return false;
      tables[tag] = List<int>.generate(elements,
          (i) => type == 3 ? short(start + 2 * i) : word(start + 4 * i));
    }
    entries[tag] = bytes.sublist(at, at + 12);
    if (inline) entries[tag]!.fillRange(8 + length, 12, 0);
  }
  final tiled = tables.containsKey(324);
  final offsets = tables[tiled ? 324 : 273];
  final sizes = tables[tiled ? 325 : 279];
  if (tables.length != 2 ||
      offsets == null ||
      sizes == null ||
      sizes.length != offsets.length) {
    return false;
  }
  for (var i = 0; i < offsets.length; i++) {
    if (sizes[i] == 0 || offsets[i] > bytes.length - sizes[i]) return false;
    ranges.add((offsets[i], offsets[i] + sizes[i]));
  }
  ranges.sort((a, b) => a.$1.compareTo(b.$1));
  var cursor = 0;
  for (final (start, stop) in ranges) {
    if (start < cursor) return false;
    bytes.fillRange(cursor, start, 0);
    cursor = stop;
  }
  bytes.fillRange(cursor, bytes.length, 0);
  data.setUint16(directory, entries.length, endian);
  cursor = directory + 2;
  for (final tag in entries.keys.toList()..sort()) {
    bytes.setRange(cursor, cursor + 12, entries[tag]!);
    cursor += 12;
  }
  bytes.fillRange(cursor, end + 4, 0);
  return true;
}
