import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:isolate';
import 'dart:math';
import 'dart:typed_data';

import 'package:cryptography/cryptography.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:kaede_mobile/src/storage/crypto_worker.dart';
import 'package:path/path.dart' as p;
import 'package:path_provider/path_provider.dart';
import 'package:sqflite/sqflite.dart';

final class LocalDatabase {
  LocalDatabase._(this.database, this._cipher, this._cacheRoot);

  // Drafts, the outbox and safety records retain their original key. Only
  // replaceable message pages and downloaded media use the cache root.
  final List<int>? _cacheRoot;
  final _keys = <(String, String), Future<_LocalCipher>>{};

  Future<_LocalCipher> _scoped(String account, String purpose) =>
      _keys.putIfAbsent((account, purpose), () async {
        final key = await Hkdf(hmac: Hmac.sha256(), outputLength: 32).deriveKey(
          secretKey: SecretKey(_cacheRoot!),
          nonce: utf8.encode('kaede.mobile.cache.v2'),
          info: utf8.encode(jsonEncode([account, purpose])),
        );
        return _LocalCipher(await key.extractBytes(), _cipher._worker, true);
      });

  bool _unavailable(String kind) =>
      _cacheRoot == null && kind.startsWith('messages:');

  Future<_LocalCipher> _snapshotCipher(String account, String kind) =>
      kind.startsWith('messages:')
          ? _scoped(account, 'messages')
          : Future.value(_cipher);

  final Database database;
  final _LocalCipher _cipher;

  /// Test-only factory: wraps an injected [Database] (for example a no-op
  /// test double) and skips the path_provider, sqflite and secure-storage
  /// channel setup by generating an ephemeral cipher key in memory.
  @visibleForTesting
  static Future<LocalDatabase> openWithDatabase(Database database) async {
    final random = Random.secure();
    final key = List<int>.generate(32, (_) => random.nextInt(256));
    return LocalDatabase._(database, _LocalCipher(key),
        List<int>.generate(32, (_) => random.nextInt(256)));
  }

  static Future<LocalDatabase> open() async {
    final directory = await getApplicationSupportDirectory();
    // Version 1 stored cached message bodies as plaintext. Start with a new
    // encrypted-payload database and remove the legacy cache rather than
    // trying to copy sensitive data through another plaintext transaction.
    final legacyPath = p.join(directory.path, 'kaede-mobile.db');
    if (await databaseExists(legacyPath)) await deleteDatabase(legacyPath);
    final cipher = await _LocalCipher.create();
    List<int>? cacheRoot;
    try {
      cacheRoot =
          (await _LocalCipher.create('kaede.mobile.disposable.v2')).keyBytes;
    } on PlatformException {
      // Never downgrade to the durable key or overwrite a locked cache.
      // The chat timeline still works from in-memory state.
    }
    final db = await openDatabase(
      p.join(directory.path, 'kaede-mobile-secure.db'),
      version: 4,
      onConfigure: (database) async {
        await database.execute('PRAGMA foreign_keys = ON');
        await database.execute('PRAGMA auto_vacuum = FULL');
        // journal_mode is a query-style PRAGMA: SQLite returns the mode it
        // actually selected. Android rejects it through execute(), leaving
        // the app on the native launch screen before runApp can be reached.
        await database.rawQuery('PRAGMA journal_mode = WAL');
      },
      onCreate: (database, _) async {
        await database.execute('''
          CREATE TABLE snapshots (
            account_key TEXT NOT NULL,
            kind TEXT NOT NULL,
            entity_key TEXT NOT NULL,
            payload TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (account_key, kind, entity_key)
          )
        ''');
        await database.execute('''
          CREATE TABLE outbox (
            nonce TEXT PRIMARY KEY,
            account_key TEXT NOT NULL,
            channel_ref TEXT NOT NULL,
            payload TEXT NOT NULL,
            state TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            last_error TEXT
          )
        ''');
        await database.execute(
          'CREATE INDEX outbox_due_idx ON outbox(account_key, state, next_attempt_at)',
        );
        await database.execute('''
          CREATE TABLE metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
          )
        ''');
        await createMediaCache(database);
      },
      onUpgrade: (database, oldVersion, _) async {
        if (oldVersion == 3) {
          await database
              .execute('ALTER TABLE device_media RENAME TO legacy_media');
          await database.execute('DROP INDEX IF EXISTS device_media_owner');
        }
        await createMediaCache(database);
        if (oldVersion == 3) {
          await database.execute("""
            INSERT INTO media_objects SELECT account_key, path,
              SUM(length(CAST(payload AS BLOB))), MAX(used) FROM legacy_media
              GROUP BY account_key, path
          """);
          await database.execute("""
            INSERT INTO media_chunks SELECT account_key,path,part,payload FROM legacy_media
          """);
          await database.execute("""
            INSERT INTO device_media SELECT account_key,kind,entity_key,path,path
              FROM legacy_media WHERE part=0
          """);
          await database.execute('DROP TABLE legacy_media');
        }
        if (oldVersion >= 2) return;
        // Version 1 encrypted the message payload but left its destination in
        // plaintext. Encrypt existing destinations in place so a copied app
        // database does not disclose who the user was trying to contact.
        final rows = await database.query(
          'outbox',
          columns: const <String>['nonce', 'channel_ref'],
        );
        for (final row in rows) {
          final channelRef = row['channel_ref']! as String;
          if (channelRef.startsWith('v1:')) continue;
          await database.update(
            'outbox',
            <String, Object?>{
              'channel_ref': await cipher.encryptString(channelRef),
            },
            where: 'nonce = ?',
            whereArgs: <Object?>[row['nonce']],
          );
        }
      },
    );
    if (cacheRoot != null) await reconcileCacheKey(db, cacheRoot);
    final worker = await CacheCryptoWorker.start(cipher.keyBytes);
    final local = LocalDatabase._(
      db,
      _LocalCipher(cipher._keyBytes, worker),
      cacheRoot,
    );
    final prefs =
        await db.query('metadata', where: 'key=?', whereArgs: ['media_cache']);
    if (prefs.isNotEmpty) {
      final values = (prefs.single['value']! as String).split(',');
      final saved = int.tryParse(values.first);
      final limit = saved == null ? null : min(saved, maximumMediaLimit);
      final days = int.tryParse(values.last);
      if (limit != null && validMediaLimit(limit) && mediaAges.contains(days)) {
        local.mediaLimit = limit;
        local.mediaDays = days!;
      }
    }
    // An interrupted large transfer may leave encrypted chunks without any
    // published snapshot link. They cannot be used for playback.
    if (cacheRoot != null) {
      await db.delete('media_objects', where: 'NOT $_linked');
      await local.pruneDeviceCache();
    }
    return local;
  }

