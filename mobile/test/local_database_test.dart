import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/storage/crypto_worker.dart';
import 'package:kaede_mobile/src/storage/local_database.dart';
import 'package:sqflite_common_ffi/sqflite_ffi.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test('cache crypto worker starts and round-trips single and batch payloads',
      () async {
    final worker = await CacheCryptoWorker.start(
      List<int>.generate(32, (index) => index),
    ).timeout(const Duration(seconds: 5));
    addTearDown(worker.close);

    final singlePlain = utf8.encode('single cache value');
    final singleBox = await worker.encrypt(singlePlain);
    expect(
      await worker.decrypt(singleBox.$1, singleBox.$2, singleBox.$3),
      singlePlain,
    );

    final batchPlain = <List<int>>[
      utf8.encode('{"id":1}'),
      utf8.encode('{"id":2,"content":"message"}'),
    ];
    final batchBoxes = await worker.encryptBatch(batchPlain);
    expect(await worker.decryptBatch(batchBoxes), batchPlain);
    final scoped = List<int>.filled(32, 99);
    final boxes = await worker.encryptBatch(batchPlain, key: scoped);
    await expectLater(worker.decryptBatch(boxes), throwsStateError);
    expect(await worker.decryptBatch(boxes, key: scoped), batchPlain);
    final box = await worker.encrypt(singlePlain, key: scoped);
    expect(
        await worker.decrypt(box.$1, box.$2, box.$3, key: scoped), singlePlain);
    expect(await worker.decryptBatch(batchBoxes), batchPlain);
  });

  test('snapshot upserts replace existing primary-key rows', () async {
    final local = await seededDatabase();
    addTearDown(local.close);
    await local
        .upsertSnapshots('account', 'messages:channel', <String, Object?>{
      '1@chat.example': <String, Object?>{'content': 'updated'},
    });
    expect(await local.snapshots('account', 'messages:channel'), [
      <String, Object?>{'content': 'updated'},
    ]);
    expect(await local.snapshots('other-account', 'messages:channel'), [
      <String, Object?>{'content': 'other account'},
    ]);
    expect(await local.snapshots('account', 'messages:other'), [
      <String, Object?>{'content': 'other kind'},
    ]);
  });

  test(
      'cache key rotation retires only disposable data and keeps pending sends',
      () async {
    final local = await seededDatabase();
    addTearDown(local.close);
    final db = local.database;
    await db.execute('PRAGMA foreign_keys=ON');
    await LocalDatabase.createMediaCache(db);
    await db.execute(
        'CREATE TABLE metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)');
    await local
        .putSnapshot('account', 'drafts', 'channel', {'content': 'draft'});
    await local.enqueue(
        nonce: '1',
        accountKey: 'account',
        channelRef: 'channel',
        payload: {'content': 'pending'});
    final root = List<int>.filled(32, 42);
    await LocalDatabase.reconcileCacheKey(db, root);
    expect(await local.snapshots('account', 'messages:channel'), isEmpty);
    await local.putSnapshot('account', 'messages:channel', '1@chat.example',
        {'content': 'current'});
    await local.saveMedia('account', 'channel', '1@chat.example',
        '/media/chat.example/17/original', [1, 2, 3], local.mediaGeneration);
    await LocalDatabase.reconcileCacheKey(db, root);
    expect(await local.snapshots('account', 'messages:channel'), isNotEmpty);
    expect(await db.query('media_chunks'), isNotEmpty);
    await LocalDatabase.reconcileCacheKey(db, List<int>.filled(32, 43));
    expect(await local.snapshots('account', 'messages:channel'), isEmpty);
    expect(await db.query('media_chunks'), isEmpty);
    expect((await local.outboxForAccount('account')).single.payload['content'],
        'pending');
    expect((await local.snapshots('account', 'drafts')).single['content'],
        'draft');
  });

  test('message ciphertext cannot be moved across accounts or into drafts',
      () async {
    final local = await seededDatabase();
    addTearDown(local.close);
    final db = local.database;
    final row = (await db.query('snapshots',
            where: "account_key='account' AND kind='messages:channel'"))
        .single;
    await db.update('snapshots', {'payload': row['payload']},
        where: "account_key='other-account'");
    await expectLater(local.snapshots('other-account', 'messages:channel'),
        throwsA(isA<Exception>()));
    await db.insert('snapshots', {...row, 'kind': 'drafts'});
    await expectLater(
        local.snapshots('account', 'drafts'), throwsA(isA<Exception>()));
  });

  test('automatic limits include reclaimable cache and yield to low disk', () {
    const automatic = LocalDatabase.automaticMediaLimit;
    const mib = 1024 * 1024;
    const gib = 1024 * mib;
    expect(LocalDatabase.mediaBudget(automatic, 9 * gib, gib), 10 * gib ~/ 50);
    expect(LocalDatabase.mediaBudget(automatic, 200 * gib, 0), 2560 * mib);
    expect(LocalDatabase.mediaBudget(automatic, null, 0), 128 * mib);
    expect(LocalDatabase.mediaBudget(0, 200 * gib, 0), 0);
    expect(LocalDatabase.mediaBudget(1234, 10 * gib, gib), 1234 * mib);
    expect(LocalDatabase.mediaBudget(8192, 10 * gib, 0), 2560 * mib);
    expect(LocalDatabase.validMediaLimit(2561), isFalse);
    expect(LocalDatabase.mediaBudget(2560, gib - 1, gib), 0);
  });

  test(
      'authorized aliases share one encrypted object until the last message is deleted',
      () async {
    final local = await seededDatabase();
    addTearDown(local.close);
    await local.database.execute('PRAGMA foreign_keys=ON');
    await LocalDatabase.createMediaCache(local.database);
    await local.upsertSnapshots('account', 'messages:channel', {
      '2@chat.example': {'content': 'shared'}
    });
    const first = '/media/chat.example/17/original';
    const second = '/media/chat.example/18/original';
    const identity = 'opaque-identity';
    const bytes = [1, 2, 3];
    await local.saveMedia('account', 'channel', '1@chat.example', first, bytes,
        local.mediaGeneration,
        identity: identity);
    final used = (await local.cacheUsage('account')).media;
    expect(used, greaterThan(0));
    await local.putSnapshot(
        'account', 'messages:channel', '1@chat.example', {'content': 'edited'});
    expect(
        await local.cachedMedia('account', first, identity: identity), bytes);
    expect(await local.cachedMedia('account', first), isNull);
    expect(await local.cachedMedia('account', second), isNull);
    expect(await local.cachedMedia('other-account', second, identity: identity),
        isNull);
    expect(
        await local.cachedMedia('account', second,
            identity: identity, channel: 'channel', message: '2@chat.example'),
        bytes);
    expect((await local.cacheUsage('account')).media, used);
    await local.removeCachedMessages('account', {'1@chat.example'});
    expect(
        await local.cachedMedia('account', second, identity: identity), bytes);
    await local.purgeAccount('account');
    expect(await local.database.query('media_chunks'), isEmpty);
    expect((await local.cacheUsage('account')).media, 0);
    expect(
        await local.cachedMedia('account', second, identity: identity), isNull);
  });

  test('cache starts trimming at 90 percent and stops at 80 percent', () async {
    final local = await seededDatabase();
    addTearDown(local.close);
    await local.database.execute('PRAGMA foreign_keys=ON');
    await LocalDatabase.createMediaCache(local.database);
    await local.database.execute(
        'CREATE TABLE metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)');
    const mib = 1024 * 1024;
    for (var i = 0; i < 9; i++) {
      await local.database.insert('media_objects', {
        'account_key': 'account',
        'object_key': 'object$i',
        'bytes': 10 * mib,
        'used': i
      });
      await local.database.insert('device_media', {
        'account_key': 'account',
        'kind': 'messages:channel',
        'entity_key': '1@chat.example',
        'path': '/media/$i',
        'object_key': 'object$i'
      });
    }
    await local.configureMedia('account', 101, 0);
    expect((await local.cacheUsage('account')).media, 90 * mib);
    await local.configureMedia('account', 100, 0);
    expect((await local.cacheUsage('account')).media, 80 * mib);
    expect(await local.database.query('device_media', where: "path='/media/0'"),
        isEmpty);
  });

  test('identical downloads share encrypted bytes without a server identity',
      () async {
    final local = await seededDatabase();
    addTearDown(local.close);
    await local.database.execute('PRAGMA foreign_keys=ON');
    await LocalDatabase.createMediaCache(local.database);
    final directory = await Directory.systemTemp.createTemp('kaede-cache-test');
    addTearDown(() => directory.delete(recursive: true));
    const data = [1, 2, 3];
    final file = await File('${directory.path}/file').writeAsBytes(data);
    await Future.wait([
      local.saveMedia('account', 'channel', '1@chat.example', '/media/a', data,
          local.mediaGeneration),
      local.saveMediaFile('account', 'channel', '1@chat.example', '/media/b',
          file, local.mediaGeneration),
      local.saveMedia('account', 'channel', '1@chat.example', '/media/c',
          [1, 2, 4], local.mediaGeneration)
    ]);
    expect(await local.database.query('media_objects'), hasLength(2));
    expect(await local.cachedMedia('account', '/media/a'), data);
    expect(await local.cachedMedia('account', '/media/new'), isNull);
    await local.discardMedia('account', '/media/a');
    expect(await local.cachedMedia('account', '/media/a'), isNull);
    expect(await local.cachedMedia('account', '/media/b'), data);
    expect(await local.cachedMedia('account', '/media/c'), [1, 2, 4]);
  });

  test('downloaded files restore in batches and never publish incomplete media',
      () async {
    final local = await seededDatabase();
    addTearDown(local.close);
    await local.database.execute('PRAGMA foreign_keys=ON');
    await LocalDatabase.createMediaCache(local.database);
    final directory = await Directory.systemTemp.createTemp('kaede-cache-test');
    addTearDown(() => directory.delete(recursive: true));
    final source = File('${directory.path}/source');
    final destination = File('${directory.path}/destination');
    final bytes = Uint8List(1024 * 1024 + 3)..last = 42;
    await source.writeAsBytes(bytes);
    const path = '/media/chat.example/17/original';
    await local.saveMediaFile('account', 'channel', '1@chat.example', path,
        source, local.mediaGeneration);
    expect(await local.restoreMediaFile('account', path, destination), isTrue);
    expect(await destination.length(), bytes.length);
    expect((await destination.readAsBytes()).last, 42);
    await destination.delete();
    await local.database.delete('media_chunks', where: 'part=4');
    expect(await local.restoreMediaFile('account', path, destination), isFalse);
    expect(await File('${destination.path}.part').exists(), isFalse);
    expect(await destination.exists(), isFalse);
  });

  test(
      'encrypted multi-part media follows its snapshot across refresh and deletion',
      () async {
    final local = await seededDatabase();
    addTearDown(local.close);
    await local.database.execute('PRAGMA foreign_keys=ON');
    await LocalDatabase.createMediaCache(local.database);
    await local.database.execute(
        'CREATE TABLE metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)');
    const path = '/media/remote.example/17/original';
    final bytes = List<int>.generate(270000, (i) => i % 256);
    await local.saveMedia('account', 'channel', '1@chat.example', path, bytes,
        local.mediaGeneration);
    await local.upsertSnapshots('account', 'messages:channel', {
      '1@chat.example': {'content': 'refreshed'}
    });
    expect(await local.cachedMedia('account', path), bytes);
    expect(await local.cachedMedia('other-account', path), isNull);
    await local.configureMedia('account', 0, 30);
    expect((await local.cacheUsage('account')).media, 0);
    await local.configureMedia('account', 128, 30);
    await local.saveMedia('account', 'channel', '1@chat.example', path, bytes,
        local.mediaGeneration);
    await local.removeCachedMessages('account', {'1@remote.example'});
    expect(await local.cachedMedia('account', path), bytes);
    await local.removeCachedMessages('account', {'1@chat.example'});
    expect(await local.cachedMedia('account', path), isNull);
    await local
        .putSnapshot('account', 'drafts', 'channel', {'content': 'unsent'});
    await local.clearDeviceCache('account');
    expect(await local.snapshots('account', 'messages:other'), isEmpty);
    expect(await local.snapshots('account', 'drafts'), isNotEmpty);
    expect(
        await local.snapshots('other-account', 'messages:channel'), isNotEmpty);
  });

  test('trimming to an empty snapshot window clears stale rows', () async {
    final local = await seededDatabase();
    addTearDown(local.close);
    expect(await local.snapshots('account', 'messages:channel'), isNotEmpty);
    await local.trimSnapshotRows('account', 'messages:channel', const []);
    expect(await local.snapshots('account', 'messages:channel'), isEmpty);
    expect(await local.snapshots('other-account', 'messages:channel'), [
      <String, Object?>{'content': 'other account'},
    ]);
    expect(await local.snapshots('account', 'messages:other'), [
      <String, Object?>{'content': 'other kind'},
    ]);
  });

  test('safety purge reaches unopened cached rooms and isolates accounts',
      () async {
    final local = await seededDatabase();
    addTearDown(local.close);
    await local.putSnapshot('account', 'threads', 'thread', {
      'starter_message': {'content': 'cached thread starter'},
    });
    await local.putSnapshot('account', 'content_safety', 'state', {
      'messages': {'1@chat.example': 'removed'},
    });
    await local.purgeSafetySnapshots('account', (_) => true);
    expect(await local.snapshots('account', 'messages:channel'), isEmpty);
    expect(await local.snapshots('account', 'messages:other'), isEmpty);
    expect(await local.snapshots('account', 'threads'), isEmpty);
    expect(await local.snapshots('account', 'content_safety'), isNotEmpty);
    expect(
        await local.snapshots('other-account', 'messages:channel'), isNotEmpty);
  });
}

Future<LocalDatabase> seededDatabase() async {
  sqfliteFfiInit();
  final database = await databaseFactoryFfi.openDatabase(inMemoryDatabasePath);
  await database.execute("""
    CREATE TABLE snapshots (
      account_key TEXT NOT NULL, kind TEXT NOT NULL, entity_key TEXT NOT NULL,
      payload TEXT NOT NULL, updated_at INTEGER NOT NULL,
      PRIMARY KEY (account_key, kind, entity_key)
    )
  """);
  await database.execute("""
      CREATE TABLE outbox (
        nonce TEXT PRIMARY KEY, account_key TEXT, channel_ref TEXT, payload TEXT,
        state TEXT, attempts INTEGER, next_attempt_at INTEGER, created_at INTEGER,
        last_error TEXT
      )
    """);
  final local = await LocalDatabase.openWithDatabase(database);
  for (final entry in [
    ('account', 'messages:channel', 'original'),
    ('other-account', 'messages:channel', 'other account'),
    ('account', 'messages:other', 'other kind'),
  ]) {
    await local.upsertSnapshots(entry.$1, entry.$2, <String, Object?>{
      '1@chat.example': <String, Object?>{'content': entry.$3},
    });
  }
  return local;
}
