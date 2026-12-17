import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/api/media_urls.dart';
import 'package:kaede_mobile/src/api/privacy_metadata.dart';
import 'package:kaede_mobile/src/core/errors.dart';

Uint8List _jpegWithPrivateExif() {
  final privateText =
      Uint8List.fromList('GPS:51.5007,-0.1246;Owner:Alice'.codeUnits);
  final exif = Uint8List(6 + 26 + privateText.length)
    ..setRange(
        0, 16, <int>[69, 120, 105, 102, 0, 0, 73, 73, 42, 0, 8, 0, 0, 0, 1, 0]);
  ByteData.sublistView(exif)
    ..setUint16(16, 0x0112, Endian.little)
    ..setUint16(18, 3, Endian.little)
    ..setUint32(20, 1, Endian.little)
    ..setUint16(24, 6, Endian.little);
  exif.setRange(32, exif.length, privateText);
  final length = exif.length + 2;
  return Uint8List.fromList(<int>[
    0xff,
    0xd8,
    0xff,
    0xe1,
    length >> 8,
    length & 0xff,
    ...exif,
    0xff,
    0xda,
    0,
    2,
    11,
    22,
    33,
    0xff,
    0xd9,
  ]);
}

Uint8List _jpegSegment(int marker, List<int> payload) {
  final length = payload.length + 2;
  return Uint8List.fromList(<int>[
    0xff,
    marker,
    length >> 8,
    length & 0xff,
    ...payload,
  ]);
}

Uint8List _pngChunk(String type, List<int> data) {
  final out = Uint8List(12 + data.length);
  ByteData.sublistView(out).setUint32(0, data.length);
  out.setRange(4, 8, type.codeUnits);
  out.setRange(8, 8 + data.length, data);
  return out;
}

Uint8List _webpChunk(String type, List<int> data, {bool pad = true}) {
  final padding = pad && (data.length & 1) == 1 ? 1 : 0;
  final out = Uint8List(8 + data.length + padding);
  out.setRange(0, 4, type.codeUnits);
  ByteData.sublistView(out).setUint32(4, data.length, Endian.little);
  out.setRange(8, 8 + data.length, data);
  return out;
}

Uint8List _concat(List<List<int>> parts) {
  final total = parts.fold<int>(0, (sum, part) => sum + part.length);
  final out = Uint8List(total);
  var offset = 0;
  for (final part in parts) {
    out.setRange(offset, offset + part.length, part);
    offset += part.length;
  }
  return out;
}