  // A missing marker identifies legacy single-key caches. Changing the key
  // and retiring its ciphertext must be atomic across interrupted launches.
  @visibleForTesting
  static Future<void> reconcileCacheKey(Database db, List<int> root) async {
    final fingerprint = base64UrlEncode((await Sha256().hash(root)).bytes);
    await db.transaction((tx) async {
      final rows = await tx
          .query('metadata', where: 'key=?', whereArgs: ['disposable_key_v2']);
      if (rows.isNotEmpty && rows.single['value'] == fingerprint) return;
      await tx.delete('media_objects');
      await tx.delete('snapshots', where: "kind GLOB 'messages:*'");
      await tx.insert(
          'metadata', {'key': 'disposable_key_v2', 'value': fingerprint},
          conflictAlgorithm: ConflictAlgorithm.replace);
    });
  }

  // Payloads remain in encrypted chunks below Android's cursor window.
  // Two separately authorized messages can reference one account-scoped blob.
  static Future<void> createMediaCache(Database db) async {
    await db.execute('''
      CREATE TABLE IF NOT EXISTS media_objects (
        account_key TEXT NOT NULL, object_key TEXT NOT NULL,
        bytes INTEGER NOT NULL, used INTEGER NOT NULL,
        PRIMARY KEY(account_key, object_key)
      )
    ''');
    await db.execute('''
      CREATE TABLE IF NOT EXISTS media_chunks (
        account_key TEXT NOT NULL, object_key TEXT NOT NULL,
        part INTEGER NOT NULL, payload BLOB NOT NULL,
        PRIMARY KEY(account_key, object_key, part),
        FOREIGN KEY(account_key, object_key)
          REFERENCES media_objects(account_key, object_key) ON DELETE CASCADE
      )
    ''');
    await db.execute('''
      CREATE TABLE IF NOT EXISTS device_media (
        account_key TEXT NOT NULL, kind TEXT NOT NULL, entity_key TEXT NOT NULL,
        path TEXT NOT NULL, object_key TEXT NOT NULL,
        PRIMARY KEY(account_key, path),
        FOREIGN KEY(account_key, kind, entity_key)
          REFERENCES snapshots(account_key, kind, entity_key) ON DELETE CASCADE,
        FOREIGN KEY(account_key, object_key)
          REFERENCES media_objects(account_key, object_key) ON DELETE CASCADE
      )
    ''');
    await db.execute(
        'CREATE INDEX IF NOT EXISTS device_media_owner ON device_media(account_key, kind, entity_key)');
    await db.execute(
        'CREATE INDEX IF NOT EXISTS device_media_link ON device_media(account_key, object_key)');
    await db.execute('''
      CREATE TRIGGER IF NOT EXISTS media_link_removed AFTER DELETE ON device_media
      BEGIN
        DELETE FROM media_objects WHERE account_key=OLD.account_key
          AND object_key=OLD.object_key AND NOT EXISTS (
            SELECT 1 FROM device_media
            WHERE account_key=OLD.account_key AND object_key=OLD.object_key
          );
      END
    ''');
  }

  static const _mib = 1024 * 1024;
  static const _gib = 1024 * _mib;
  static const maxMediaBytes = 128 * _mib;
  static const _batchParts = 4;
  final _writing = <(String, String), Completer<void>>{};
  static const _partSize = 256 * 1024;
  int mediaGeneration = 0;
  static const automaticMediaLimit = -1;
  static const maximumMediaLimit = 2560;
  static const mediaLimits = [
    automaticMediaLimit,
    0,
    64,
    128,
    256,
    512,
    1024,
    2048,
    maximumMediaLimit
  ];
  static const mediaAges = [7, 30, 90, 0];
  static const _storage = MethodChannel('chat.kaede.mobile/storage');
  int mediaLimit = automaticMediaLimit;
  int mediaDays = 30;
  int? _available;
  int _nextBudgetCheck = 0;

  static bool validMediaLimit(int value) =>
      value >= automaticMediaLimit && value <= maximumMediaLimit;

  static int mediaBudget(int preference, int? available, int reclaimable) {
    if (preference == 0 || (available != null && available < _gib)) return 0;
    if (preference != automaticMediaLimit) {
      return min(maximumMediaLimit, preference) * _mib;
    }
    if (available == null) return 128 * _mib;
    return min(maximumMediaLimit * _mib, (available + reclaimable) ~/ 50);
  }

