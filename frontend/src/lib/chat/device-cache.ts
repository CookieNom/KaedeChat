import { cacheKeys, newCacheHeader, type CacheHeader, type CacheKeys } from './cache-keys';
import { isNativeDesktop } from '$lib/platform/native';
import { ApiError } from '$lib/api/errors';
import { entityRef, parseCanonicalEntityRef } from './refs';
import type { Message } from './types';
import { mediaReference } from '$lib/media/content-revocation';

import {
  MiB,
  currentBudget,
  mediaPreferences,
  preferenceKey,
  refreshSpace,
  validPreferences,
  type Preferences
} from './media-budget';
const day = 86400_000;
const block = 1024 * 1024;

export async function setMediaPreferences(value: Preferences) {
  if (!validPreferences(value)) throw new RangeError();
  localStorage.setItem(preferenceKey, JSON.stringify(value));
  fenceWrites();
  await refreshSpace(true);
  await update(async () => {});
}

function mediaSizes(entries: Entry[]) {
  let media = 0,
    prepared = 0;
  const seen = new Set<string>();
  for (const item of entries) {
    if (item.tag || seen.has(item.id)) continue;
    seen.add(item.id);
    media += item.bytes;
    if (item.variant?.startsWith('prepared')) prepared += item.bytes;
  }
  return { media, prepared };
}

export async function cacheUsage() {
  return update(async (state) => {
    const sizes = mediaSizes(state.entries);
    return {
      messages: state.entries.reduce((n, item) => n + (item.tag ? item.bytes : 0), 0),
      ...sizes,
      budget: currentBudget(sizes.media).bytes
    };
  });
}
const encoder = new TextEncoder();
const databaseName = 'kaede-device-cache-v1';
type Version = { ref: string; edited: string | null; attachments: string[] };
type Entry = {
  id: string;
  path: string;
  channel: string;
  versions: Version[];
  bytes: number;
  used: number;
  tag?: string;
  identity?: string;
  variant?: string;
  digest?: string;
  chunks?: number;
  hits?: number;
  speculative?: boolean;
};
type State = {
  account: string;
  keys: CacheKeys;
  entries: Entry[];
  touched?: boolean;
  pendingWrite?: { id: string; values: Sealed[] };
  writeEpoch?: string;
};
type Sealed = { iv: Uint8Array<ArrayBuffer>; data: ArrayBuffer };
type Request = <T>(path: string, options?: RequestInit) => Promise<T>;

let account = '';
let generation = 0;
// The same origin can have multiple tabs doing downloads. A Web Lock
// serializes commits, while this token fences network requests already in
// progress in another tab (including one suspended during deletion).
const stops = new Set<() => void>();
export function onCacheReset(stop: () => void) {
  stops.add(stop);
  return () => {
    stops.delete(stop);
  };
}
function stopJobs() {
  for (const stop of stops) stop();
}
if (typeof window !== 'undefined')
  window.addEventListener?.('storage', (event) => {
    if (!event.key || event.key === databaseName + '.epoch' || event.key === preferenceKey)
      stopJobs();
  });
function fenceWrites() {
  stopJobs();
  generation++;
  if (!available()) return;
  try {
    localStorage.setItem(databaseName + '.epoch', crypto.randomUUID());
  } catch {
    // The process-local generation still protects storage-restricted clients.
  }
}

function currentEpoch() {
  try {
    return generation + ':' + localStorage.getItem(databaseName + '.epoch');
  } catch {
    return String(generation);
  }
}

let activeKeys: { id: string; owner: string; keys: CacheKeys } | undefined;
let session = 0;
let connected = false;
let hasPrepared = false;
export function mightHavePreparedMedia() {
  return connected && hasPrepared && mediaPreferences().limit !== 0;
}
let opening: Promise<IDBDatabase> | undefined;
const owners = new Map<string, { channel: string; version: Version; size: number }>();