void main() {
  test(
      'scrub removes private metadata and preserves JPEG scan bytes and orientation',
      () {
    final source = _jpegWithPrivateExif();
    final result = scrubImageMetadataBytes(source, 'image/jpeg');

    expect(result.length, source.length);
    expect(
        result.sublist(result.length - 6), source.sublist(source.length - 6));
    final scrubbed = String.fromCharCodes(result);
    for (final privateValue in ['Alice', 'GPS', '51.5007', '-0.1246']) {
      expect(scrubbed, isNot(contains(privateValue)));
    }
    expect(ByteData.sublistView(result).getUint16(30, Endian.little), 6);
  });

  test(
      'JPEG scrubs APP11/MPF/JFIF-thumbnail, inter-scan COM, and trailing EOI payloads while keeping ICC',
      () {
    final jfifWithThumb = <int>[
      ...'JFIF\x00'.codeUnits,
      1,
      1,
      0,
      0,
      1,
      0,
      1,
      1,
      1,
      ...'THM'.codeUnits,
    ];
    final icc = <int>[
      ...'ICC_PROFILE\x00'.codeUnits,
      1,
      1,
      ...'DisplayP3'.codeUnits,
    ];
    final mpf = <int>[...'MPF\x00'.codeUnits, ...'SECOND_IMAGE'.codeUnits];
    final motionTrailer = 'ftypmp42MOTION_VIDEO'.codeUnits;
    final source = _concat(<List<int>>[
      <int>[0xff, 0xd8],
      _jpegSegment(0xe0, jfifWithThumb),
      _jpegSegment(0xe2, icc),
      _jpegSegment(0xe2, mpf),
      _jpegSegment(0xeb, 'C2PA_CREDENTIAL_ALICE'.codeUnits),
      <int>[0xff, 0xda, 0, 2, 0xaa, 0xff, 0x00, 0xbb, 0xff, 0xd0, 0xcc],
      _jpegSegment(0xfe, 'INTERSCAN_SECRET'.codeUnits),
      <int>[0xff, 0xda, 0, 2, 0xdd, 0xee, 0xff, 0xd9],
      motionTrailer,
    ]);

    final result = scrubImageMetadataBytes(source, 'image/jpeg');
    final text = String.fromCharCodes(result);

    expect(result.length, source.length);
    expect(text, contains('DisplayP3'));
    expect(text, isNot(contains('THM')));
    expect(text, isNot(contains('SECOND_IMAGE')));
    expect(text, isNot(contains('C2PA_CREDENTIAL_ALICE')));
    expect(text, isNot(contains('INTERSCAN_SECRET')));
    expect(text, isNot(contains('MOTION_VIDEO')));
    expect(
      result.sublist(result.length - motionTrailer.length),
      everyElement(0),
    );
  });

  test('JPEG truncated on trailing 0xFF padding fails with FormatException',
      () {
    expect(
      () => scrubImageMetadataBytes(
        Uint8List.fromList(<int>[0xff, 0xd8, 0xff, 0xff]),
        'image/jpeg',
      ),
      throwsA(isA<FormatException>()),
    );
  });

  test(
      'PNG scrubs non-allowlisted chunks, invalid eXIf, and trailing bytes after IEND',
      () {
    final acropalypse = 'CROPPED_PRIVATE_PIXELS'.codeUnits;
    final source = _concat(<List<int>>[
      <int>[137, 80, 78, 71, 13, 10, 26, 10],
      _pngChunk('IHDR', List<int>.filled(13, 0)),
      _pngChunk('acTL', <int>[0, 0, 0, 2, 0, 0, 0, 0]),
      _pngChunk('caBX', 'C2PA_PNG_SECRET'.codeUnits),
      _pngChunk('eXIf', 'BAD'.codeUnits),
      _pngChunk('prVW', 'THUMB_SECRET'.codeUnits),
      _pngChunk('IDAT', <int>[1, 2, 3, 4]),
      _pngChunk('IEND', const <int>[]),
      acropalypse,
    ]);

    final result = scrubImageMetadataBytes(source, 'image/png');
    final text = String.fromCharCodes(result);

    expect(result.length, source.length);
    expect(text, contains('acTL'));
    expect(text, isNot(contains('caBX')));
    expect(text, isNot(contains('eXIf')));
    expect(text, isNot(contains('prVW')));
    expect(text, isNot(contains('C2PA_PNG_SECRET')));
    expect(text, isNot(contains('THUMB_SECRET')));
    expect(text, isNot(contains('CROPPED_PRIVATE_PIXELS')));
    expect(
      result.sublist(result.length - acropalypse.length),
      everyElement(0),
    );
  });

  test('PNG rejects unknown critical chunks', () {
    final source = _concat(<List<int>>[
      <int>[137, 80, 78, 71, 13, 10, 26, 10],
      _pngChunk('IHDR', List<int>.filled(13, 0)),
      _pngChunk('ABCD', <int>[1, 2]),
      _pngChunk('IDAT', <int>[1]),
      _pngChunk('IEND', const <int>[]),
    ]);

    expect(
      () => scrubImageMetadataBytes(source, 'image/png'),
      throwsA(isA<FormatException>()),
    );
  });

  test(
      'WebP scrubs C2PA/XMP/ANMF nested metadata and trailing bytes while tolerating odd final chunk',
      () {
    final vp8xPayload = Uint8List(10)..[0] = 0x0e;
    final anmfPayload = _concat(<List<int>>[
      Uint8List(16),
      _webpChunk('SMGL', 'NESTED_SECRET'.codeUnits),
      _webpChunk('VP8 ', <int>[1, 2, 3], pad: false),
    ]);
    final body = _concat(<List<int>>[
      'WEBP'.codeUnits,
      _webpChunk('VP8X', vp8xPayload),
      _webpChunk('C2PA', 'WEBP_C2PA_SECRET'.codeUnits),
      _webpChunk('XMP ', 'WEBP_XMP_SECRET'.codeUnits),
      _webpChunk('ANMF', anmfPayload, pad: false),
    ]);
    final header = Uint8List(8)..setRange(0, 4, 'RIFF'.codeUnits);
    ByteData.sublistView(header).setUint32(4, body.length, Endian.little);
    final trailing = 'WEBP_TRAILING_LEAK'.codeUnits;
    final source = _concat(<List<int>>[header, body, trailing]);

    final result = scrubImageMetadataBytes(source, 'image/webp');
    final text = String.fromCharCodes(result);

    expect(result.length, source.length);
    expect(result[20] & 0x0c, 0);
    expect(text, isNot(contains('NESTED_SECRET')));
    expect(text, isNot(contains('WEBP_C2PA_SECRET')));
    expect(text, isNot(contains('WEBP_XMP_SECRET')));
    expect(text, isNot(contains('WEBP_TRAILING_LEAK')));
    expect(result.sublist(result.length - trailing.length), everyElement(0));
  });

  test('a phone recording or AVIF overrides an incorrect filename', () {
    final file = _isoBox('ftyp', [...'qt  '.codeUnits, 0, 0, 0, 0]);
    expect(detectImageBytesContentType(file, 'image/jpeg'), 'video/quicktime');
    final avif =
        _isoBox('ftyp', [...'mif1'.codeUnits, 0, 0, 0, 0, ...'avif'.codeUnits]);
    expect(detectImageBytesContentType(avif, 'video/mp4'), 'image/avif');
    expect(attachmentMediaType('IMG.MOV'), 'video/quicktime');
    expect(attachmentMediaType('IMG.HEIC'), 'image/heic');
    expect(attachmentMediaType('recording.mkv'), 'video/x-matroska');
    expect(attachmentMediaType('unknown.svg'), isNull);
  });

  test(
      'HEIF cleans Exif payloads, preserves image extents and rejects bad offsets',
      () {
    final secret = 'GPS:51.5007,-0.1246'.codeUnits;
    Uint8List sample(int offset) => _concat([
          _isoBox(
              'ftyp', [...'heic'.codeUnits, 0, 0, 0, 0, ...'mif1'.codeUnits]),
          _isoBox('meta', [
            0,
            0,
            0,
            0,
            ..._isoBox(
                'iprp',
                _isoBox('ipco', [
                  ..._isoBox('udes', [0, 0, 0, 0, ...secret, 0]),
                  ..._isoBox('irot', [1]),
                ])),
            ..._isoBox('iinf', [
              0,
              0,
              0,
              0,
              0,
              1,
              ..._isoBox(
                  'infe', [2, 0, 0, 0, 0, 7, 0, 0, ...'Exif'.codeUnits, 0]),
            ]),
            ..._isoBox('iloc', [
              1,
              0,
              0,
              0,
              0x44,
              0,
              0,
              1,
              0,
              7,
              0,
              1,
              0,
              0,
              0,
              1,
              0,
              0,
              0,
              offset,
              0,
              0,
              0,
              secret.length,
            ]),
            ..._isoBox('idat', [1, 2, 3, ...secret, 4]),
          ])
        ]);
    final source = sample(3);
    final result = scrubImageMetadataBytes(source, 'image/jpeg');
    expect(result.length, source.length);
    expect(String.fromCharCodes(result),
        isNot(contains(String.fromCharCodes(secret))));
    final movie = _isoBox(
        'moov',
        _isoBox(
            'trak',
            _isoBox(
                'mdia',
                _isoBox('hdlr', [
                  ...List.filled(8, 0),
                  ...'vide'.codeUnits,
                  ...List.filled(12, 0),
                  ...secret,
                  0
                ]))));
    final cleaned =
        scrubImageMetadataBytes([...source, ...movie], 'image/heic');
    expect(String.fromCharCodes(cleaned), contains('vide'));
    expect(String.fromCharCodes(cleaned),
        isNot(contains(String.fromCharCodes(secret))));
    expect(result.sublist(result.length - secret.length - 4),
        [1, 2, 3, ...List<int>.filled(secret.length, 0), 4]);
    expect(() => scrubImageMetadataBytes(sample(5), 'image/heic'),
        throwsFormatException);
  });

  test(
      'TIFF keeps ordered display tags and pixels but drops EXIF, GPS and camera identifiers',
      () {
    final tiff = Uint8List(201)..setRange(0, 4, [73, 73, 42, 0]);
    final data = ByteData.sublistView(tiff);
    data.setUint32(4, 8, Endian.little);
    void directory(int index, Map<int, int> fields) {
      data.setUint16(index, fields.length, Endian.little);
      var position = index + 2;
      for (final field in fields.entries) {
        data
          ..setUint16(position, field.key, Endian.little)
          ..setUint16(position + 2, 4, Endian.little)
          ..setUint32(position + 4, 1, Endian.little)
          ..setUint32(position + 8, field.value, Endian.little);
        position += 12;
      }
    }

    directory(8, {
      256: 1,
      257: 1,
      271: 101,
      273: 200,
      274: 6,
      279: 1,
      0x8769: 120,
      0x8825: 140
    });
    directory(120, {0xa431: 160});
    directory(140, {2: 180});
    tiff.fillRange(160, 200, 99);
    tiff[200] = 8;
    final result = scrubImageMetadataBytes(tiff, 'image/tiff');
    final view = ByteData.sublistView(result);
    expect(view.getUint16(8, Endian.little), 5);
    expect([
      for (var i = 0; i < 5; i++) view.getUint16(10 + i * 12, Endian.little)
    ], [
      256,
      257,
      273,
      274,
      279
    ]);
    expect(view.getUint32(54, Endian.little), 6);
    expect(result.sublist(70, 200), everyElement(0));
    expect(result[200], 8);
    data.setUint32(54, 202, Endian.little);
    expect(() => scrubImageMetadataBytes(tiff, 'image/tiff'),
        throwsFormatException);
  });

  test('BMP clears padding and trailing bytes without changing ticket length',
      () {
    final bmp = Uint8List(64)..setRange(0, 2, 'BM'.codeUnits);
    final data = ByteData.sublistView(bmp);
    data
      ..setUint32(2, 64, Endian.little)
      ..setUint32(10, 54, Endian.little)
      ..setUint32(14, 40, Endian.little)
      ..setUint32(18, 1, Endian.little)
      ..setUint32(22, 1, Endian.little)
      ..setUint16(26, 1, Endian.little)
      ..setUint16(28, 24, Endian.little);
    bmp[6] = 42;
    bmp.fillRange(54, 64, 123);
    final result = scrubImageMetadataBytes(bmp, 'application/octet-stream');
    expect(result.length, bmp.length);
    expect(result[6], 0);
    expect(result.sublist(54, 57), everyElement(123));
    expect(result.sublist(57), everyElement(0));
    data.setUint32(18, 4, Endian.little);
    expect(
        () => scrubImageMetadataBytes(bmp, 'image/bmp'), throwsFormatException);
  });

  test('non-image bytes are unchanged', () {
    final source = Uint8List.fromList(<int>[1, 2, 3]);
    expect(scrubImageMetadataBytes(source, 'application/octet-stream'), source);
  });

  test('image bytes are scrubbed when the picker has no MIME type', () {
    final result = scrubImageMetadataBytes(
        _jpegWithPrivateExif(), 'application/octet-stream');

    expect(String.fromCharCodes(result).contains('Alice'), isFalse);
    expect(ByteData.sublistView(result).getUint16(30, Endian.little), 6);
  });

  test(
      'GIF scrubs comments, XMP magic trailers, unknown app extensions, and trailing bytes',
      () {
    final xmpMagicTrailer = Uint8List(258)..[0] = 0x01;
    for (var i = 1; i <= 255; i++) {
      xmpMagicTrailer[i] = 256 - i;
    }
    final gif = Uint8List.fromList(<int>[
      ...'GIF89a'.codeUnits,
      1,
      0,
      1,
      0,
      0x00,
      0,
      0,
      0x21,
      0xff,
      11,
      ...'NETSCAPE2.0'.codeUnits,
      3,
      1,
      0,
      0,
      6,
      ...'SMUGGL'.codeUnits,
      0x00,
      0x21,
      0xff,
      11,
      ...'XMP DataXMP'.codeUnits,
      ...'<?xpacket?><Owner>Alice</Owner>'.codeUnits,
      ...xmpMagicTrailer,
      0x21,
      0xff,
      11,
      ...'CUSTOMAPP01'.codeUnits,
      5,
      ...'TRACK'.codeUnits,
      0x00,
      0x21,
      0xfe,
      0x00,
      0x21,
      0xfe,
      5,
      ...'Alice'.codeUnits,
      0x00,
      0x2c,
      0,
      0,
      0,
      0,
      1,
      0,
      1,
      0,
      0,
      2,
      2,
      0x4c,
      0x01,
      0x00,
      0x3b,
      ...'SECRET'.codeUnits,
      0x00,
      0x00,
    ]);

    final result = scrubImageMetadataBytes(gif, 'image/gif');

    expect(result.length, gif.length);
    final text = String.fromCharCodes(result);
    expect(text, contains('NETSCAPE2.0'));
    expect(text, isNot(contains('SMUGGL')));
    expect(text, isNot(contains('XMP DataXMP')));
    expect(text, isNot(contains('xpacket')));
    expect(text, isNot(contains('CUSTOMAPP01')));
    expect(text, isNot(contains('TRACK')));
    expect(text, isNot(contains('Alice')));
    expect(text, isNot(contains('SECRET')));
    expect(result.sublist(result.length - 8), everyElement(0));
    expect(scrubImageMetadataBytes(result, 'image/gif'), result);
  });

  test('GIF without a trailing 0x3b byte is accepted', () {
    final gif = Uint8List.fromList(<int>[
      ...'GIF89a'.codeUnits,
      1,
      0,
      1,
      0,
      0x00,
      0,
      0,
      0x2c,
      0,
      0,
      0,
      0,
      1,
      0,
      1,
      0,
      0,
      2,
      2,
      0x4c,
      0x01,
      0x00,
    ]);

    final result = scrubImageMetadataBytes(gif, 'image/gif');

    expect(result, gif);
  });

  test('scrub uses detected format when claimed image MIME disagrees', () {
    final source = _jpegWithPrivateExif();
    final result = scrubImageMetadataBytes(source, 'image/gif');

    expect(String.fromCharCodes(result).contains('Alice'), isFalse);
    expect(detectImageBytesContentType(source, 'image/gif'), 'image/jpeg');
  });

  test('unrecognized image format surfaces a clear user-facing error', () {
    Object? caught;
    try {
      scrubImageMetadataBytes(
        Uint8List.fromList(<int>[...'GIF89a'.codeUnits, 1, 0]),
        'image/gif',
      );
    } on Object catch (error) {
      caught = error;
    }

    expect(caught, isA<FormatException>());
    expect(
      userFacingError(caught!),
      'The selected image format could not be prepared safely.',
    );
  });

  test('animated GIF over 30 seconds surfaces a clear user-facing error', () {
    const frame = <int>[
      0x21,
      0xf9,
      4,
      0,
      0x08,
      0x04,
      0,
      0,
      0x2c,
      0,
      0,
      0,
      0,
      1,
      0,
      1,
      0,
      0,
      2,
      2,
      0x4c,
      0x01,
      0x00,
    ];
    final gif = Uint8List.fromList(<int>[
      ...'GIF89a'.codeUnits,
      1,
      0,
      1,
      0,
      0x00,
      0,
      0,
      ...frame,
      ...frame,
      ...frame,
      0x3b,
    ]);

    Object? caught;
    try {
      scrubImageMetadataBytes(gif, 'image/gif');
    } on Object catch (error) {
      caught = error;
    }

    expect(caught, isA<FormatException>());
    expect(
      userFacingError(caught!),
      'Animated images can be at most 30 seconds long.',
    );
  });
}

Uint8List _isoBox(String type, List<int> contents) {
  final bytes = Uint8List(contents.length + 8);
  ByteData.sublistView(bytes).setUint32(0, bytes.length);
  bytes.setRange(4, 8, type.codeUnits);
  bytes.setRange(8, bytes.length, contents);
  return bytes;
}