  int effectiveMediaBytes = 128 * _mib;
  bool get mediaPaused => _available != null && _available! < 2 * _gib;
  bool get mediaReduced => _available != null && _available! < 5 * _gib;
  bool canCacheMedia(int size) =>
      _cacheRoot != null &&
      mediaLimit != 0 &&
      !mediaPaused &&
      size > 0 &&
      size <= (mediaReduced ? 512 * 1024 : maxMediaBytes);

  Future<int?> _freeSpace() async {
    try {
      final bytes = await _storage.invokeMethod<int>('availableBytes');
      return bytes != null && bytes >= 0 ? bytes : null;
    } on Object {
      // Platform may not expose disk space. Use a conservative automatic cap.
      return null;
    }
  }

  Future<({int messages, int media})> cacheUsage(String account) async {
    await _refreshBudget();
    final totals = await database.rawQuery("""
      SELECT
        (SELECT coalesce(sum(length(cast(payload AS BLOB))),0) FROM snapshots
         WHERE account_key=? AND kind LIKE 'messages:%') AS messages,
        (SELECT coalesce(sum(bytes),0) FROM media_objects
         WHERE account_key=?) AS media
    """, [account, account]);
    return (
      messages: totals.single['messages']! as int,
      media: totals.single['media']! as int
    );
  }

  Future<void> configureMedia(String account, int limit, int days) async {
    if (!validMediaLimit(limit) || !mediaAges.contains(days)) {
      throw ArgumentError();
    }
    mediaGeneration++;
    final free = await _freeSpace();
    await database.transaction((tx) async {
      await tx.insert(
          'metadata', {'key': 'media_cache', 'value': '$limit,$days'},
          conflictAlgorithm: ConflictAlgorithm.replace);
      await _trimMedia(tx, limit, days, free);
    });
    _available = free;
    mediaLimit = limit;
    mediaDays = days;
    mediaGeneration++;
  }

  Future<void> _refreshBudget() async {
    _nextBudgetCheck = DateTime.now().millisecondsSinceEpoch +
        const Duration(minutes: 1).inMilliseconds;
    final free = await _freeSpace();
    _available = free;
    await database
        .transaction((tx) => _trimMedia(tx, mediaLimit, mediaDays, free));
  }

  // One device-wide budget, with independent ownership and access per account.
  Future<bool> _trimMedia(Transaction tx, int limit, int days, int? free,
      {int incoming = 0}) async {
    if (days != 0) {
      await tx.delete('media_objects', where: 'used < ?', whereArgs: [
        DateTime.now().subtract(Duration(days: days)).millisecondsSinceEpoch
      ]);
    }
    var total = Sqflite.firstIntValue(
        await tx.rawQuery('SELECT COALESCE(SUM(bytes),0) FROM media_objects'))!;
    final budget = mediaBudget(limit, free, total);
    effectiveMediaBytes = budget;
    if (budget == 0) {
      if (total > 0) await tx.delete('media_objects');
      return false;
    }
    if (incoming > budget) return false;
    if ((total + incoming) * 10 < budget * 9) return true;
    // Unlinked objects are writes in progress. Count their bytes against
    // the hard limit, but evict only complete objects, oldest first.
    final oldest =
        await tx.query('media_objects', where: _linked, orderBy: 'used ASC');
    for (final item in oldest) {
      if ((total + incoming) * 10 <= budget * 8) break;
      if (incoming == 0 && total == item['bytes'] && total <= budget) break;
      await tx.delete('media_objects',
          where: 'account_key=? AND object_key=?',
          whereArgs: [item['account_key'], item['object_key']]);
      total -= item['bytes']! as int;
    }
    return total + incoming <= budget;
  }

  Future<void> pruneDeviceCache() async {
    await _refreshBudget();
    await database.delete('snapshots',
        where: "kind LIKE 'messages:%' AND updated_at < ?",
        whereArgs: [
          DateTime.now()
              .subtract(const Duration(days: 30))
              .millisecondsSinceEpoch
        ]);
  }

  Future<void> discardMedia(String account, String path) async {
    await database.delete('device_media',
        where: 'account_key=? AND path=?', whereArgs: [account, path]);
  }

  Future<void> removeCachedMessages(String account, Set<String> refs) async {
    mediaGeneration++;
    if (refs.isEmpty) return;
    final keys = refs.toList();
    for (var start = 0; start < keys.length; start += 250) {
      final batch = keys.skip(start).take(250).toList();
      await database.delete('snapshots',
          where:
              "account_key = ? AND kind LIKE 'messages:%' AND entity_key IN (${List.filled(batch.length, '?').join(',')})",
          whereArgs: [account, ...batch]);
    }
  }

  static Stream<File> temporaryMedia() async* {
    final directory = await getTemporaryDirectory();
    await for (final entry in directory.list(followLinks: false)) {
      if (entry is File &&
          entry.uri.pathSegments.last.startsWith('kaede-media-')) {
        yield entry;
      }
    }
  }

  Future<void> clearDeviceCache(String account) async {
    mediaGeneration++;
    await clearSnapshotsWithPrefix(account, 'messages:');
  }

  static const _linked = '''EXISTS (
    SELECT 1 FROM device_media d WHERE d.account_key=media_objects.account_key
    AND d.object_key=media_objects.object_key
  )''';

  // Authenticate each chunk's account, identity, position and expected count
  // with its bytes, without paying the storage cost of base64-encoded media.
  static Uint8List _mediaHeader(
          String account, String object, int index, int count) =>
      utf8.encode(jsonEncode(['media-v1', account, object, index, count]));