type Inventory = Record<string, Omit<Version, 'ref'>>;
export function versionMatches(version: Version, inventory: Inventory) {
  const current = inventory[version.ref];
  return (
    current?.edited === version.edited &&
    Array.isArray(current.attachments) &&
    version.attachments.every((ref) => current.attachments.includes(ref))
  );
}

function result<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function open(): Promise<IDBDatabase> {
  return (opening ??= new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(databaseName, 1);
    request.onupgradeneeded = () => request.result.createObjectStore('cache');
    request.onerror = () => reject(request.error);
    request.onsuccess = () => {
      request.result.onversionchange = () => {
        request.result.close();
        opening = undefined;
      };
      resolve(request.result);
    };
  }).catch((error) => {
    opening = undefined;
    throw error;
  }));
}

async function commit(db: IDBDatabase, write: (store: IDBObjectStore) => void) {
  const transaction = db.transaction('cache', 'readwrite');
  const done = new Promise<void>((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onabort = () => reject(transaction.error);
  });
  write(transaction.objectStore('cache'));
  await done;
}

async function seal(key: CryptoKey, id: string, bytes: ArrayBuffer): Promise<Sealed> {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const data = await crypto.subtle.encrypt(
    { name: 'AES-GCM', iv, additionalData: encoder.encode(id) },
    key,
    bytes
  );
  return { iv, data };
}

async function unseal(key: CryptoKey, id: string, value: Sealed) {
  return crypto.subtle.decrypt(
    { name: 'AES-GCM', iv: value.iv, additionalData: encoder.encode(id) },
    key,
    value.data
  );
}

function available() {
  return (
    typeof indexedDB !== 'undefined' && !!globalThis.navigator?.locks && !!globalThis.crypto?.subtle
  );
}

// Serialize index changes across tabs. Never hold the lock during network I/O.
async function update<T>(
  operation: (state: State, db: IDBDatabase) => Promise<T>,
  initialize = false,
  skipUnchanged = false
) {
  const owner = account;
  const revision = session;
  if (!available() || !owner) return;
  await refreshSpace();
  return navigator.locks.request(databaseName, async () => {
    if (owner !== account || revision !== session) return;
    const db = await open();
    const read = (id: string) => result(db.transaction('cache').objectStore('cache').get(id));
    let header: CacheHeader | undefined = await read('header');
    let state: State | undefined;
    // Old clients used one profile key for everything. Retire that key
    // before attempting the vault, even when the OS is temporarily locked.
    if (initialize && !header && (await read('key'))) {
      await commit(db, (store) => store.clear());
    }
    if (header?.id && !!header.root !== isNativeDesktop()) {
      const keys =
        activeKeys?.id === header.id && activeKeys.owner === owner
          ? activeKeys.keys
          : initialize
            ? await cacheKeys(owner, header)
            : undefined;
      if (!keys) return;
      const sealed = await read('index');
      try {
        const bytes = await unseal(keys.index, 'index', sealed);
        const index = JSON.parse(new TextDecoder().decode(bytes));
        if (index.account === owner && Array.isArray(index.entries))
          state = { account: owner, keys, entries: index.entries };
      } catch {
        // A replaced key or corrupt cache can be rebuilt during reconciliation.
        // Vault and database errors above must leave the old data intact.
      }
    }
    const rebuild = !state;
    if (!state || !header) {
      if (!initialize) return;
      header = await newCacheHeader();
      const keys = await cacheKeys(owner, header);
      state = { account: owner, keys, entries: [] };
    }
    if (owner !== account || revision !== session) return;
    activeKeys = { id: header.id, owner, keys: state.keys };
    const previous = state.entries.slice();
    trim(state);
    const value = await operation(state, db);
    const { entries, pendingWrite } = state;
    hasPrepared = entries.some((item) => item.variant?.startsWith('prepared'));
    if (skipUnchanged && !state.touched && previous.length === entries.length) return value;
    const index = await seal(
      state.keys.index,
      'index',
      encoder.encode(JSON.stringify({ account: owner, entries })).buffer
    );
    const retained = new Set(entries.map((entry) => entry.id));
    if (revision !== session || owner !== account) return;
    if (state.writeEpoch && state.writeEpoch !== currentEpoch()) return;
    await commit(db, (store) => {
      for (const { id, chunks } of previous)
        if (!retained.has(id)) {
          for (let i = 0; i < (chunks ?? 1); i++) store.delete(chunkId(id, i));
          retained.add(id);
        }
      if (rebuild) {
        store.clear();
        store.put(header, 'header');
      }
      store.put(index, 'index');
      if (pendingWrite && retained.has(pendingWrite.id))
        pendingWrite.values.forEach((value, i) => store.put(value, chunkId(pendingWrite.id, i)));
    });
    return value;
  });
}

