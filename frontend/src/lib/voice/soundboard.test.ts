import { EventEmitter } from 'node:events';
import { RoomEvent, type Room } from 'livekit-client';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  loadSoundboardMedia,
  playSoundboardMedia,
  SOUNDBOARD_MAX_BYTES,
  soundboardChannelSupported,
  soundboardPlaybackUnavailableReason,
  soundboardSourceAllowed,
  validateSoundboardMediaUrl
} from './soundboard';

const digestOfAbc = 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad';

function request(overrides: Partial<Parameters<typeof loadSoundboardMedia>[0]> = {}) {
  return {
    downloadUrl: 'https://media.guild.example/sounds/one?signature=opaque',
    authorityDomain: 'guild.example',
    mediaOrigin: 'https://media.guild.example',
    expectedSha256: digestOfAbc,
    contentType: 'audio/ogg',
    ...overrides
  };
}

describe('soundboard media integrity', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('exact selected HTTPS media origin', () => {
    expect(
      validateSoundboardMediaUrl(
        'https://media.guild.example/object?signature=opaque',
        'Guild.Example',
        'https://media.guild.example'
      ).hostname
    ).toBe('media.guild.example');
    expect(
      validateSoundboardMediaUrl(
        'https://kaede-sounds.s3.example.com/object?signature=opaque',
        'guild.example',
        'https://kaede-sounds.s3.example.com'
      ).hostname
    ).toBe('kaede-sounds.s3.example.com');
    expect(() =>
      validateSoundboardMediaUrl(
        'https://media.guild.example.attacker.test/object',
        'guild.example',
        'https://media.guild.example'
      )
    ).toThrow('unexpected media origin');
    expect(() =>
      validateSoundboardMediaUrl(
        'https://media.guild.example:8443/object',
        'guild.example',
        'https://media.guild.example'
      )
    ).toThrow('unexpected media origin');
    expect(() =>
      validateSoundboardMediaUrl(
        'https://user@media.guild.example/object',
        'guild.example',
        'https://media.guild.example'
      )
    ).toThrow('unexpected media origin');
  });

  it('downloads without credentials or redirects and verifies SHA-256 before returning a blob', async () => {
    const fetcher = vi.fn(
      async () =>
        new Response(new TextEncoder().encode('abc'), {
          status: 200,
          headers: { 'Content-Length': '3', 'Content-Type': 'audio/ogg' }
        })
    );
    vi.stubGlobal('fetch', fetcher);

    const blob = await loadSoundboardMedia(request());

    expect(new Uint8Array(await blob.arrayBuffer())).toEqual(new TextEncoder().encode('abc'));
    expect(blob.size).toBe(3);
    expect(blob.type).toBe('audio/ogg');
    expect(fetcher).toHaveBeenCalledWith(
      expect.objectContaining({ hostname: 'media.guild.example' }),
      expect.objectContaining({ credentials: 'omit', redirect: 'manual', cache: 'no-store' })
    );
  });

  it('rejects redirects before reading a replacement location', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          new Response(null, {
            status: 302,
            headers: { Location: 'https://attacker.test/sound' }
          })
      )
    );

    await expect(loadSoundboardMedia(request())).rejects.toThrow('redirected guild sound');
  });

  it('rejects both declared and streamed responses above the 512 KiB limit', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          new Response(new Uint8Array([1]), {
            headers: { 'Content-Length': String(SOUNDBOARD_MAX_BYTES + 1) }
          })
      )
    );
    await expect(loadSoundboardMedia(request())).rejects.toThrow('larger than Kaede');

    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          new Response(
            new ReadableStream({
              start(controller) {
                controller.enqueue(new Uint8Array(SOUNDBOARD_MAX_BYTES));
                controller.enqueue(new Uint8Array([1]));
                controller.close();
              }
            })
          )
      )
    );
    await expect(loadSoundboardMedia(request())).rejects.toThrow('larger than Kaede');
  });

  it('rejects bytes that do not match the signed sound digest', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(new TextEncoder().encode('changed')))
    );

    await expect(loadSoundboardMedia(request())).rejects.toThrow('failed its integrity check');
  });
});