  // For instances without opaque identities, deduplicate only after
  // download. Keep the digest device- and account-private and stream large
  // files off the UI isolate. This key never authorizes another path.
  static Future<String> _localIdentity(String account, List<int> key,
          {List<int>? bytes, String? file}) =>
      Isolate.run(() async {
        final sink = await Hmac.sha256().newMacSink(secretKey: SecretKey(key));
        sink.add(utf8.encode(jsonEncode(['media-local-v1', account])));
        if (bytes != null) {
          sink.add(bytes);
        } else {
          await for (final chunk in File(file!).openRead()) {
            sink.add(chunk);
          }
        }
        sink.close();
        return 'local:${base64UrlEncode((await sink.mac()).bytes)}';
      });

  Future<void> saveMedia(String account, String channel, String message,
      String path, List<int> bytes, int generation,
      {String? identity}) async {
    if (generation != mediaGeneration || !canCacheMedia(bytes.length)) return;
    final data = Uint8List.fromList(bytes);
    final object = identity ??
        await _localIdentity(
            account, (await _scoped(account, 'dedup')).keyBytes,
            bytes: data);
    await _storeMedia(
        account,
        channel,
        message,
        path,
        object,
        generation,
        data.length,
        (start, length) async =>
            Uint8List.sublistView(data, start, start + length));
  }

  Future<void> saveMediaFile(String account, String channel, String message,
      String path, File file, int generation,
      {String? identity}) async {
    final stat = await file.stat();
    if (generation != mediaGeneration || !canCacheMedia(stat.size)) return;
    final object = identity ??
        await _localIdentity(
            account, (await _scoped(account, 'dedup')).keyBytes,
            file: file.path);
    final input = await file.open();
    try {
      await _storeMedia(
          account, channel, message, path, object, generation, stat.size,
          (offset, length) async {
        final bytes = await input.read(length);
        if (offset + length == stat.size &&
            (await file.stat()).modified != stat.modified) {
          throw const FileSystemException('Media changed during caching.');
        }
        return bytes;
      });
    } finally {
      await input.close();
    }
  }

  Future<void> _storeMedia(
      String account,
      String channel,
      String message,
      String path,
      String object,
      int generation,
      int length,
      Future<List<int>> Function(int, int) read) async {
    final key = (account, object);
    // A second authorized path must acquire its own reference even if
    // the same bytes are still being encrypted by another request.
    while (_writing.containsKey(key)) {
      await _writing[key]!.future;
    }
    if (generation != mediaGeneration || !canCacheMedia(length)) return;
    _writing[key] = Completer<void>();
    final count = (length + _partSize - 1) ~/ _partSize;
    var published = false;
    try {
      _available = await _freeSpace();
      if (!canCacheMedia(length)) {
        if (_available != null && _available! < _gib) await _refreshBudget();
        return;
      }
      // The largest index has the longest header. Include the AES-GCM nonce
      // and tag in the estimate before evicting other files for this upload.
      final overhead =
          _mediaHeader(account, object, count - 1, count).length + 28;
      if (length + count * overhead > effectiveMediaBytes) return;
      final now = DateTime.now().millisecondsSinceEpoch;
      published = await database.transaction((tx) async {
        if (generation != mediaGeneration) return false;
        final found = await tx.update('media_objects', {'used': now},
            where: 'account_key=? AND object_key=? AND $_linked',
            whereArgs: [account, object]);
        if (found == 0) return false;
        await _link(tx, account, channel, message, path, object);
        return true;
      });
      if (published) return;
      var stored = 0;
      for (var start = 0; start < count; start += _batchParts) {
        if (generation != mediaGeneration || !canCacheMedia(length)) return;
        final batchEnd = min(count, start + _batchParts);
        final items = <List<int>>[];
        for (var i = start; i < batchEnd; i++) {
          final offset = i * _partSize;
          final size = min(_partSize, length - offset);
          final data = await read(offset, size);
          if (data.length != size) return;
          items.add((BytesBuilder(copy: false)
                ..add(_mediaHeader(account, object, i, count))
                ..add(data))
              .takeBytes());
        }
        final encrypted =
            await (await _scoped(account, 'media')).encryptMedia(items);
        final size = encrypted.fold<int>(0, (sum, item) => sum + item.length);
        // Keep database transactions short so playback and chat updates can
        // continue while a large video is encrypted on the worker isolate.
        final proceed = await database.transaction((tx) async {
          if (generation != mediaGeneration || !canCacheMedia(length)) {
            return false;
          }
          if (!await _trimMedia(tx, mediaLimit, mediaDays, _available,
              incoming: size)) {
            return false;
          }
          stored += size;
          if (stored > effectiveMediaBytes) return false;
          if (start == 0) {
            await tx.insert('media_objects', {
              'account_key': account,
              'object_key': object,
              'bytes': stored,
              'used': now
            });
          } else {
            final updated = await tx.update('media_objects', {'bytes': stored},
                where: 'account_key=? AND object_key=?',
                whereArgs: [account, object]);
            if (updated == 0) return false;
          }
          final batch = tx.batch();
          for (var i = start; i < batchEnd; i++) {
            batch.insert('media_chunks', {
              'account_key': account,
              'object_key': object,
              'part': i,
              'payload': encrypted[i - start]
            });
          }
          await batch.commit(noResult: true);
          if (batchEnd == count) {
            await _link(tx, account, channel, message, path, object);
          }
          return true;
        });
        if (!proceed) return;
      }
      published = true;
    } finally {
      try {
        if (!published) {
          await database.delete('media_objects',
              where: 'account_key=? AND object_key=? AND NOT $_linked',
              whereArgs: [account, object]);
        }
      } finally {
        _writing.remove(key)!.complete();
      }
    }
  }