export function suspendDeviceCache() {
  stopJobs();
  connected = false;
  activeKeys = undefined;
  hasPrepared = false;
  session++;
  generation++;
  owners.clear();
}

export async function clearDeviceCache() {
  activeKeys = undefined;
  fenceWrites();
  owners.clear();
  if (!available()) return;
  await navigator.locks.request(databaseName, async () => {
    const db = await open();
    await commit(db, (store) => store.clear());
  });
  if (account) await update(async () => {}, true);
}

export async function disconnectDeviceCache() {
  suspendDeviceCache();
  account = '';
  await clearDeviceCache();
}

export async function prepareDeviceCache(owner: string) {
  suspendDeviceCache();
  const revision = session;
  account = owner;
  if (!available()) return;
  const entries = await update(async (state) => state.entries, true).catch(() => undefined);
  if (!entries || revision !== session) return;
  const versions = [
    ...new Map(entries.flatMap((entry) => entry.versions.map((v) => [v.ref, v] as const))).values()
  ];
  return {
    messageRefs: versions.map((item) => item.ref),
    attachmentRefs: versions.flatMap((item) => item.attachments),
    async finish(inventory: Inventory) {
      if (revision !== session) return;
      const invalid = new Set(
        entries
          .filter((item) => !item.versions.every((version) => versionMatches(version, inventory)))
          .map((item) => item.path)
      );
      try {
        if (invalid.size)
          await update(async (state) => {
            state.entries = state.entries.filter((entry) => !invalid.has(entry.path));
          });
        if (revision === session) connected = true;
      } catch {
        if (revision === session) connected = false;
      }
    }
  };
}

// Only concurrent, identical requests can share a result. Nothing is retained
// for a later reconnect. A timeout covers a suspended or terminated owner.
export async function sharedCacheCheck<T>(
  owner: string,
  body: string,
  send: () => Promise<T>
): Promise<T> {
  if (!available() || typeof BroadcastChannel === 'undefined') return send();
  const hash = await crypto.subtle.digest('SHA-256', encoder.encode(JSON.stringify([owner, body])));
  const key = databaseName + '.sync.' + Array.from(new Uint8Array(hash)).join('-');
  const bus = new BroadcastChannel(key);
  // Subscribe before attempting the lock. An automatically queued lock
  // can be granted before the browser delivers the leader's broadcast.
  const delivery = new Promise<{ value: T } | { status: number }>((resolve) => {
    bus.onmessage = (event) => resolve(event.data);
  });
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await navigator.locks.request(key, { ifAvailable: true }, async (lock) => {
      if (lock) {
        try {
          const value = await send();
          bus.postMessage({ value });
          return value;
        } catch (error) {
          bus.postMessage({ status: error instanceof ApiError ? error.status : 0 });
          throw error;
        }
      }
      const timeout = new Promise<undefined>((resolve) => {
        timer = setTimeout(() => resolve(undefined), 12000);
      });
      const result = await Promise.race([delivery, timeout]);
      if (!result) return send();
      if ('status' in result)
        throw new ApiError('CACHE_SYNC_FAILED', 'Unable to check the device cache.', result.status);
      return result.value;
    });
  } finally {
    clearTimeout(timer);
    bus.close();
  }
}