describe('soundboard playback eligibility', () => {
  const ready = {
    connected: true,
    canSpeak: true,
    selfMuted: false,
    selfDeafened: false
  };

  it('is available only in guild voice channels, not Stages or DM calls', () => {
    expect(soundboardChannelSupported(2, false)).toBe(true);
    expect(soundboardChannelSupported(13, false)).toBe(false);
    expect(soundboardChannelSupported(2, true)).toBe(false);
  });

  it('requires an active, unsuppressed, unmuted speaker state', () => {
    expect(soundboardPlaybackUnavailableReason(ready)).toBeNull();
    for (const denied of [
      { connected: false },
      { canSpeak: false },
      { selfMuted: true },
      { selfDeafened: true },
      { serverMuted: true },
      { serverDeafened: true },
      { suppressed: true }
    ]) {
      expect(soundboardPlaybackUnavailableReason({ ...ready, ...denied })).toEqual(
        expect.any(String)
      );
      expect(soundboardPlaybackUnavailableReason({ ...ready, ...denied })).not.toBe('');
    }
  });

  it('uses full guild refs when enforcing external-sound permission', () => {
    expect(soundboardSourceAllowed('1@guild.example', null, false)).toBe(true);
    expect(soundboardSourceAllowed('1@guild.example', '1@guild.example', false)).toBe(true);
    expect(soundboardSourceAllowed('1@guild.example', '1@remote.example', false)).toBe(false);
    expect(soundboardSourceAllowed('1@guild.example', '1@remote.example', true)).toBe(true);
  });
});

describe('soundboard receiver', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function receiver(output?: string, routingError?: Error) {
    const plays: string[] = [];
    class Clip extends EventTarget {
      sinkId = 'system';
      volume = 1;
      setSinkId = vi.fn(async (id: string) => {
        if (routingError) throw routingError;
        await Promise.resolve();
        this.sinkId = id;
      });
      play = vi.fn(async () => {
        plays.push(this.sinkId);
      });
      pause = vi.fn();
      removeAttribute = vi.fn();
      load = vi.fn();
    }
    const clips: Clip[] = [];
    vi.stubGlobal(
      'Audio',
      class extends Clip {
        constructor() {
          super();
          clips.push(this);
        }
      }
    );
    const fetcher = vi.fn(async () => new Response('abc'));
    vi.stubGlobal('fetch', fetcher);
    const room = Object.assign(new EventEmitter(), {
      getActiveDevice: (kind: MediaDeviceKind) => (kind === 'audiooutput' ? output : 'microphone')
    });
    const voice = Object.assign(new EventTarget(), {
      room: room as unknown as Room,
      connected: true,
      microphone: false,
      deafened: false,
      listeningVolume: vi.fn((identity: string): number => (identity === '7@test' ? 0.5 : 1))
    });
    const controller = new AbortController();
    const play = () => playSoundboardMedia(request(), voice, '7@test', 0.15, controller.signal);
    return { voice, room, clips, plays, controller, play, fetcher };
  }

  it('routes both plays to the voice speaker even with the receiver microphone muted', async () => {
    const { voice, room, clips, plays, controller, play } = receiver('CABLE');
    await play();
    await play();
    expect(plays).toEqual(['CABLE', 'CABLE']);
    expect(clips[0].volume).toBe(0.075);
    voice.listeningVolume.mockReturnValue(0);
    voice.dispatchEvent(new Event('change'));
    expect(clips[0].volume).toBe(0);
    clips[0].dispatchEvent(new Event('ended'));
    room.emit(RoomEvent.ActiveDeviceChanged, 'audioinput');
    expect(clips[1].pause).not.toHaveBeenCalled();
    room.emit(RoomEvent.ActiveDeviceChanged, 'audiooutput');
    expect(clips[1].pause).toHaveBeenCalledOnce();
    controller.abort();
    expect(room.listenerCount(RoomEvent.ActiveDeviceChanged)).toBe(0);
  });

  it('uses the default speaker until deafened and ignores subsequent clips', async () => {
    const { voice, clips, plays, play, fetcher } = receiver();
    await play();
    expect(plays).toEqual(['system']);
    expect(clips[0].setSinkId).not.toHaveBeenCalled();
    voice.deafened = true;
    voice.dispatchEvent(new Event('change'));
    expect(clips[0].pause).toHaveBeenCalledOnce();
    await play();
    expect(fetcher).toHaveBeenCalledOnce();
  });

  it('drops a clip when its channel closes during download', async () => {
    const { controller, play, clips } = receiver('CABLE');
    const pending = play();
    controller.abort();
    await pending;
    expect(clips).toHaveLength(0);
  });

  it('does not fall back to the system speaker when routing fails', async () => {
    const { play, plays } = receiver('CABLE', new Error('Device unavailable'));
    const revoke = vi.spyOn(URL, 'revokeObjectURL');
    await expect(play()).rejects.toThrow('Device unavailable');
    expect(plays).toEqual([]);
    expect(revoke).toHaveBeenCalledOnce();
  });
});