  Future<void> _link(Transaction tx, String account, String channel,
      String message, String path, String object) async {
    await tx.delete('device_media',
        where: 'account_key=? AND path=? AND object_key<>?',
        whereArgs: [account, path, object]);
    await tx.insert(
        'device_media',
        {
          'account_key': account,
          'kind': 'messages:$channel',
          'entity_key': message,
          'path': path,
          'object_key': object
        },
        conflictAlgorithm: ConflictAlgorithm.ignore);
  }

  Future<List<int>?> cachedMedia(String account, String path,
      {String? identity, String? channel, String? message}) async {
    final bytes = BytesBuilder(copy: false);
    final found = await _copyMedia(account, path, identity, channel, message,
        (chunk) async => bytes.add(chunk));
    return found ? bytes.takeBytes() : null;
  }

  Future<bool> restoreMediaFile(String account, String path, File destination,
      {String? identity, String? channel, String? message}) async {
    final temp = File('${destination.path}.part');
    RandomAccessFile? output;
    var finished = false;
    try {
      final found = await _copyMedia(account, path, identity, channel, message,
          (chunk) async {
        final sink = output ??= await temp.open(mode: FileMode.write);
        await sink.writeFrom(chunk);
      });
      if (!found) return false;
      await output?.close();
      output = null;
      await temp.rename(destination.path);
      finished = true;
      return true;
    } finally {
      await output?.close();
      if (!finished && await temp.exists()) await temp.delete();
    }
  }

  Future<bool> _copyMedia(
      String account,
      String path,
      String? identity,
      String? channel,
      String? message,
      Future<void> Function(List<int>) write) async {
    final now = DateTime.now().millisecondsSinceEpoch;
    final generation = mediaGeneration;
    if (_cacheRoot == null || mediaLimit == 0) return false;
    if (now >= _nextBudgetCheck) await _refreshBudget();
    if (effectiveMediaBytes == 0) return false;
    final minimum =
        mediaDays == 0 ? 0 : now - Duration(days: mediaDays).inMilliseconds;
    late final String object;
    final count = await database.transaction((tx) async {
      if (identity == null) {
        final links = await tx.query('device_media',
            columns: ['object_key'],
            where: 'account_key=? AND path=?',
            whereArgs: [account, path]);
        if (links.isEmpty) return 0;
        object = links.single['object_key']! as String;
        // Server aliases require a fresh matching identity. Local hashes
        // and legacy path keys are usable only via the original path.
        if (object != path && !object.startsWith('local:')) return 0;
      } else {
        object = identity;
      }
      final found = await tx.update('media_objects', {'used': now},
          where: 'account_key=? AND object_key=? AND used>=? AND $_linked',
          whereArgs: [account, object, minimum]);
      if (found == 0) return 0;
      if (identity != null && channel != null && message != null) {
        await _link(tx, account, channel, message, path, object);
      }
      return Sqflite.firstIntValue(await tx.rawQuery(
          'SELECT count(*) FROM media_chunks WHERE account_key=? AND object_key=?',
          [account, object]))!;
    });
    if (count == 0 || count > maxMediaBytes ~/ _partSize) return false;
    for (var start = 0; start < count; start += _batchParts) {
      if (generation != mediaGeneration) return false;
      final rows = await database.query('media_chunks',
          columns: ['payload'],
          where: 'account_key=? AND object_key=? AND part>=?',
          whereArgs: [account, object, start],
          orderBy: 'part',
          limit: _batchParts);
      if (rows.length != min(count - start, _batchParts)) return false;
      final parts = await (await _scoped(account, 'media'))
          .decryptMedia([for (final row in rows) row['payload']!]);
      for (var i = 0; i < parts.length; i++) {
        final part = parts[i];
        final header = _mediaHeader(account, object, start + i, count);
        if (generation != mediaGeneration ||
            part.length <= header.length ||
            !listEquals(header, part.sublist(0, header.length))) {
          return false;
        }
        await write(part.sublist(header.length));
      }
    }
    return generation == mediaGeneration;
  }

  Future<void> putSnapshot(
    String accountKey,
    String kind,
    String entityKey,
    Object? payload,
  ) =>
      upsertSnapshots(accountKey, kind, {entityKey: payload});

  Future<List<Map<String, Object?>>> snapshots(
      String accountKey, String kind) async {
    if (_unavailable(kind)) return [];
    final rows = await database.query(
      'snapshots',
      columns: const <String>['payload'],
      where: 'account_key = ? AND kind = ?',
      whereArgs: <Object?>[accountKey, kind],
      orderBy: 'updated_at ASC',
    );
    final values =
        await (await _snapshotCipher(accountKey, kind)).decryptJsonBatch(
      rows.map((row) => row['payload']! as String).toList(),
    );
    return values.whereType<Map<Object?, Object?>>().map((value) {
      return value.map((key, item) => MapEntry('$key', item));
    }).toList();
  }

  Future<void> removeSnapshot(
          String accountKey, String kind, String entityKey) =>
      database.delete(
        'snapshots',
        where: 'account_key = ? AND kind = ? AND entity_key = ?',
        whereArgs: <Object?>[accountKey, kind, entityKey],
      );

  /// Enumerates encrypted snapshots for durable safety reconciliation, including
  /// conversations that have not been opened in this session.
  Future<List<Map<String, Object?>>> safetySnapshots(String accountKey) async {
    final rows = await database.query('snapshots',
        columns: const ['kind', 'payload'],
        where: 'account_key = ? AND kind != ?',
        whereArgs: [accountKey, 'content_safety']);
    return [
      for (final row in rows)
        if (!_unavailable(row['kind']! as String))
          Map<String, Object?>.from(
              await (await _snapshotCipher(accountKey, row['kind']! as String))
                  .decryptJson(row['payload']! as String) as Map),
    ];
  }