type AccessBatch = {
  paths: Set<string>;
  result: Promise<{ available: string[]; identities?: Record<string, string> }>;
};
const batches = new WeakMap<Request, AccessBatch>();
function authorization(path: string, request: Request) {
  let batch = batches.get(request);
  if (!batch || batch.paths.size >= 32) {
    const paths = new Set<string>();
    const result = new Promise<void>((resolve) => setTimeout(resolve, 16)).then(async () => {
      if (batches.get(request)?.paths === paths) batches.delete(request);
      const response = await request<{ available: string[]; identities?: Record<string, string> }>(
        '/media/cache-access',
        {
          method: 'POST',
          body: JSON.stringify([...paths])
        }
      );
      if (!Array.isArray(response.available))
        throw new Error('Invalid media authorization response');
      return response;
    });
    batch = { paths, result };
    batches.set(request, batch);
  }
  batch.paths.add(path);
  return batch.result;
}
export async function checkMediaAccess(path: string, request: Request) {
  return (await authorization(path, request)).available.includes(path);
}

// One index transaction for a burst of tombstones or a replayed safety page.
// The write fence and in-memory ownership change immediately for each event.
let purge: { owner: string; refs: Set<string>; channels: Set<string> } | undefined;
export function invalidateDeviceCache(refs: ReadonlySet<string>, channel?: string) {
  if (!account || (!refs.size && !channel)) return;
  fenceWrites();
  const matches = (version: Version) =>
    refs.has(version.ref) || version.attachments.some((ref) => refs.has(ref));
  for (const [ref, owner] of owners)
    if (owner.channel === channel || matches(owner.version)) owners.delete(ref);
  if (purge?.owner === account) {
    for (const ref of refs) purge.refs.add(ref);
    if (channel) purge.channels.add(channel);
    return;
  }
  const batch = {
    owner: account,
    refs: new Set(refs),
    channels: new Set(channel ? [channel] : [])
  };
  purge = batch;
  void update(
    async (state) => {
      if (purge === batch) purge = undefined;
      state.entries = state.entries.filter(
        (entry) =>
          !batch.channels.has(entry.channel) &&
          !entry.versions.some(
            (version) =>
              batch.refs.has(version.ref) || version.attachments.some((ref) => batch.refs.has(ref))
          )
      );
    },
    false,
    true
  )
    .catch(() => {
      if (account === batch.owner) connected = false;
    })
    .finally(() => {
      if (purge === batch) purge = undefined;
    });
}

function payloadKey(keys: CacheKeys, entry: Pick<Entry, 'tag' | 'variant'>) {
  if (entry.tag) return keys.messages;
  return entry.variant?.startsWith('prepared') ? keys.prepared : keys.attachments;
}

function chunkId(id: string, index: number) {
  return index ? id + '.' + index : id;
}

async function read(path: string, alias?: Partial<Entry>, range?: [number, number]) {
  if (!connected) return;
  return update(
    async (state, db) => {
      let entry = state.entries.find((item) => item.path === path);
      if (entry && alias?.identity && entry.identity && alias.identity !== entry.identity) {
        state.entries = state.entries.filter((item) => item !== entry);
        entry = undefined;
        state.touched = true;
      }
      if (!entry && alias?.identity) {
        const match = state.entries.find(
          (item) => item.identity === alias.identity && item.variant === alias.variant
        );
        if (match) {
          entry = { ...match, ...alias, path };
          state.entries.push(entry);
          state.touched = true;
        }
      }
      if (!entry) return;
      try {
        const [start, end] = range ?? [0, entry.bytes];
        if (start < 0 || end > entry.bytes || start >= end) return;
        const size = entry.chunks ? block : entry.bytes;
        const bytes = new Uint8Array(end - start);
        for (let index = Math.floor(start / size); index * size < end; index++) {
          const id = chunkId(entry.id, index);
          const sealed = await result(db.transaction('cache').objectStore('cache').get(id));
          const chunk = await unseal(payloadKey(state.keys, entry), id, sealed);
          const offset = index * size;
          bytes.set(
            new Uint8Array(chunk).subarray(Math.max(0, start - offset), end - offset),
            Math.max(0, offset - start)
          );
        }
        if (entry.speculative || Date.now() - entry.used > 60000) {
          entry.used = Date.now();
          entry.speculative = false;
          entry.hits = (entry.hits ?? 0) + 1;
          state.touched = true;
        }
        return { entry, bytes: bytes.buffer };
      } catch {
        state.entries = state.entries.filter((item) => item.id !== entry.id);
        return;
      }
    },
    false,
    true
  ).catch(() => undefined);
}

function trim(state: State) {
  const score = (item: Entry) =>
    item.used +
    (item.speculative
      ? -365
      : Math.min(7, item.hits ?? 0) + (item.variant?.startsWith('prepared') ? 1 : 0)) *
      day;
  state.entries.sort((a, b) => score(b) - score(a));
  let total = 0,
    media = 0,
    messages = 0;
  const { days } = mediaPreferences();
  const used = mediaSizes(state.entries).media;
  const { bytes } = currentBudget(used);
  const target = used >= bytes * 0.9 ? bytes * 0.8 : bytes;
  const now = Date.now();
  const seen = new Set<string>();
  const counts = new Map<string, number>();
  state.entries = state.entries.filter((item) => {
    if (!item.tag) {
      if (!bytes || (days && item.used <= now - days * day)) return false;
      if (seen.has(item.id)) return true;
      if (media + item.bytes > target && (media > 0 || item.bytes > bytes)) return false;
      seen.add(item.id);
      media += item.bytes;
      return true;
    }
    if (item.used <= now - 30 * day) return false;
    const count = (counts.get(item.channel) ?? 0) + item.versions.length;
    const nextMessages = messages + item.versions.length;
    if (total + item.bytes > 32 * MiB || count > 2000 || nextMessages > 5000) return false;
    counts.set(item.channel, count);
    messages = nextMessages;
    total += item.bytes;
    return true;
  });
}

async function write(
  entry: Omit<Entry, 'id' | 'bytes' | 'used'>,
  bytes: ArrayBuffer,
  epoch: string
) {
  if (
    !connected ||
    epoch !== currentEpoch() ||
    !bytes.byteLength ||
    bytes.byteLength > (entry.tag ? 32 : 100) * MiB
  )
    return;
  try {
    if (!entry.tag) {
      await refreshSpace(bytes.byteLength >= 8 * MiB);
      if (currentBudget(0).paused) return;
      const keys = activeKeys?.keys;
      if (!keys) return;
      entry.digest = Array.from(
        new Uint8Array(await crypto.subtle.sign('HMAC', keys.digest, bytes)),
        (v) => v.toString(16).padStart(2, '0')
      ).join('');
    }
    await update(async (state) => {
      if (epoch !== currentEpoch()) return;
      state.writeEpoch = epoch;
      const shared =
        entry.digest &&
        state.entries.find(
          (item) =>
            item.digest === entry.digest &&
            payloadKey(state.keys, item) === payloadKey(state.keys, entry)
        );
      const id = shared ? shared.id : crypto.randomUUID();
      const chunks = Math.ceil(bytes.byteLength / block);
      const original = entry.path.split('#')[0];
      if (
        entry.variant?.startsWith('range') &&
        state.entries.some(
          (item) => item.path === original || item.path.startsWith(original + '#prepared')
        )
      )
        return;
      if (
        entry.variant === '' &&
        state.entries.some((item) => item.path.startsWith(original + '#prepared'))
      )
        return;
      const initial = state.entries;
      state.entries = state.entries.filter(
        (item) =>
          item.path !== entry.path &&
          (entry.tag ||
            entry.variant?.startsWith('range') ||
            (!item.path.startsWith(original + '#range') && item.path !== original))
      );
      state.entries.push({ ...entry, id, bytes: bytes.byteLength, used: Date.now(), chunks });
      trim(state);
      if (!state.entries.some((item) => item.path === entry.path)) {
        state.entries = initial;
        return;
      }
      if (!shared) {
        const values: Sealed[] = [];
        for (let i = 0; i < chunks; i++) {
          if (epoch !== currentEpoch()) return;
          values.push(
            await seal(
              payloadKey(state.keys, entry),
              chunkId(id, i),
              bytes.slice(i * block, (i + 1) * block)
            )
          );
        }
        state.pendingWrite = { id, values };
      }
    });
  } catch {
    /* Quota and storage failures must never prevent playback. */
  }
}