  Future<void> purgeSafetySnapshots(
    String accountKey,
    bool Function(Object?) blocked,
  ) async {
    final rows = await database.query('snapshots',
        where: 'account_key = ? AND kind != ?',
        whereArgs: [accountKey, 'content_safety']);
    for (final row in rows) {
      if (_unavailable(row['kind']! as String)) continue;
      if (blocked(
          await (await _snapshotCipher(accountKey, row['kind']! as String))
              .decryptJson(row['payload']! as String))) {
        await removeSnapshot(
            accountKey, row['kind']! as String, row['entity_key']! as String);
      }
    }
  }

  Future<void> clearSnapshots(String accountKey, String kind) =>
      database.delete(
        'snapshots',
        where: 'account_key = ? AND kind = ?',
        whereArgs: <Object?>[accountKey, kind],
      );

  Future<void> replaceSnapshots(
    String accountKey,
    String kind,
    Map<String, Object?> values,
  ) async {
    if (_unavailable(kind)) return;
    final now = DateTime.now().millisecondsSinceEpoch;
    final keys = values.keys.toList();
    final encrypted = Map<String, String>.fromIterables(
      keys,
      await (await _snapshotCipher(accountKey, kind))
          .encryptJsonBatch(values.values.toList()),
    );
    await database.transaction((transaction) async {
      await transaction.delete(
        'snapshots',
        where: 'account_key = ? AND kind = ?',
        whereArgs: <Object?>[accountKey, kind],
      );
      for (final entry in encrypted.entries) {
        await transaction.insert('snapshots', <String, Object?>{
          'account_key': accountKey,
          'kind': kind,
          'entity_key': entry.key,
          'payload': entry.value,
          'updated_at': now,
        });
      }
    });
  }

  /// Replaces several snapshot kinds in one transaction.
  ///
  /// Navigation state is a single logical snapshot. Updating each list in a
  /// separate transaction allowed an interrupted write to pair a new guild
  /// list with stale identity or preference data on the next offline launch.
  Future<void> replaceSnapshotGroups(
    String accountKey,
    Map<String, Map<String, Object?>> groups,
  ) async {
    final now = DateTime.now().millisecondsSinceEpoch;
    final encrypted = <String, Map<String, String>>{};
    for (final group in groups.entries) {
      if (_unavailable(group.key)) continue;
      final cipher = await _snapshotCipher(accountKey, group.key);
      encrypted[group.key] = Map.fromIterables(group.value.keys,
          await cipher.encryptJsonBatch(group.value.values.toList()));
    }
    await database.transaction((transaction) async {
      for (final group in encrypted.entries) {
        await transaction.delete(
          'snapshots',
          where: 'account_key = ? AND kind = ?',
          whereArgs: <Object?>[accountKey, group.key],
        );
        for (final entry in group.value.entries) {
          await transaction.insert('snapshots', <String, Object?>{
            'account_key': accountKey,
            'kind': group.key,
            'entity_key': entry.key,
            'payload': entry.value,
            'updated_at': now,
          });
        }
      }
    });
  }

  Future<void> clearSnapshotsWithPrefix(String accountKey, String prefix) =>
      database.delete(
        'snapshots',
        where: 'account_key = ? AND kind LIKE ? ESCAPE \'\\\'',
        whereArgs: <Object?>[
          accountKey,
          '${prefix.replaceAll(r'\\', r'\\\\').replaceAll('%', r'\\%').replaceAll('_', r'\\_')}%',
        ],
      );

  /// Deletes the rows of [kind] whose [entityKey] is not in [keepKeys].
  ///
  /// Used as the steady-state alternative to rewriting the whole
  /// newest-250 window on every incoming message: a single indexed
  /// `DELETE ... NOT IN` removes only the rows that fell out of the window.
  Future<void> trimSnapshotRows(
    String accountKey,
    String kind,
    List<String> keepKeys,
  ) {
    if (keepKeys.isEmpty) {
      return clearSnapshots(accountKey, kind);
    }
    final placeholders = List<String>.filled(keepKeys.length, '?').join(', ');
    return database.delete(
      'snapshots',
      where:
          'account_key = ? AND kind = ? AND entity_key NOT IN ($placeholders)',
      whereArgs: <Object?>[accountKey, kind, ...keepKeys],
    );
  }

  /// Inserts or replaces the [values] rows of [kind] in one batch.
  ///
  /// The encrypted-payload equivalent of a partial rewrite: rows that are
  /// untouched on disk keep their rowid and are not re-encrypted or
  /// reinserted.
  Future<void> upsertSnapshots(
    String accountKey,
    String kind,
    Map<String, Object?> values,
  ) async {
    if (values.isEmpty) return;
    if (_unavailable(kind)) return;
    final now = DateTime.now().millisecondsSinceEpoch;
    final keys = values.keys.toList();
    final encrypted = Map<String, String>.fromIterables(
      keys,
      await (await _snapshotCipher(accountKey, kind))
          .encryptJsonBatch(values.values.toList()),
    );
    await database.transaction((transaction) async {
      for (final entry in encrypted.entries) {
        // REPLACE deletes the parent first and would cascade to unchanged media.
        await transaction.rawInsert("""
          INSERT INTO snapshots(account_key,kind,entity_key,payload,updated_at)
          VALUES (?,?,?,?,?) ON CONFLICT(account_key,kind,entity_key)
          DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at
        """, [accountKey, kind, entry.key, entry.value, now]);
      }
    });
  }