export async function cachedHistory(
  path: string,
  request: Request,
  allowed: (message: Message) => boolean = () => true
): Promise<Message[]> {
  if (!connected) return request<Message[]>(path);
  const epoch = currentEpoch();
  const revision = session;
  const hit = await read(path);
  const tag = hit?.entry.tag ?? 'new';
  const response = await request<Message[] | { tag: string; messages: Message[] | null }>(
    path + (path.includes('?') ? '&' : '?') + 'cache_tag=' + tag
  );
  if (revision !== session) throw new DOMException('The session changed', 'AbortError');
  if (Array.isArray(response)) return response;
  if (epoch !== currentEpoch()) return request<Message[]>(path);
  const messages =
    response.messages ??
    (hit && response.tag === tag
      ? (JSON.parse(new TextDecoder().decode(hit.bytes)) as Message[])
      : null);
  if (!messages) return request<Message[]>(path);
  if (hit && response.messages) {
    // Even if a replacement page cannot itself be saved (for example it
    // carries an expiring link), retire the superseded page and all linked
    // media whose parent was edited or deleted.
    const old = new Map(hit.entry.versions.map((item) => [item.ref, item]));
    const changed = new Set<string>();
    for (const item of messages) {
      const previous = old.get(entityRef(item));
      if (
        previous &&
        (item.deleted_at ||
          item.safety_state ||
          previous.edited !== (item.edited_at ?? null) ||
          previous.attachments.some(
            (ref) => !item.attachments?.some((file) => entityRef(file) === ref)
          ))
      )
        changed.add(previous.ref);
    }
    if (changed.size) invalidateDeviceCache(changed);
    else
      void update(async (state) => {
        state.entries = state.entries.filter((entry) => entry.id !== hit.entry.id);
      }).catch(() => {
        connected = false;
      });
  }
  if (!messages.length || !/^[a-f0-9]{64}$/.test(response.tag)) return messages;
  const channel = `${messages[0].channel_id}@${messages[0].channel_domain}`;
  if (!parseCanonicalEntityRef(channel)) return messages;
  const versions: Version[] = [];
  let cacheable = true;
  for (const message of messages) {
    if (
      message.deleted_at &&
      message.content == null &&
      !message.e2ee &&
      !message.attachments?.length
    )
      continue;
    if (!allowed(message)) return messages;
    const version = rememberAttachments(message);
    if (
      !version ||
      channel !== `${message.channel_id}@${message.channel_domain}` ||
      message.referenced_message ||
      message.forwarded_message ||
      message.message_snapshots?.length
    )
      cacheable = false;
    else versions.push(version);
  }
  if (!cacheable || !versions.length) return messages;
  if (response.messages)
    void write(
      { path, channel, versions, tag: response.tag },
      encoder.encode(JSON.stringify(messages)).buffer,
      epoch
    );
  return messages;
}

export function rememberAttachments(message: Message) {
  const channel = `${message.channel_id}@${message.channel_domain}`;
  const ref = entityRef(message);
  if (
    !connected ||
    !parseCanonicalEntityRef(ref) ||
    !parseCanonicalEntityRef(channel) ||
    message.history_transient ||
    message.safety_state ||
    message.safety_locked ||
    message.safety_hidden ||
    message.safety_unavailable ||
    message.deleted_at ||
    message.attachments?.some((item) => item.history_media_url || item.private_media_url)
  )
    return;
  const version = {
    ref,
    edited: message.edited_at ?? null,
    attachments: (message.attachments ?? []).map(entityRef)
  };
  for (const item of message.attachments ?? []) {
    if (owners.size >= 5000) owners.delete(owners.keys().next().value!);
    owners.set(entityRef(item), { channel, version, size: item.size });
  }
  return version;
}

export function mediaCache(path: string, request: Request) {
  const ref = mediaReference(path);
  if (!ref) return;
  const owner = owners.get(ref);
  if (
    !connected ||
    !owner ||
    !mediaPreferences().limit ||
    !/^\/media\/[a-z0-9.-]+\/[0-9]+\/(original|h264|poster|thumbnail_(128|512|1024))$/.test(path)
  )
    return;
  const epoch = currentEpoch();
  let identity: string | undefined;
  let authorized = false;
  const valid = () => connected && epoch === currentEpoch();
  const metadata = (variant: string) => ({
    path: variant ? path + '#' + variant : path,
    channel: owner.channel,
    versions: [owner.version],
    identity,
    variant
  });
  return {
    smallOriginal: path.endsWith('/original') && owner.size > 0 && owner.size <= 8 * MiB,
    valid,
    async read(variant = '', range?: [number, number]) {
      if (!valid()) return;
      try {
        if (
          !path.endsWith('/original') &&
          !(await update(
            async (state) => state.entries.some((item) => item.path === path),
            false,
            true
          ))
        )
          return;
        const access = await authorization(path, request);
        if (!valid()) return;
        if (!access.available.includes(path)) {
          invalidateDeviceCache(new Set([ref]));
          return;
        }
        authorized = true;
        const token = access.identities?.[path];
        if (token && /^[a-f0-9]{64}$/.test(token) && path.endsWith('/original')) identity = token;
        const alias = metadata(variant);
        const hit = await read(alias.path, alias, range);
        if (valid()) return hit?.bytes;
      } catch (error) {
        // Cache authorization is optional. Offline or rate-limited clients
        // may still try the normal authenticated download, never cached bytes.
        if (error instanceof ApiError && [401, 403].includes(error.status)) throw error;
      }
      return;
    },
    async readVariant(variant: string) {
      if (!authorized || !valid()) return;
      const alias = metadata(variant);
      const hit = await read(alias.path, alias);
      if (valid()) return hit?.bytes;
    },
    async readCompleteVideo() {
      if (!authorized || !valid() || owner.size > 32 * MiB || owner.size <= 0) return;
      const complete = await this.readVariant('');
      if (complete) return complete;
      const ranges = await update(
        async (state) =>
          state.entries
            .flatMap((item) => {
              if (!item.path.startsWith(path + '#range-')) return [];
              const start = Number(item.variant?.split('-')[1]);
              return [{ start, end: start + item.bytes, variant: item.variant! }];
            })
            .sort((a, b) => a.start - b.start),
        false,
        true
      );
      if (!ranges?.length) return;
      let covered = 0;
      const needed = ranges.filter((item) => {
        if (item.start > covered || item.end <= covered || item.end > owner.size) return false;
        covered = item.end;
        return true;
      });
      if (covered !== owner.size) return;
      const data = new Uint8Array(owner.size);
      for (const item of needed) {
        const bytes = await this.readVariant(item.variant);
        if (!bytes || bytes.byteLength !== item.end - item.start) return;
        data.set(new Uint8Array(bytes), item.start);
      }
      if (valid()) return data.buffer;
    },
    key() {
      return JSON.stringify([account, epoch, identity ?? path]);
    },
    save(bytes: ArrayBuffer, variant = '', speculative = false) {
      return write({ ...metadata(variant), speculative }, bytes, epoch);
    }
  };
}