  Future<void> purgeAccount(String accountKey) async {
    _keys.removeWhere((key, _) => key.$1 == accountKey);
    await database.transaction((transaction) async {
      await transaction.delete('snapshots',
          where: 'account_key = ?', whereArgs: <Object?>[accountKey]);
      await transaction.delete('outbox',
          where: 'account_key = ?', whereArgs: <Object?>[accountKey]);
    });
  }

  Future<void> enqueue({
    required String nonce,
    required String accountKey,
    required String channelRef,
    required Map<String, Object?> payload,
  }) async =>
      database.insert(
        'outbox',
        <String, Object?>{
          'nonce': nonce,
          'account_key': accountKey,
          'channel_ref': await _cipher.encryptString(channelRef),
          'payload': await _cipher.encryptJson(payload),
          'state': 'pending',
          'attempts': 0,
          'next_attempt_at': 0,
          'created_at': DateTime.now().millisecondsSinceEpoch,
        },
        conflictAlgorithm: ConflictAlgorithm.ignore,
      );

  Future<List<OutboxItem>> dueOutbox(String accountKey,
      {int limit = 25}) async {
    final rows = await database.query(
      'outbox',
      where:
          "account_key = ? AND state IN ('pending', 'retry') AND next_attempt_at <= ?",
      whereArgs: <Object?>[accountKey, DateTime.now().millisecondsSinceEpoch],
      orderBy: 'created_at ASC',
      limit: limit,
    );
    return Future.wait(rows.map(_outboxItem));
  }

  Future<List<OutboxItem>> outboxForAccount(String accountKey) async {
    final rows = await database.query(
      'outbox',
      where: 'account_key = ?',
      whereArgs: <Object?>[accountKey],
      orderBy: 'created_at ASC',
    );
    return Future.wait(rows.map(_outboxItem));
  }

  Future<void> completeOutbox(String nonce) => database
      .delete('outbox', where: 'nonce = ?', whereArgs: <Object?>[nonce]);

  Future<void> retryOutbox(String nonce, int attempts, String error) async =>
      database.update(
        'outbox',
        <String, Object?>{
          'state': attempts >= 8 ? 'failed' : 'retry',
          'attempts': attempts,
          'next_attempt_at': DateTime.now()
              .add(outboxRetryDelay(attempts))
              .millisecondsSinceEpoch,
          'last_error': await _cipher.encryptString(error),
        },
        where: 'nonce = ?',
        whereArgs: <Object?>[nonce],
      );

  Future<void> failOutbox(String nonce, String error) async => database.update(
        'outbox',
        <String, Object?>{
          'state': 'failed',
          'last_error': await _cipher.encryptString(error),
        },
        where: 'nonce = ?',
        whereArgs: <Object?>[nonce],
      );

  Future<void> retryOutboxNow(String nonce) => database.update(
        'outbox',
        <String, Object?>{
          'state': 'pending',
          'next_attempt_at': 0,
          'last_error': null,
        },
        where: 'nonce = ?',
        whereArgs: <Object?>[nonce],
      );

  Future<void> updateOutboxPayload(
    String nonce,
    Map<String, Object?> payload,
  ) async =>
      database.update(
        'outbox',
        <String, Object?>{'payload': await _cipher.encryptJson(payload)},
        where: 'nonce = ?',
        whereArgs: <Object?>[nonce],
      );

  Future<void> deleteOutbox(String nonce) => database.delete(
        'outbox',
        where: 'nonce = ?',
        whereArgs: <Object?>[nonce],
      );

  Future<OutboxItem> _outboxItem(Map<String, Object?> row) async {
    final payload = await _cipher.decryptJson(row['payload']! as String);
    final rawError = row['last_error'] as String?;
    return OutboxItem(
      nonce: row['nonce']! as String,
      channelRef: await _cipher.decryptString(row['channel_ref']! as String),
      payload: Map<String, Object?>.from(payload! as Map),
      attempts: row['attempts']! as int,
      state: row['state']! as String,
      createdAt: DateTime.fromMillisecondsSinceEpoch(row['created_at']! as int),
      lastError:
          rawError == null ? null : await _cipher.decryptString(rawError),
    );
  }

  Future<void> close() async {
    _keys.clear();
    await _cipher._worker?.close();
    await database.close();
  }
}

/// Exponential retry bounded at one minute so offline sends neither hammer the
/// home instance nor disappear for an unexpectedly long period after it
/// recovers. This is pure to keep the durable-outbox policy regression tested.
Duration outboxRetryDelay(int attempts) =>
    Duration(seconds: 1 << attempts.clamp(0, 6).toInt());

final class OutboxItem {
  const OutboxItem({
    required this.nonce,
    required this.channelRef,
    required this.payload,
    required this.attempts,
    required this.state,
    required this.createdAt,
    this.lastError,
  });

  final String nonce;
  final String channelRef;
  final Map<String, Object?> payload;
  final int attempts;
  final String state;
  final DateTime createdAt;
  final String? lastError;
}

final class _LocalCipher {
  _LocalCipher(this._keyBytes, [this._worker, this._scoped = false])
      : _key = SecretKey(_keyBytes);

  static const _storage = FlutterSecureStorage(
    aOptions: AndroidOptions(encryptedSharedPreferences: true),
    iOptions: IOSOptions(
      accessibility: KeychainAccessibility.first_unlock_this_device,
      synchronizable: false,
    ),
  );
  static const _storageKey = 'kaede.mobile.cache-key.v1';
  static final _algorithm = AesGcm.with256bits();

  final SecretKey _key;
  final List<int> _keyBytes;

  /// When present, the AES-GCM primitive runs on a background isolate. All
  /// envelope formatting and validation still happen here so the on-disk
  /// format and error behavior are identical to the direct path.
  final CacheCryptoWorker? _worker;
  final bool _scoped;
  List<int>? get _override => _scoped ? _keyBytes : null;

  List<int> get keyBytes => _keyBytes;

  static Future<_LocalCipher> create([String name = _storageKey]) async {
    final stored = await _storage.read(key: name);
    if (stored != null) {
      try {
        final bytes = base64Url.decode(stored);
        if (bytes.length == 32) return _LocalCipher(bytes);
      } on FormatException {
        // Handled like an invalid length below.
      }
      if (name == _storageKey) {
        throw StateError('The protected local outbox key is invalid.');
      }
    }
    // Only disposable records can recover from malformed keys. Storage
    // access errors propagate to the caller and never trigger a reset.
    final random = Random.secure();
    final bytes = List<int>.generate(32, (_) => random.nextInt(256));
    await _storage.write(key: name, value: base64UrlEncode(bytes));
    return _LocalCipher(bytes);
  }

  Future<List<Uint8List>> encryptMedia(List<List<int>> values) async {
    final worker = _worker;
    if (worker == null) {
      return [
        for (final data in values)
          (await _algorithm.encrypt(data, secretKey: _key)).concatenation(),
      ];
    }
    final encrypted = await worker.encryptBatch(values, key: _override);
    return [
      for (final (nonce, cipher, tag) in encrypted)
        SecretBox(cipher, nonce: nonce, mac: Mac(tag)).concatenation()
    ];
  }

  Future<List<List<int>>> decryptMedia(List<Object> values) async {
    // Version 3 used the text envelope also used for message snapshots.
    if (values.first is String) {
      final parts = await decryptJsonBatch(values.cast<String>());
      return [
        for (final part in parts.cast<List<Object?>>())
          (BytesBuilder(copy: false)
                ..add(LocalDatabase._mediaHeader(part[0]! as String,
                    part[1]! as String, part[2]! as int, part[3]! as int))
                ..add(base64Decode(part[4]! as String)))
              .takeBytes(),
      ];
    }
    final boxes = [
      for (final row in values)
        SecretBox.fromConcatenation(row as Uint8List,
            nonceLength: _algorithm.nonceLength,
            macLength: _algorithm.macAlgorithm.macLength)
    ];
    final worker = _worker;
    if (worker == null) {
      return [
        for (final box in boxes) await _algorithm.decrypt(box, secretKey: _key)
      ];
    }
    return worker.decryptBatch(
        [for (final box in boxes) (box.nonce, box.cipherText, box.mac.bytes)],
        key: _override);
  }

  Future<String> encryptJson(Object? value) => encryptString(jsonEncode(value));

  Future<Object?> decryptJson(String value) async {
    return jsonDecode(await decryptString(value));
  }

  /// Encrypts every payload in one background-isolate round-trip. The
  /// results line up with the input order.
  Future<List<String>> encryptJsonBatch(List<Object?> values) async {
    final worker = _worker;
    if (worker == null) {
      final results = <String>[];
      for (final value in values) {
        results.add(await encryptJson(value));
      }
      return results;
    }
    final encoded = values
        .map((value) => utf8.encode(jsonEncode(value)))
        .toList(growable: false);
    final triples = await worker.encryptBatch(encoded, key: _override);
    return triples
        .map(
          (triple) => 'v1:${base64UrlEncode(triple.$1)}:'
              '${base64UrlEncode(triple.$2)}:'
              '${base64UrlEncode(triple.$3)}',
        )
        .toList(growable: false);
  }

  /// Decrypts every value in one background-isolate round-trip. Results line
  /// up with the input order; a malformed envelope throws before any AES is
  /// attempted, matching the single-value path.
  Future<List<Object?>> decryptJsonBatch(List<String> values) async {
    final worker = _worker;
    if (worker == null) {
      final results = <Object?>[];
      for (final value in values) {
        results.add(await decryptJson(value));
      }
      return results;
    }
    final rows = <(List<int>, List<int>, List<int>)>[];
    for (final value in values) {
      rows.add(_envelopeTriple(value));
    }
    final plains = await worker.decryptBatch(rows, key: _override);
    return plains.map(utf8.decode).map(jsonDecode).toList(growable: false);
  }

  (List<int>, List<int>, List<int>) _envelopeTriple(String value) {
    final pieces = value.split(':');
    if (pieces.length != 4 || pieces.first != 'v1') {
      throw const FormatException('Unsupported encrypted cache value.');
    }
    return (
      base64Url.decode(pieces[1]),
      base64Url.decode(pieces[2]),
      base64Url.decode(pieces[3]),
    );
  }

  Future<String> encryptString(String value) async {
    final worker = _worker;
    if (worker != null) {
      final (nonce, cipherText, mac) =
          await worker.encrypt(utf8.encode(value), key: _override);
      return 'v1:${base64UrlEncode(nonce)}:'
          '${base64UrlEncode(cipherText)}:'
          '${base64UrlEncode(mac)}';
    }
    final box = await _algorithm.encrypt(
      utf8.encode(value),
      secretKey: _key,
    );
    return 'v1:${base64UrlEncode(box.nonce)}:'
        '${base64UrlEncode(box.cipherText)}:'
        '${base64UrlEncode(box.mac.bytes)}';
  }

  Future<String> decryptString(String value) async {
    final (nonce, cipherText, mac) = _envelopeTriple(value);
    final worker = _worker;
    if (worker != null) {
      return utf8
          .decode(await worker.decrypt(nonce, cipherText, mac, key: _override));
    }
    final box = SecretBox(cipherText, nonce: nonce, mac: Mac(mac));
    return utf8.decode(await _algorithm.decrypt(box, secretKey: _key));
  }
}
